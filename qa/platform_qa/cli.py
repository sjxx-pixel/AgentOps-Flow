"""Command-line entrypoint for Platform R&D QA independent verification."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from qa.platform_qa.antigaming import (
    DEFAULT_CORE_VERIFIED_FILES,
    compute_core_source_digests,
    scan_judge_core_redlines,
    validate_fix_dossier,
)
from qa.platform_qa.isolation import (
    init_external_sealed_workspace,
    load_authenticated_split,
    load_jsonl_adjudications,
    load_jsonl_cases,
    retire_hidden_family,
    verify_physical_isolation,
    verify_split_disjointness,
)
from qa.platform_qa.models import (
    CaseObservation,
    DEFAULT_CALIBRATION_PRESETS,
    JudgeFixDossier,
    SplitKind,
)
from qa.platform_qa.reporting import (
    authenticate_signed_report_envelope,
    load_key_bytes,
    verify_signed_qa_report,
)


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=lambda x: str(x)))


def _cmd_check_isolation(args: argparse.Namespace) -> int:
    dev_root = Path(args.dev_repo)
    sealed_root = Path(args.sealed_root) if args.sealed_root else None
    signing_key = Path(args.signing_key) if args.signing_key else None
    phys = verify_physical_isolation(dev_root, sealed_root, signing_key)

    split_map: dict[SplitKind, tuple[Any, Any]] = {}
    load_errors: list[str] = []
    for manifest_arg in args.manifest or []:
        # P1-08: Pass raw Path without .resolve() so manifest symlink rejection is NEVER bypassed!
        mpath = Path(manifest_arg)
        try:
            manifest, cases, _ = load_authenticated_split(mpath)
        except Exception as exc:
            load_errors.append(f"AUTHENTICATED_MANIFEST_LOAD_FAILED:{manifest_arg}:{exc}")
            continue
        if manifest.split_kind in split_map:
            load_errors.append(f"DUPLICATE_SPLIT_KIND:{manifest.split_kind.value}")
            continue
        split_map[manifest.split_kind] = (manifest, cases)

    disjoint = verify_split_disjointness(split_map) if split_map else None
    passed = phys.passed and not load_errors and (disjoint.passed if disjoint else True)
    _print_json(
        {
            "passed": passed,
            "manifest_load_errors": load_errors,
            "physical_isolation": phys.to_dict(),
            "split_disjointness": disjoint.to_dict() if disjoint else None,
        }
    )
    return 0 if passed else 1


def _cmd_init_sealed(args: argparse.Namespace) -> int:
    result = init_external_sealed_workspace(
        Path(args.target_dir),
        dev_repo_root=Path(args.dev_repo),
        generate_signing_key=not args.no_key,
    )
    _print_json(result)
    return 0


def _cmd_retire_family(args: argparse.Namespace) -> int:
    other_manifests = []
    other_cases = []
    for p in args.other_manifest or []:
        om, oc, _ = load_authenticated_split(Path(p))
        other_manifests.append(om)
        other_cases.extend(oc)
    repl_cases = (
        load_jsonl_cases(Path(args.replenishment_cases)) if args.replenishment_cases else None
    )
    repl_adjs = (
        load_jsonl_adjudications(Path(args.replenishment_adjudications))
        if args.replenishment_adjudications
        else None
    )
    result = retire_hidden_family(
        Path(args.sealed_manifest),
        Path(args.public_regression_dir),
        business_case_group_id=args.family_id,
        disclosure_approver=args.approver,
        disclosure_approval_id=args.approval_id,
        disclosure_reason=args.reason,
        replenishment_cases=repl_cases,
        replenishment_adjudications=repl_adjs,
        other_existing_manifests=other_manifests,
        other_existing_cases=other_cases,
        allow_unreplenished=args.allow_unreplenished,
    )
    _print_json(result)
    return 0


def _cmd_scan_redlines(args: argparse.Namespace) -> int:
    repo_root = Path(args.dev_repo).resolve()
    forbidden: set[str] = set(args.forbidden_literal or [])
    for manifest_arg in args.manifest or []:
        # P1-08: Preserve raw Path so symlink check in load_authenticated_split runs.
        manifest, cases, _ = load_authenticated_split(Path(manifest_arg))
        forbidden.update(manifest.project_ids)
        forbidden.update(manifest.business_case_group_ids)
        forbidden.update(c.case_key for c in cases)

    if args.all_core:
        targets = [repo_root / rel for rel in DEFAULT_CORE_VERIFIED_FILES]
    elif args.target:
        targets = [Path(t).resolve() for t in args.target]
    else:
        targets = [repo_root / DEFAULT_CORE_VERIFIED_FILES[0]]

    scans = [scan_judge_core_redlines(t, forbidden_literals=forbidden) for t in targets]
    all_passed = all(s["passed"] for s in scans)
    digests = compute_core_source_digests(repo_root)
    _print_json({"passed": all_passed, "scans": scans, "core_source_digests": digests})
    return 0 if all_passed else 1


def _cmd_validate_fix(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.dossier).read_text(encoding="utf-8"))
    dossier = JudgeFixDossier.from_dict(data)
    repo_root = Path(args.dev_repo).resolve() if args.dev_repo else None
    res = validate_fix_dossier(dossier, repo_root=repo_root)
    _print_json(res)
    return 0 if res["passed"] else 1


def _cmd_verify_report(args: argparse.Namespace) -> int:
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    raw_obs_json = json.loads(Path(args.observations).read_text(encoding="utf-8"))
    raw_obs = {
        k: [CaseObservation.from_dict(item) for item in items]
        for k, items in raw_obs_json.items()
    }
    clean_obs = None
    if args.clean_observations:
        clean_json = json.loads(Path(args.clean_observations).read_text(encoding="utf-8"))
        clean_obs = {
            k: [CaseObservation.from_dict(item) for item in items]
            for k, items in clean_json.items()
        }
    pub_pem = load_key_bytes(Path(args.public_key))

    # P1-17: Authenticate signature & observation digests BEFORE loading adjudications from disk!
    auth_errors = authenticate_signed_report_envelope(
        report,
        public_key_pem=pub_pem,
        raw_observations_by_variant=raw_obs,
        clean_baseline_observations_by_variant=clean_obs,
    )
    if auth_errors:
        _print_json(
            {
                "valid": False,
                "errors": auth_errors,
                "recalculation_diffs": {},
                "verified_variants": [],
                "grants_customer_project_release_authority": False,
            }
        )
        return 1

    # P1-16: Authenticate split manifest (and optional clean baseline manifest) via load_authenticated_split!
    expected_manifest, manifest_cases, manifest_adjs = load_authenticated_split(
        Path(args.manifest)
    )
    if manifest_adjs is None:
        _print_json(
            {
                "valid": False,
                "errors": ["EXPECTED_MANIFEST_MISSING_ADJUDICATIONS"],
                "recalculation_diffs": {},
                "verified_variants": [],
                "grants_customer_project_release_authority": False,
            }
        )
        return 1
    adjs = dict(manifest_adjs)
    expected_cases = {c.case_key: c for c in manifest_cases}

    expected_clean_manifest = None
    clean_cases = None
    if args.clean_manifest:
        expected_clean_manifest, clean_manifest_cases, clean_manifest_adjs = (
            load_authenticated_split(Path(args.clean_manifest))
        )
        clean_cases = {c.case_key: c for c in clean_manifest_cases}
        if clean_manifest_adjs is not None:
            adjs.update(clean_manifest_adjs)
    policy = DEFAULT_CALIBRATION_PRESETS[args.preset] if args.preset else None
    expected_digests = compute_core_source_digests(Path(args.dev_repo))
    result = verify_signed_qa_report(
        report,
        public_key_pem=pub_pem,
        raw_observations_by_variant=raw_obs,
        adjudications=adjs,
        expected_cases=expected_cases,
        expected_core_digests=expected_digests,
        expected_manifest=expected_manifest,
        clean_baseline_observations_by_variant=clean_obs,
        clean_baseline_cases=clean_cases,
        expected_clean_manifest=expected_clean_manifest,
        policy=policy,
    )
    _print_json(result)
    return 0 if result["valid"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m qa.platform_qa",
        description="AgentOpsFlow Platform Internal R&D QA verification CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_iso = sub.add_parser("check-isolation", help="Verify physical isolation and split disjointness (PQA-01, PQA-02)")
    p_iso.add_argument("--dev-repo", default=".", help="Path to development repository root")
    p_iso.add_argument("--sealed-root", default=None, help="Path to external sealed benchmark workspace")
    p_iso.add_argument("--signing-key", default=None, help="Path to external Ed25519 private signing key")
    p_iso.add_argument("--manifest", action="append", help="Split manifest.json path (repeatable)")
    p_iso.set_defaults(func=_cmd_check_isolation)

    p_init = sub.add_parser("init-sealed-workspace", help="Initialize an external sealed benchmark workspace outside dev repo")
    p_init.add_argument("--target-dir", required=True, help="External directory outside dev repository")
    p_init.add_argument("--dev-repo", default=".", help="Path to development repository root")
    p_init.add_argument("--no-key", action="store_true", help="Skip Ed25519 signing key generation")
    p_init.set_defaults(func=_cmd_init_sealed)

    p_ret = sub.add_parser("retire-family", help="Retire a disclosed hidden business-case family to public regression (PQA-03)")
    p_ret.add_argument("--sealed-manifest", required=True)
    p_ret.add_argument("--public-regression-dir", required=True)
    p_ret.add_argument("--family-id", required=True)
    p_ret.add_argument("--approver", required=True)
    p_ret.add_argument("--approval-id", required=True)
    p_ret.add_argument("--reason", required=True)
    p_ret.add_argument("--replenishment-cases", default=None)
    p_ret.add_argument("--replenishment-adjudications", default=None)
    p_ret.add_argument("--other-manifest", action="append")
    p_ret.add_argument("--allow-unreplenished", action="store_true")
    p_ret.set_defaults(func=_cmd_retire_family)

    p_scan = sub.add_parser("scan-redlines", help="Scan generic Judge core code for anti-gaming redlines (PQA-04, PQA-15)")
    p_scan.add_argument("--dev-repo", default=".")
    p_scan.add_argument("--target", action="append", help="Specific Python file(s) to scan")
    p_scan.add_argument("--all-core", action="store_true", help="Scan all default core verified files")
    p_scan.add_argument("--manifest", action="append", help="Open manifests whose literals are forbidden in core")
    p_scan.add_argument("--forbidden-literal", action="append")
    p_scan.set_defaults(func=_cmd_scan_redlines)

    p_fix = sub.add_parser("validate-fix", help="Validate 10-category root-cause & 6-point generalization fix dossier (PQA-07, PQA-08)")
    p_fix.add_argument("--dossier", required=True, help="Path to JSON fix dossier")
    p_fix.add_argument("--dev-repo", default=".", help="Repo root for resolving local evidence_ref paths")
    p_fix.set_defaults(func=_cmd_validate_fix)

    p_ver = sub.add_parser("verify-report", help="Verify Ed25519-signed QA report & recompute all metrics independently (PQA-18, PQA-20)")
    p_ver.add_argument("--report", required=True)
    p_ver.add_argument("--public-key", required=True)
    p_ver.add_argument("--observations", required=True)
    p_ver.add_argument("--manifest", required=True, help="Authenticated split manifest.json")
    p_ver.add_argument("--clean-observations", default=None)
    p_ver.add_argument("--clean-manifest", default=None, help="Authenticated clean baseline manifest.json")
    p_ver.add_argument("--dev-repo", default=".", help="Repo root for mandatory core source digest verification")
    p_ver.add_argument("--preset", choices=sorted(DEFAULT_CALIBRATION_PRESETS), default=None)
    p_ver.set_defaults(func=_cmd_verify_report)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
