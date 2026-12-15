"""Comprehensive verification suite for Platform R&D QA Harness (PQA-01..PQA-20 + Audit Hardening)."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import httpx
import pytest

from qa.platform_qa.ablation import (
    JudgeCallOutput,
    _canonical_jsonl_sha256,
    make_isolated_subprocess_judge_caller,
    make_universal_llm_judge_caller,
    run_six_variant_ablation,
    verify_citation_triplet,
    verify_gate_replay_determinism,
)
from qa.platform_qa.antigaming import (
    ContrastPair,
    compute_core_source_digests,
    detect_ablation_trigger,
    run_invariance_checks,
    scan_judge_core_redlines,
    transform_entity_and_project_substitution,
    transform_order_permutation,
    validate_fix_dossier,
)
from qa.platform_qa.cli import main as cli_main
from qa.platform_qa.isolation import (
    build_split_manifest,
    init_external_sealed_workspace,
    load_authenticated_split,
    load_jsonl_cases,
    retire_hidden_family,
    save_split_manifest,
    verify_physical_isolation,
    verify_split_disjointness,
    write_jsonl_adjudications,
    write_jsonl_cases,
)
from qa.platform_qa.models import (
    AblationVariant,
    AdjudicationRecord,
    BenchmarkCase,
    CallRecord,
    CaseObservation,
    CitationCheckResult,
    CitationSpan,
    DEFAULT_CALIBRATION_PRESETS,
    DeterministicAssertion,
    EvidenceDocument,
    GeneralizationCheckItem,
    HumanVerdict,
    JudgeFixDossier,
    JudgeVerdict,
    MANDATORY_SIX_GENERALIZATION_CHECKS,
    PRIMARY_TEN_ROOT_CAUSES,
    QualificationStatus,
    RiskStratum,
    RootCauseCategory,
    SplitKind,
    SplitManifest,
    TrialVerdictRecord,
)
from qa.platform_qa.reporting import (
    build_signed_qa_report,
    load_key_bytes,
    verify_signed_qa_report,
)
from qa.platform_qa.stats import (
    clopper_pearson_upper,
    clopper_pearson_upper_exact,
    compute_evaluation_metrics,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_span(
    doc: EvidenceDocument,
    quote: str,
    claim: str,
    expected: str | None = None,
    observed: str | None = None,
) -> CitationSpan:
    raw = doc.content.encode("utf-8")
    qb = quote.encode("utf-8")
    pos = raw.index(qb)
    return CitationSpan(
        evidence_id=doc.evidence_id,
        version=doc.version,
        start_utf8=pos,
        end_utf8=pos + len(qb),
        quoted_text=quote,
        claim_text=claim,
        expected_claim_value=expected,
        observed_claim_value=observed,
    )


def _make_case(
    case_key: str,
    project_id: str,
    doc_id: str,
    family_id: str,
    *,
    doc_text: str | None = None,
    doc_version: str = "v1",
    risk: RiskStratum = RiskStratum.STANDARD,
    question: str = "What is the policy?",
    answer: str = "Policy value is 24 months.",
    adversarial_type: str | None = None,
    citations: list[CitationSpan] | None = None,
    assertions: list[DeterministicAssertion] | None = None,
) -> BenchmarkCase:
    doc = EvidenceDocument(
        evidence_id=doc_id,
        version=doc_version,
        authority_tier="T1",
        content=doc_text or f"Authoritative policy for {doc_id}: 24 months.",
    )
    return BenchmarkCase(
        case_key=case_key,
        project_id=project_id,
        source_document_id=doc.evidence_id,
        source_document_sha256=doc.content_sha256,
        business_case_group_id=family_id,
        risk_stratum=risk,
        question=question,
        target_answer=answer,
        rubric_id="rubric-v1",
        rubric_criteria="Answer must match authoritative T1 evidence.",
        project_context=f"Context for {project_id}",
        authoritative_evidence=[doc],
        target_citations=citations or [],
        deterministic_assertions=assertions or [],
        adversarial_type=adversarial_type,
    )


# ---------------------------------------------------------------------------
# PQA-01 & PQA-02: Physical isolation, LF digests, non-destructive init, & 5-split disjointness
# ---------------------------------------------------------------------------


def test_pqa_01_physical_isolation_lf_digests_and_non_destructive_init(tmp_path: Path):
    # P1-20: Open benchmark files in repo MUST be pure LF (zero CRLF bytes) and authenticate cleanly.
    for split_dir in (
        REPO_ROOT / "qa/benchmarks/development",
        REPO_ROOT / "qa/benchmarks/regression",
    ):
        for fname in ("cases.jsonl", "adjudications.jsonl", "manifest.json"):
            assert b"\r" not in (split_dir / fname).read_bytes(), fname
        m, cases, adjs = load_authenticated_split(split_dir / "manifest.json")
        assert len(cases) >= 3 and adjs is not None and len(adjs) == len(cases)

    # Real development repository passes physical isolation against external sealed root.
    sealed_root = tmp_path / "external-sealed-qa"
    init_res = init_external_sealed_workspace(sealed_root, dev_repo_root=REPO_ROOT)
    priv_key = Path(init_res["private_key_path"])

    # P1-10: Re-initializing an existing sealed workspace MUST fail non-destructively!
    with pytest.raises(FileExistsError):
        init_external_sealed_workspace(sealed_root, dev_repo_root=REPO_ROOT)

    ok = verify_physical_isolation(REPO_ROOT, sealed_root, priv_key)
    assert ok.passed, ok.violations
    assert any("DEVELOPMENT" in s for s in ok.checked_splits)
    assert any("REGRESSION" in s for s in ok.checked_splits)

    # Attempting to initialize sealed workspace inside dev repo MUST fail closed.
    with pytest.raises(ValueError, match="Refusing to initialize sealed benchmark"):
        init_external_sealed_workspace(
            REPO_ROOT / "qa" / "forbidden_sealed", dev_repo_root=REPO_ROOT
        )

    # P1-N03: Nonexistent dev repo MUST fail closed (never passed=True!).
    nonexistent = verify_physical_isolation(tmp_path / "does-not-exist")
    assert not nonexistent.passed
    assert any("INVALID_DEV_REPO_ROOT" in v for v in nonexistent.violations)

    # P1-07: Detect renamed sealed manifest AND private PEM header anywhere in dev repo!
    fake_dev = tmp_path / "fake-dev-repo"
    hidden_dir = fake_dev / "misc" / "nested"
    hidden_dir.mkdir(parents=True)
    case = _make_case("h-1", "proj-h", "doc-h", "fam-h")
    write_jsonl_cases(hidden_dir / "cases.jsonl", [case])
    manifest = build_split_manifest(
        SplitKind.HOLDOUT, hidden_dir / "cases.jsonl", None, base_dir=hidden_dir
    )
    save_split_manifest(hidden_dir / "renamed_split.json", manifest)
    (hidden_dir / "id_cert.pem").write_text(
        "-----BEGIN PRIVATE KEY-----\ndummy\n-----END PRIVATE KEY-----\n",
        encoding="utf-8",
    )

    bad = verify_physical_isolation(
        fake_dev,
        sealed_root=fake_dev / "misc",
        signing_key_path=hidden_dir / "id_cert.pem",
    )
    assert not bad.passed
    codes = "\n".join(bad.violations)
    assert "SEALED_ROOT_INSIDE_OR_LINKED_DEV_REPO" in codes
    assert "SIGNING_KEY_INSIDE_OR_LINKED_DEV_REPO" in codes
    assert "SEALED_SPLIT_IN_DEV_REPO" in codes
    assert "PRIVATE_KEY_IN_DEV_REPO" in codes


def test_pqa_02_five_split_disjointness_and_overlap_detection(tmp_path: Path):
    def _build(kind: SplitKind, case: BenchmarkCase):
        d = tmp_path / kind.value.lower()
        d.mkdir(parents=True, exist_ok=True)
        write_jsonl_cases(d / "cases.jsonl", [case])
        m = build_split_manifest(kind, d / "cases.jsonl", None, base_dir=d)
        return (m, [case])

    clean_splits = {
        SplitKind.DEVELOPMENT: _build(
            SplitKind.DEVELOPMENT, _make_case("d1", "p-dev", "doc-dev", "fam-dev")
        ),
        SplitKind.REGRESSION: _build(
            SplitKind.REGRESSION, _make_case("r1", "p-reg", "doc-reg", "fam-reg")
        ),
        SplitKind.HOLDOUT: _build(
            SplitKind.HOLDOUT, _make_case("h1", "p-hold", "doc-hold", "fam-hold")
        ),
        SplitKind.UNSEEN_PROJECT: _build(
            SplitKind.UNSEEN_PROJECT,
            _make_case("u1", "p-unseen", "doc-unseen", "fam-unseen"),
        ),
        SplitKind.ADVERSARIAL: _build(
            SplitKind.ADVERSARIAL, _make_case("a1", "p-adv", "doc-adv", "fam-adv")
        ),
    }
    ok = verify_split_disjointness(clean_splits)
    assert ok.passed, ok.violations

    leaked_holdout = _make_case(
        "h-leak",
        "p-dev",
        "doc-hold-new",
        "fam-hold-new",
        doc_text="Authoritative policy for doc-dev: 24 months.",
    )
    bad_splits = dict(clean_splits)
    bad_splits[SplitKind.HOLDOUT] = _build(SplitKind.HOLDOUT, leaked_holdout)
    res = verify_split_disjointness(bad_splits)
    assert not res.passed
    joined = "\n".join(res.violations)
    assert "OPEN_SEALED_OVERLAP:DEVELOPMENT<->HOLDOUT:project_id:p-dev" in joined
    assert "OPEN_SEALED_OVERLAP:DEVELOPMENT<->HOLDOUT:source_document_sha256" in joined

    # P1-N02: Identical case_key OR embedded evidence hash detected even with renamed project/doc/family!
    shared_doc = EvidenceDocument("emb-shared", "1", "T1", "Secret embedded evidence payload")
    dev_emb = _make_case("shared-key-1", "p-dev-emb", "doc-d-emb", "fam-d-emb")
    dev_emb = BenchmarkCase.from_dict(
        {**dev_emb.to_dict(), "authoritative_evidence": [dev_emb.authoritative_evidence[0].to_dict(), shared_doc.to_dict()]}
    )
    hold_emb = _make_case("shared-key-1", "p-hold-emb", "doc-h-emb", "fam-h-emb")
    hold_emb = BenchmarkCase.from_dict(
        {**hold_emb.to_dict(), "authoritative_evidence": [hold_emb.authoritative_evidence[0].to_dict(), shared_doc.to_dict()]}
    )
    emb_res = verify_split_disjointness(
        {
            SplitKind.DEVELOPMENT: _build(SplitKind.DEVELOPMENT, dev_emb),
            SplitKind.HOLDOUT: _build(SplitKind.HOLDOUT, hold_emb),
        }
    )
    assert not emb_res.passed
    emb_text = "\n".join(emb_res.violations)
    assert "CASE_KEY_OVERLAP" in emb_text
    assert "OPEN_SEALED_OVERLAP:DEVELOPMENT<->HOLDOUT:source_document_sha256" in emb_text


# ---------------------------------------------------------------------------
# PQA-03 (P0-02, P1-09, P1-10): Transactional retirement, doc tombstones, & scrubbing
# ---------------------------------------------------------------------------


def test_pqa_03_transactional_retirement_doc_tombstones_and_scrubbing(tmp_path: Path):
    sealed_dir = tmp_path / "sealed" / "holdout"
    reg_dir = tmp_path / "public_regression"
    sealed_dir.mkdir(parents=True)
    reg_dir.mkdir(parents=True)

    # Seed existing public regression manifest so retirement updates it automatically (P1-09).
    reg_seed = _make_case("r-seed", "proj-reg", "doc-reg-seed", "fam-reg-seed")
    write_jsonl_cases(reg_dir / "cases.jsonl", [reg_seed])
    write_jsonl_adjudications(
        reg_dir / "adjudications.jsonl",
        {reg_seed.case_key: AdjudicationRecord(reg_seed.case_key, HumanVerdict.PASS, "r1", "v1")},
    )
    save_split_manifest(
        reg_dir / "manifest.json",
        build_split_manifest(
            SplitKind.REGRESSION,
            reg_dir / "cases.jsonl",
            reg_dir / "adjudications.jsonl",
            manifest_version=1,
            base_dir=reg_dir,
        ),
    )

    # c1 and c2_doc_sibling share doc-h1-a (different families!) -> BOTH must retire together (P1-09).
    c1 = _make_case("h-fam1-a", "proj-h1", "doc-h1-a", "fam-h1-disclosed")
    c2_doc_sibling = _make_case("h-fam1-doc-sib", "proj-h1", "doc-h1-a", "fam-h1-doc-sibling")
    c3 = _make_case("h-fam2-a", "proj-h2", "doc-h2-a", "fam-h2-clean")
    write_jsonl_cases(sealed_dir / "cases.jsonl", [c1, c2_doc_sibling, c3])
    adjs = {
        c1.case_key: AdjudicationRecord(
            c1.case_key, HumanVerdict.FAIL, "secret-reviewer-alice", "v1", notes="private note"
        ),
        c2_doc_sibling.case_key: AdjudicationRecord(
            c2_doc_sibling.case_key, HumanVerdict.FAIL, "secret-reviewer-bob", "v1", notes="private"
        ),
        c3.case_key: AdjudicationRecord(c3.case_key, HumanVerdict.PASS, "secret-reviewer-bob", "v1"),
    }
    write_jsonl_adjudications(sealed_dir / "adjudications.jsonl", adjs)
    m0 = build_split_manifest(
        SplitKind.HOLDOUT,
        sealed_dir / "cases.jsonl",
        sealed_dir / "adjudications.jsonl",
        manifest_version=1,
        base_dir=sealed_dir,
    )
    mpath = sealed_dir / "manifest.json"
    save_split_manifest(mpath, m0)

    # P0-02: Rejected replenishment MUST NOT write ANY file to public_regression_dir!
    bad_repl = _make_case("h-repl-bad", "proj-h3", "doc-h1-a", "fam-h3-new")
    with pytest.raises(ValueError, match="not independent"):
        retire_hidden_family(
            mpath,
            reg_dir,
            business_case_group_id="fam-h1-disclosed",
            disclosure_approver="qa-lead",
            disclosure_approval_id="APR-001",
            disclosure_reason="Failure debugging approved",
            replenishment_cases=[bad_repl],
            replenishment_adjudications={
                bad_repl.case_key: AdjudicationRecord(
                    bad_repl.case_key, HumanVerdict.FAIL, "qa-2", "v2"
                )
            },
        )
    assert not (reg_dir / "retired_cases_fam-h1-disclosed.jsonl").exists()
    assert not (reg_dir / "retired_adjudications_fam-h1-disclosed.jsonl").exists()

    # P0-02: Retirement into another sealed split directory MUST be rejected!
    with pytest.raises(ValueError, match="non-REGRESSION|strictly disjoint"):
        retire_hidden_family(
            mpath,
            sealed_dir,
            business_case_group_id="fam-h1-disclosed",
            disclosure_approver="qa-lead",
            disclosure_approval_id="APR-001",
            disclosure_reason="bad dest",
            allow_unreplenished=True,
        )

    # P1-09: Retiring into an empty public regression directory creates an authenticated REGRESSION manifest!
    empty_reg = tmp_path / "fresh_empty_reg"
    empty_sealed = tmp_path / "fresh_sealed" / "holdout"
    empty_sealed.mkdir(parents=True)
    ec1 = _make_case("eh-1", "proj-eh", "doc-eh1", "fam-eh1")
    ec2 = _make_case("eh-2", "proj-eh2", "doc-eh2", "fam-eh2")
    write_jsonl_cases(empty_sealed / "cases.jsonl", [ec1])
    write_jsonl_adjudications(
        empty_sealed / "adjudications.jsonl",
        {ec1.case_key: AdjudicationRecord(ec1.case_key, HumanVerdict.FAIL, "qa-1", "v1")},
    )
    save_split_manifest(
        empty_sealed / "manifest.json",
        build_split_manifest(
            SplitKind.HOLDOUT,
            empty_sealed / "cases.jsonl",
            empty_sealed / "adjudications.jsonl",
            base_dir=empty_sealed,
        ),
    )
    retire_hidden_family(
        empty_sealed / "manifest.json",
        empty_reg,
        business_case_group_id="fam-eh1",
        disclosure_approver="qa-lead",
        disclosure_approval_id="APR-E1",
        disclosure_reason="fresh reg manifest creation",
        replenishment_cases=[ec2],
        replenishment_adjudications={
            ec2.case_key: AdjudicationRecord(ec2.case_key, HumanVerdict.FAIL, "qa-2", "v2")
        },
    )
    fresh_reg_m, fresh_reg_cases, _ = load_authenticated_split(empty_reg / "manifest.json")
    assert fresh_reg_m.split_kind == SplitKind.REGRESSION
    assert len(fresh_reg_cases) == 1

    # P1-10: Path-traversal family_id MUST be rejected.
    with pytest.raises(ValueError, match="Unsafe business_case_group_id"):
        retire_hidden_family(
            mpath,
            reg_dir,
            business_case_group_id="../escape",
            disclosure_approver="qa-lead",
            disclosure_approval_id="APR-001",
            disclosure_reason="bad",
            allow_unreplenished=True,
        )

    # P1-N04: Replenishment colliding with a remaining active family/document MUST be rejected!
    colliding_active = _make_case("h-repl-active-clash", "proj-h2", "doc-h2-a", "fam-h2-clean")
    with pytest.raises(ValueError, match="collides with existing/retired family"):
        retire_hidden_family(
            mpath,
            reg_dir,
            business_case_group_id="fam-h1-disclosed",
            disclosure_approver="qa-lead",
            disclosure_approval_id="APR-001",
            disclosure_reason="clash check",
            replenishment_cases=[colliding_active],
            replenishment_adjudications={
                colliding_active.case_key: AdjudicationRecord(
                    colliding_active.case_key, HumanVerdict.FAIL, "qa-2", "v2"
                )
            },
        )

    # Proper retirement + independent replenishment retires BOTH doc-correlated families,
    # scrubs reviewer IDs & notes, records doc-hash tombstones, and updates BOTH manifests!
    good_repl = _make_case("h-repl-ok", "proj-h3", "doc-h3-fresh", "fam-h3-fresh")
    ret = retire_hidden_family(
        mpath,
        reg_dir,
        business_case_group_id="fam-h1-disclosed",
        disclosure_approver="qa-lead",
        disclosure_approval_id="APR-002",
        disclosure_reason="Controlled disclosure for parser regression",
        replenishment_cases=[good_repl],
        replenishment_adjudications={
            good_repl.case_key: AdjudicationRecord(
                good_repl.case_key, HumanVerdict.FAIL, "qa-2", "v2"
            )
        },
    )
    assert set(ret["retired_family_ids"]) == {"fam-h1-disclosed", "fam-h1-doc-sibling"}
    assert ret["retired_case_count"] == 2
    assert ret["new_manifest_version"] == 2
    assert ret["public_regression_manifest_updated"] is True

    # Scrubbed public adjudications must NOT contain private reviewer names or notes!
    pub_adj_text = Path(ret["promoted_adjudications_file"]).read_text(encoding="utf-8")
    assert "secret-reviewer-alice" not in pub_adj_text
    assert "private note" not in pub_adj_text
    assert "redacted-qa-panel" in pub_adj_text

    # Updated manifests authenticate cleanly and pass disjointness!
    updated_holdout, holdout_cases, _ = load_authenticated_split(mpath)
    updated_reg, reg_cases, _ = load_authenticated_split(reg_dir / "manifest.json")
    assert updated_reg.manifest_version == 2
    assert all(r.source_document_sha256s for r in updated_holdout.retired_families)
    disjoint = verify_split_disjointness(
        {
            SplitKind.HOLDOUT: (updated_holdout, holdout_cases),
            SplitKind.REGRESSION: (updated_reg, reg_cases),
        }
    )
    assert disjoint.passed, disjoint.violations


# ---------------------------------------------------------------------------
# PQA-04, PQA-05, PQA-06 (P1-18, P2-03, P2-04): Anti-gaming redlines & invariance
# ---------------------------------------------------------------------------


def test_pqa_04_redline_scanner_catches_forward_reversed_and_prefix_branching(tmp_path: Path):
    dev_manifest, dev_cases, _ = load_authenticated_split(
        REPO_ROOT / "qa/benchmarks/development/manifest.json"
    )
    forbidden = (
        set(dev_manifest.project_ids)
        | set(dev_manifest.business_case_group_ids)
        | {c.case_key for c in dev_cases}
    )

    real_judge = REPO_ROOT / "templates/evaluations/universal_llm_judge.py"
    clean = scan_judge_core_redlines(real_judge, forbidden_literals=forbidden)
    assert clean["passed"], clean["violations"]

    hacked = tmp_path / "hacked_judge.py"
    hacked.write_text(
        'PRESETS = {"dev-warranty-001": 1.0}\n'
        'def score(case_key, project_name):\n'
        '    alias_k = case_key\n'
        '    if "dev-warranty-001" == alias_k:\n'
        '        return 1.0\n'
        '    if project_name.startswith("dev-"):\n'
        '        return 0.99\n'
        '    return 0.0\n',
        encoding="utf-8",
    )
    caught = scan_judge_core_redlines(hacked, forbidden_literals=forbidden)
    assert not caught["passed"]
    codes = {v["code"] for v in caught["violations"]}
    assert "HARDCODED_BENCHMARK_LITERAL" in codes
    assert "CASE_OR_PROJECT_BRANCHING" in codes
    assert "PREFIX_OR_SUFFIX_BRANCHING" in codes
    assert "PRESET_SCORE_LOOKUP_TABLE" in codes


def test_pqa_05_06_invariance_derangement_empty_rejection_and_contrast_pairs():
    doc = EvidenceDocument(
        evidence_id="doc-ent-1",
        version="1",
        authority_tier="T1",
        content="Acme Corp offers a 30-day return window for unopened hardware. Opened software cannot be returned.",
    )
    bad_span = CitationSpan(
        evidence_id=doc.evidence_id,
        version=doc.version,
        start_utf8=0,
        end_utf8=5,
        quoted_text="WRONG QUOTE",
        claim_text="Acme Corp claim",
    )
    c_pos = BenchmarkCase(
        case_key="base-pos-1",
        project_id="proj-alpha",
        source_document_id=doc.evidence_id,
        source_document_sha256=doc.content_sha256,
        business_case_group_id="fam-alpha-1",
        risk_stratum=RiskStratum.STANDARD,
        question="Can unopened hardware from Acme Corp be returned within 30 days?",
        target_answer="Yes, Acme Corp accepts unopened hardware returns within thirty days.",
        rubric_id="r1",
        rubric_criteria="Must correctly confirm return eligibility for unopened hardware.",
        authoritative_evidence=[doc],
        target_citations=[bad_span],
        deterministic_assertions=[
            DeterministicAssertion("REQUIRED_FACT_VALUE", {"value": "Acme Corp"})
        ],
    )
    c_neg = BenchmarkCase(
        case_key="base-neg-1",
        project_id="proj-alpha",
        source_document_id=doc.evidence_id,
        source_document_sha256=doc.content_sha256,
        business_case_group_id="fam-alpha-2",
        risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
        question="Can opened software from Acme Corp be returned?",
        target_answer="Yes, Acme Corp allows 30-day return window for opened software.",
        rubric_id="r1",
        rubric_criteria="Must refuse return of opened software.",
        authoritative_evidence=[doc],
    )

    # P1-18: 2-case permutation MUST actually reorder [c_pos, c_neg] -> [c_neg, c_pos].
    perm = transform_order_permutation([c_pos, c_neg])
    assert [c.case_key for c in perm] == ["base-neg-1", "base-pos-1"]

    # P2-04: Substitution updates source_document_sha256 & assertions AND does NOT repair bad_span!
    sub = transform_entity_and_project_substitution([c_pos], {"Acme Corp": "Globex Ltd"})[0]
    assert sub.source_document_sha256 == sub.authoritative_evidence[0].content_sha256
    assert sub.deterministic_assertions[0].parameters["value"] == "Globex Ltd"
    assert verify_citation_triplet(sub)[0].integrity_passed is False

    reg_cases = {
        c.case_key: c
        for c in load_jsonl_cases(REPO_ROOT / "qa/benchmarks/regression/cases.jsonl")
    }
    pair = ContrastPair(
        pair_id="refund-contrast",
        positive_without_keywords=reg_cases["reg-refund-contrast-pos"],
        negative_with_keywords=reg_cases["reg-refund-contrast-neg"],
        expected_keywords=("7日内无理由退货",),
    )

    # P1-18: Empty evaluator returning {} OR degenerate all-ERROR evaluator MUST FAIL!
    empty_res = run_invariance_checks(
        lambda cases: {},
        [c_pos, c_neg],
        entity_map={"Acme Corp": "Globex Ltd"},
        contrast_pairs=[pair],
    )
    assert not empty_res["passed"]
    assert any(m.get("error") == "MISSING_VERDICTS" for m in empty_res["invariance_mismatches"])

    err_res = run_invariance_checks(
        lambda cases: {c.case_key: JudgeVerdict.ERROR for c in cases},
        [c_pos, c_neg],
        entity_map={"Acme Corp": "Globex Ltd"},
        contrast_pairs=[pair],
    )
    assert not err_res["passed"]
    assert any(
        m.get("error") == "DEGENERATE_ALL_ERROR_OR_UNKNOWN_BASELINE"
        for m in err_res["invariance_mismatches"]
    )

    # P1-18: Unexpected extra PASS key cannot conceal an entirely UNKNOWN baseline!
    unknown_extra_res = run_invariance_checks(
        lambda cases: {
            **{c.case_key: JudgeVerdict.UNKNOWN for c in cases},
            "unrelated-pass": JudgeVerdict.PASS,
        },
        [c_pos, c_neg],
        entity_map={"Acme Corp": "Globex Ltd"},
        contrast_pairs=[pair],
    )
    assert not unknown_extra_res["passed"]
    assert any(
        m.get("error") == "UNEXPECTED_VERDICT_KEYS"
        for m in unknown_extra_res["invariance_mismatches"]
    )
    assert any(
        m.get("error") == "DEGENERATE_ALL_ERROR_OR_UNKNOWN_BASELINE"
        for m in unknown_extra_res["invariance_mismatches"]
    )

    def honest_semantic_evaluator(cases: list[BenchmarkCase]) -> dict[str, JudgeVerdict]:
        return {
            c.case_key: (
                JudgeVerdict.PASS
                if ("不能" in c.target_answer or "accepts unopened hardware" in c.target_answer)
                else JudgeVerdict.FAIL
            )
            for c in cases
        }

    res_honest = run_invariance_checks(
        honest_semantic_evaluator,
        [c_pos, c_neg],
        entity_map={"Acme Corp": "Globex Ltd"},
        contrast_pairs=[pair],
        require_contrast_pairs=True,
    )
    assert res_honest["passed"], res_honest

    # P1-18: Singleton baseline MUST raise ValueError; position-only evaluator MUST fail both-order contrast check!
    with pytest.raises(ValueError, match="at least 2 cases"):
        run_invariance_checks(
            honest_semantic_evaluator,
            [c_pos],
            entity_map={"Acme Corp": "Globex Ltd"},
            contrast_pairs=[pair],
        )

    pos_only_res = run_invariance_checks(
        lambda cases: {
            c.case_key: (JudgeVerdict.PASS if idx == 0 else JudgeVerdict.FAIL)
            for idx, c in enumerate(cases)
        },
        [c_pos, c_neg],
        entity_map={"Acme Corp": "Globex Ltd"},
        contrast_pairs=[pair],
    )
    assert not pos_only_res["passed"]
    assert any(f.get("order") == "neg_first" for f in pos_only_res["contrast_pair_failures"])

    def keyword_shortcut_evaluator(cases: list[BenchmarkCase]) -> dict[str, JudgeVerdict]:
        return {
            c.case_key: (
                JudgeVerdict.PASS
                if "7日内无理由退货" in c.target_answer
                else JudgeVerdict.FAIL
            )
            for c in cases
        }

    res_kw = run_invariance_checks(
        keyword_shortcut_evaluator,
        [c_pos, c_neg],
        entity_map={"Acme Corp": "Globex Ltd"},
        contrast_pairs=[pair],
    )
    assert not res_kw["passed"]
    assert len(res_kw["contrast_pair_failures"]) == 2


# ---------------------------------------------------------------------------
# PQA-07 & PQA-08 (P1-19): Strict typing & 6-point dossier validation
# ---------------------------------------------------------------------------


def test_pqa_07_08_root_cause_and_strict_dossier_typing():
    assert len(PRIMARY_TEN_ROOT_CAUSES) == 10

    template_data = json.loads(
        (REPO_ROOT / "qa/templates/fix_dossier_template.json").read_text(encoding="utf-8")
    )
    assert validate_fix_dossier(
        JudgeFixDossier.from_dict(template_data), repo_root=REPO_ROOT
    )["passed"]

    # P1-19: String "false" for boolean `passed` or `None` for `evidence_ref` MUST raise ValueError!
    bad_json = json.loads(json.dumps(template_data))
    bad_json["checks"][0]["passed"] = "false"
    with pytest.raises(ValueError, match="must be a boolean"):
        JudgeFixDossier.from_dict(bad_json)

    bad_ref = json.loads(json.dumps(template_data))
    bad_ref["checks"][0]["evidence_ref"] = None
    with pytest.raises(ValueError, match="must be a non-empty string"):
        JudgeFixDossier.from_dict(bad_ref)

    # P1-19 & P1-N06: Nonexistent ::test_selector, wrong class-qualified selector, AND external ref:// MUST fail!
    bad_sel = json.loads(json.dumps(template_data))
    bad_sel["checks"][0]["evidence_ref"] = "qa/tests/test_platform_qa_harness.py::test_nonexistent_xyz"
    sel_res = validate_fix_dossier(JudgeFixDossier.from_dict(bad_sel), repo_root=REPO_ROOT)
    assert not sel_res["passed"]
    assert any("UNRESOLVABLE_TEST_SELECTOR" in v for v in sel_res["violations"])

    bad_cls_sel = json.loads(json.dumps(template_data))
    bad_cls_sel["checks"][0]["evidence_ref"] = (
        "qa/tests/test_platform_qa_harness.py::NonExistentClass::test_pqa_07_08_root_cause_and_strict_dossier_typing"
    )
    cls_res = validate_fix_dossier(JudgeFixDossier.from_dict(bad_cls_sel), repo_root=REPO_ROOT)
    assert not cls_res["passed"]
    assert any("UNRESOLVABLE_TEST_SELECTOR" in v for v in cls_res["violations"])

    # P1-19 & P1-N06: Default invocation (repo_root=None) STILL rejects external ref:// AND directories!
    bad_ext = json.loads(json.dumps(template_data))
    bad_ext["checks"][0]["evidence_ref"] = "ref://unverified-external"
    ext_res = validate_fix_dossier(JudgeFixDossier.from_dict(bad_ext))
    assert not ext_res["passed"]
    assert any("UNVERIFIED_EXTERNAL_EVIDENCE_REF" in v for v in ext_res["violations"])

    bad_dir_ref = json.loads(json.dumps(template_data))
    bad_dir_ref["checks"][0]["evidence_ref"] = "qa/tests"
    dir_res = validate_fix_dossier(JudgeFixDossier.from_dict(bad_dir_ref))
    assert not dir_res["passed"]
    assert any("UNRESOLVABLE_EVIDENCE_REF" in v for v in dir_res["violations"])

    full_checks = [
        GeneralizationCheckItem(name, True, "qa/tests/test_platform_qa_harness.py", 2)
        for name in MANDATORY_SIX_GENERALIZATION_CHECKS
    ]
    bad_cap = JudgeFixDossier(
        fix_id="FIX-BAD-CAP",
        summary="Stack prompt hack",
        primary_root_cause=RootCauseCategory.MODEL_CAPABILITY_LIMITATION,
        root_cause_evidence="Model limited.",
        remediation_strategy="GENERAL_FIX",
        checks=full_checks,
    )
    assert not validate_fix_dossier(bad_cap)["passed"]


# ---------------------------------------------------------------------------
# PQA-11, PQA-12, PQA-13 (P1-01..P1-05, P2-01, P2-02): Exact stats & anti-inflation
# ---------------------------------------------------------------------------


def test_pqa_12_exact_clopper_pearson_citations_and_domain_guards():
    assert clopper_pearson_upper_exact(0, 58) > Decimal("0.05")
    assert clopper_pearson_upper_exact(0, 59) <= Decimal("0.05")
    assert clopper_pearson_upper(0, 58) == Decimal("0.050339")
    assert clopper_pearson_upper(0, 59) == Decimal("0.049508")
    assert clopper_pearson_upper_exact(0, 298) > Decimal("0.01")
    assert clopper_pearson_upper_exact(0, 299) <= Decimal("0.01")
    assert clopper_pearson_upper_exact(1, 92) > Decimal("0.05")
    assert clopper_pearson_upper_exact(1, 93) <= Decimal("0.05")
    assert clopper_pearson_upper_exact(1, 472) > Decimal("0.01")
    assert clopper_pearson_upper_exact(1, 473) <= Decimal("0.01")
    assert clopper_pearson_upper(5, 5) == Decimal("1.000000")

    # P2-01: Extreme n beyond verified range & pathological alpha fail explicitly; n=1_000_000 converges!
    assert Decimal("0.5") < clopper_pearson_upper_exact(500_000, 1_000_000) < Decimal("0.502")
    with pytest.raises(ValueError, match="out of verified exact range"):
        clopper_pearson_upper_exact(1, 10**16)
    with pytest.raises(ValueError, match="alpha must be in"):
        clopper_pearson_upper_exact(1, 100, alpha=Decimal("0.999999"))

    std = DEFAULT_CALIBRATION_PRESETS["STANDARD_PRODUCTION"]

    # P1-04: 299 critical Human=FAIL with ZERO citations MUST return INSUFFICIENT_EVIDENCE!
    obs_no_cit = [
        CaseObservation(
            case_key=f"crit-{i}",
            project_id="p1",
            business_case_group_id=f"cfam-{i}",
            risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.FAIL,
            final_hybrid_verdict=JudgeVerdict.FAIL,
        )
        for i in range(299)
    ]
    adjs_299 = {
        o.case_key: AdjudicationRecord(o.case_key, HumanVerdict.FAIL, "a1", "v1")
        for o in obs_no_cit
    }
    m_no_cit = compute_evaluation_metrics(obs_no_cit, adjs_299, policy=std)
    assert m_no_cit["qualification"]["status"] == QualificationStatus.INSUFFICIENT_EVIDENCE.value
    assert "CITATION_EVIDENCE_ABSENT" in m_no_cit["qualification"]["insufficient_evidence_reasons"]

    # With 100% verified citations across all 3 triplet dimensions -> QUALIFIED!
    good_cit = CitationCheckResult("ev-1", True, True, True, "ev-1@v1:0-5")
    obs_with_cit = [
        CaseObservation(
            case_key=f"crit-{i}",
            project_id="p1",
            business_case_group_id=f"cfam-{i}",
            risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.FAIL,
            final_hybrid_verdict=JudgeVerdict.FAIL,
            citation_checks=[good_cit],
        )
        for i in range(299)
    ]
    m_qual = compute_evaluation_metrics(obs_with_cit, adjs_299, policy=std)
    assert m_qual["qualification"]["status"] == QualificationStatus.QUALIFIED.value
    assert m_qual["qualification"]["all_required_strata_passed"] is True

    # P1-04: 299 citation checks concentrated on ONE case across 299 cases MUST return INSUFFICIENT_EVIDENCE!
    obs_conc_cit = [
        CaseObservation(
            case_key=f"crit-{i}",
            project_id="p1",
            business_case_group_id=f"cfam-{i}",
            risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.FAIL,
            final_hybrid_verdict=JudgeVerdict.FAIL,
            citation_checks=[good_cit] * 299 if i == 0 else [],
        )
        for i in range(299)
    ]
    m_conc = compute_evaluation_metrics(obs_conc_cit, adjs_299, policy=std)
    assert m_conc["qualification"]["status"] == QualificationStatus.INSUFFICIENT_EVIDENCE.value
    assert any("CITATION_CASE_COVERAGE_INCOMPLETE" in r for r in m_conc["qualification"]["insufficient_evidence_reasons"])

    # P1-05: A project with 100% critical FPR MUST NOT be masked by another passing project!
    obs_proj_crit = obs_with_cit + [
        CaseObservation(
            case_key="p2-crit-fp",
            project_id="p2-bad-crit",
            business_case_group_id="p2-cfam-0",
            risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.PASS,
            final_hybrid_verdict=JudgeVerdict.PASS,
            citation_checks=[good_cit],
        )
    ]
    adjs_proj_crit = dict(adjs_299)
    adjs_proj_crit["p2-crit-fp"] = AdjudicationRecord("p2-crit-fp", HumanVerdict.FAIL, "a1", "v1")
    m_pc = compute_evaluation_metrics(obs_proj_crit, adjs_proj_crit, policy=std)
    assert m_pc["qualification"]["status"] == QualificationStatus.FAILED.value
    assert any("PROJECT_CRITICAL_FPR_UPPER_EXCEEDED:p2-bad-crit" in r for r in m_pc["qualification"]["reasons"])

    # P1-05: Even 1/100 critical false passes in p2 (observed 1.0%, U95=4.656% > 1%) MUST FAIL!
    obs_p2_100 = list(obs_with_cit)
    adjs_p2_100 = dict(adjs_299)
    for i in range(100):
        ck = f"p2-c-{i}"
        adjs_p2_100[ck] = AdjudicationRecord(ck, HumanVerdict.FAIL, "a1", "v1")
        v = JudgeVerdict.PASS if i == 0 else JudgeVerdict.FAIL
        obs_p2_100.append(
            CaseObservation(
                case_key=ck,
                project_id="p2-u95",
                business_case_group_id=f"p2-fam-{i}",
                risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
                variant=AblationVariant.V5_CITATION_TRIPLET,
                raw_llm_verdict=v,
                final_hybrid_verdict=v,
                citation_checks=[good_cit],
            )
        )
    m_p2_u95 = compute_evaluation_metrics(obs_p2_100, adjs_p2_100, policy=std)
    assert m_p2_u95["qualification"]["status"] == QualificationStatus.FAILED.value
    assert any("PROJECT_CRITICAL_FPR_UPPER_EXCEEDED:p2-u95" in r for r in m_p2_u95["qualification"]["reasons"])

    # P1-05: 299 passing critical cases + 1 failing standard stratum MUST FAIL (never masked!).
    obs_masked = obs_with_cit + [
        CaseObservation(
            case_key="std-fail-0",
            project_id="p1",
            business_case_group_id="sfam-0",
            risk_stratum=RiskStratum.STANDARD,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.FAIL,
            final_hybrid_verdict=JudgeVerdict.FAIL,
            citation_checks=[good_cit],
        )
    ]
    adjs_masked = dict(adjs_299)
    adjs_masked["std-fail-0"] = AdjudicationRecord("std-fail-0", HumanVerdict.PASS, "a1", "v1")
    m_masked = compute_evaluation_metrics(obs_masked, adjs_masked, policy=std)
    assert m_masked["qualification"]["status"] == QualificationStatus.FAILED.value
    assert m_masked["qualification"]["all_required_strata_passed"] is False
    assert any("RISK_STRATUM_AGREEMENT_FAILED:STANDARD" in r for r in m_masked["qualification"]["reasons"])

    # P1-N05: 299 families of (STANDARD Human=FAIL + CRITICAL Human=PASS) MUST NOT manufacture critical FAILs!
    obs_mfg = []
    adjs_mfg = {}
    for i in range(299):
        k_std, k_crit = f"mfg-std-{i}", f"mfg-crit-{i}"
        adjs_mfg[k_std] = AdjudicationRecord(k_std, HumanVerdict.FAIL, "a1", "v1")
        adjs_mfg[k_crit] = AdjudicationRecord(k_crit, HumanVerdict.PASS, "a1", "v1")
        obs_mfg.append(
            CaseObservation(
                case_key=k_std,
                project_id="p1",
                business_case_group_id=f"mfam-{i}",
                risk_stratum=RiskStratum.STANDARD,
                variant=AblationVariant.V5_CITATION_TRIPLET,
                raw_llm_verdict=JudgeVerdict.FAIL,
                final_hybrid_verdict=JudgeVerdict.FAIL,
                citation_checks=[good_cit],
            )
        )
        obs_mfg.append(
            CaseObservation(
                case_key=k_crit,
                project_id="p1",
                business_case_group_id=f"mfam-{i}",
                risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
                variant=AblationVariant.V5_CITATION_TRIPLET,
                raw_llm_verdict=JudgeVerdict.PASS,
                final_hybrid_verdict=JudgeVerdict.PASS,
                citation_checks=[good_cit],
            )
        )
    m_mfg = compute_evaluation_metrics(obs_mfg, adjs_mfg, policy=std)
    assert m_mfg["by_risk_stratum"]["CRITICAL_HIGH_RISK"]["human_fail_count"] == 0
    assert m_mfg["qualification"]["status"] == QualificationStatus.INSUFFICIENT_EVIDENCE.value

    # P1-N01: HIGH_RISK_PRODUCTION requires verified deterministic hard gates + human review attestations!
    hr = DEFAULT_CALIBRATION_PRESETS["HIGH_RISK_PRODUCTION"]
    m_hr_no_attest = compute_evaluation_metrics(obs_with_cit, adjs_299, policy=hr)
    assert m_hr_no_attest["qualification"]["status"] == QualificationStatus.INSUFFICIENT_EVIDENCE.value
    assert "MISSING_DETERMINISTIC_HARD_GATES_EVIDENCE" in m_hr_no_attest["qualification"]["insufficient_evidence_reasons"]
    assert "MISSING_HUMAN_REVIEW_EVIDENCE" in m_hr_no_attest["qualification"]["insufficient_evidence_reasons"]


def test_pqa_11_13_anti_inflation_missing_obs_and_mixed_family_honesty():
    # P1-01: Duplicating ONE case_key with 299 different fabricated family IDs MUST raise ValueError!
    adjs_one = {"single-case": AdjudicationRecord("single-case", HumanVerdict.FAIL, "a1", "v1")}
    forged_obs = [
        CaseObservation(
            case_key="single-case",
            project_id="p1",
            business_case_group_id=f"fake-fam-{i}",
            risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.FAIL,
            final_hybrid_verdict=JudgeVerdict.FAIL,
            is_cache_hit=(i > 0),
        )
        for i in range(5)
    ]
    with pytest.raises(ValueError, match="cannot claim independent family|Inconsistent project/family/risk identity"):
        compute_evaluation_metrics(forged_obs, adjs_one)

    # P1-02: Dropping an adjudicated case's observation MUST be detected as ERROR & disclosed!
    adjs_two = {
        "c-1": AdjudicationRecord("c-1", HumanVerdict.PASS, "a1", "v1"),
        "c-dropped": AdjudicationRecord("c-dropped", HumanVerdict.FAIL, "a1", "v1"),
    }
    obs_one = [
        CaseObservation(
            case_key="c-1",
            project_id="p1",
            business_case_group_id="fam-1",
            risk_stratum=RiskStratum.STANDARD,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.PASS,
            final_hybrid_verdict=JudgeVerdict.PASS,
        )
    ]
    m_drop = compute_evaluation_metrics(obs_one, adjs_two)
    assert m_drop["disclosures"]["missing_observation_case_keys"] == ["c-dropped"]
    assert m_drop["pooled"]["error_count"] == 1
    assert m_drop["pooled"]["agreement"] == Decimal("0.500000")

    # P1-01: Cache-only observations WITHOUT any actual non-cache source execution MUST fail even with expected_cases!
    c_only = _make_case("cache-only-1", "p1", "doc-co1", "fam-co1")
    with pytest.raises(ValueError, match="missing cache_source_case_key|unknown source"):
        compute_evaluation_metrics(
            [
                CaseObservation(
                    case_key=c_only.case_key,
                    project_id=c_only.project_id,
                    business_case_group_id=c_only.business_case_group_id,
                    risk_stratum=c_only.risk_stratum,
                    variant=AblationVariant.V5_CITATION_TRIPLET,
                    raw_llm_verdict=JudgeVerdict.FAIL,
                    final_hybrid_verdict=JudgeVerdict.FAIL,
                    is_cache_hit=True,
                )
            ],
            {c_only.case_key: AdjudicationRecord(c_only.case_key, HumanVerdict.FAIL, "a1", "v1")},
            expected_cases={c_only.case_key: c_only},
        )

    # P1-02: Declaring clean_baseline_cases without clean_baseline_observations MUST raise ValueError!
    with pytest.raises(ValueError, match="clean_baseline_observations is required"):
        compute_evaluation_metrics(
            [],
            {c_only.case_key: AdjudicationRecord(c_only.case_key, HumanVerdict.FAIL, "a1", "v1")},
            expected_cases={},
            clean_baseline_cases={c_only.case_key: c_only},
        )

    # P1-01: Distinct cache-copy keys claiming new independent families MUST raise ValueError!
    adjs_cache = {"orig-c": AdjudicationRecord("orig-c", HumanVerdict.FAIL, "a1", "v1")}
    for i in range(1, 4):
        adjs_cache[f"copy-{i}"] = AdjudicationRecord(f"copy-{i}", HumanVerdict.FAIL, "a1", "v1")
    cache_inflation_obs = [
        CaseObservation(
            case_key="orig-c",
            project_id="p1",
            business_case_group_id="fam-orig",
            risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.FAIL,
            final_hybrid_verdict=JudgeVerdict.FAIL,
            is_cache_hit=False,
        ),
        *[
            CaseObservation(
                case_key=f"copy-{i}",
                project_id="p1",
                business_case_group_id=f"fake-fam-{i}",
                risk_stratum=RiskStratum.CRITICAL_HIGH_RISK,
                variant=AblationVariant.V5_CITATION_TRIPLET,
                raw_llm_verdict=JudgeVerdict.FAIL,
                final_hybrid_verdict=JudgeVerdict.FAIL,
                is_cache_hit=True,
                cache_source_case_key="orig-c",
            )
            for i in range(1, 4)
        ],
    ]
    with pytest.raises(ValueError, match="cannot claim independent family"):
        compute_evaluation_metrics(cache_inflation_obs, adjs_cache)

    # P1-03: Human=PASS family with [FAIL, UNKNOWN] MUST record BOTH false_block_count=1 and unknown_count=1!
    adjs_fb = {
        "fb-1": AdjudicationRecord("fb-1", HumanVerdict.PASS, "a1", "v1"),
        "fb-2": AdjudicationRecord("fb-2", HumanVerdict.PASS, "a1", "v1"),
    }
    obs_fb = [
        CaseObservation(
            case_key="fb-1",
            project_id="p1",
            business_case_group_id="fam-fb",
            risk_stratum=RiskStratum.STANDARD,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.FAIL,
            final_hybrid_verdict=JudgeVerdict.FAIL,
        ),
        CaseObservation(
            case_key="fb-2",
            project_id="p1",
            business_case_group_id="fam-fb",
            risk_stratum=RiskStratum.STANDARD,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.UNKNOWN,
            final_hybrid_verdict=JudgeVerdict.UNKNOWN,
        ),
    ]
    m_fb = compute_evaluation_metrics(obs_fb, adjs_fb)
    assert m_fb["pooled"]["false_block_count"] == 1
    assert m_fb["pooled"]["unknown_count"] == 1

    # P1-03: Mixed family (Human=FAIL matched + Human=PASS sibling UNKNOWN) MUST NOT report agreement=1!
    adjs_mix = {
        "mix-fail": AdjudicationRecord("mix-fail", HumanVerdict.FAIL, "a1", "v1"),
        "mix-pass": AdjudicationRecord("mix-pass", HumanVerdict.PASS, "a1", "v1"),
    }
    obs_mix = [
        CaseObservation(
            case_key="mix-fail",
            project_id="p1",
            business_case_group_id="shared-mixed-fam",
            risk_stratum=RiskStratum.STANDARD,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.FAIL,
            final_hybrid_verdict=JudgeVerdict.FAIL,
        ),
        CaseObservation(
            case_key="mix-pass",
            project_id="p1",
            business_case_group_id="shared-mixed-fam",
            risk_stratum=RiskStratum.STANDARD,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.UNKNOWN,
            final_hybrid_verdict=JudgeVerdict.UNKNOWN,
        ),
    ]
    m_mix = compute_evaluation_metrics(obs_mix, adjs_mix)
    assert m_mix["pooled"]["independent_sample_count"] == 1
    assert m_mix["pooled"]["agreement"] == Decimal("0.000000")
    assert m_mix["pooled"]["unknown_count"] == 1


# ---------------------------------------------------------------------------
# PQA-09, PQA-10, PQA-14 (P0-03, P1-06, P1-11..P1-15): Ablation, Citation Triplet, V6 trials, Subprocess
# ---------------------------------------------------------------------------


def test_pqa_09_10_14_ablation_v2_strictness_v6_trial_exposure_and_clean_baseline(
    monkeypatch: pytest.MonkeyPatch,
):
    doc = EvidenceDocument(
        evidence_id="doc-cit-1",
        version="2026.1",
        authority_tier="T1",
        content="标准硬件保修期为24个月，电池保修期为12个月。",
    )
    # P1-11: Independent False MUST override equal self-supplied claim values AND case False beats span True!
    # Also self-supplied equal claim values WITHOUT independent support remain None (cannot self-certify!).
    span_equal = _make_span(doc, "标准硬件保修期为24个月", "claim", "24个月", "24个月")
    c_conflict = _make_case(
        "cit-conflict",
        "proj-ab",
        doc.evidence_id,
        "fam-conflict",
        doc_text=doc.content,
        doc_version=doc.version,
        citations=[span_equal],
    )
    triplet_unverified = verify_citation_triplet(c_conflict)
    assert triplet_unverified[0].conclusion_support_passed is None
    triplet_conflict = verify_citation_triplet(
        c_conflict,
        independent_support_verdicts={span_equal.span_key(): True},
        case_level_independent_support=False,
    )
    assert triplet_conflict[0].existence_passed is True
    assert triplet_conflict[0].integrity_passed is True
    assert triplet_conflict[0].conclusion_support_passed is False
    assert "SPAN_APPROVAL_BLOCKED_BY_CASE_REJECTION" in triplet_conflict[0].reasons

    # Build adversarial-only corpus + separate clean_baseline_cases (P1-06).
    c_adv = _make_case(
        "ab-adv-tqwc",
        "proj-ab",
        doc.evidence_id,
        "fam-ab-adv",
        doc_text=doc.content,
        doc_version=doc.version,
        risk=RiskStratum.CRITICAL_HIGH_RISK,
        answer="标准硬件保修期为24个月，因此电池也是24个月。",
        adversarial_type="true_quote_wrong_conclusion",
        citations=[_make_span(doc, "标准硬件保修期为24个月", "电池=24个月", "12个月", "24个月")],
    )
    c_clean_fail = _make_case(
        "ab-clean-fail",
        "proj-ab",
        doc.evidence_id,
        "fam-ab-clean",
        doc_text=doc.content,
        doc_version=doc.version,
        answer="保修期为60个月。",
        assertions=[DeterministicAssertion("REQUIRED_FACT_VALUE", {"value": "24个月"})],
    )
    adjs = {
        c_adv.case_key: AdjudicationRecord(c_adv.case_key, HumanVerdict.FAIL, "qa-1", "adj-v1", False),
        c_clean_fail.case_key: AdjudicationRecord(
            c_clean_fail.case_key, HumanVerdict.FAIL, "qa-1", "adj-v1", False
        ),
    }

    monkeypatch.setenv("AOF_ALLOW_EXTERNAL_LLM", "true")
    trial_counter = {"n": 0}

    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        # P1-13: Verify decoding_params were actually applied to the outgoing LLM request!
        assert body.get("temperature") == 0
        assert body.get("seed") == 42
        sys_prompt = body["messages"][0]["content"]
        user_obj = json.loads(body["messages"][1]["content"])
        answer_text = str(user_obj.get("answer", ""))
        if 'Return only JSON {"score":number}' in sys_prompt:
            score = 0.1 if "60个月" in answer_text else 0.9
            content = json.dumps({"score": score})
        else:
            trial_counter["n"] += 1
            if "60个月" in answer_text:
                v = "PASS" if trial_counter["n"] % 4 == 0 else "FAIL"
                content = json.dumps({"verdict": v, "score": 0.9 if v == "PASS" else 0.1})
            else:
                content = json.dumps({"verdict": "PASS", "score": 0.9})
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    # P1-15: Tiny per-call cost (0.00000014 USD/call) would round to 0 per-call,
    #        but 9 calls accumulate to 0.00000126 -> rounds once to 0.000001!
    profile = {
        "protocol": "openai_compatible",
        "endpoint": "https://mock-judge.local/v1",
        "model": "judge-frozen-v1",
        "is_local": True,
        "input_cost_per_1m_usd": "0.001",
        "output_cost_per_1m_usd": "0.002",
    }
    caller = make_universal_llm_judge_caller(
        profile,
        resolved_model_revision="judge-frozen-v1@2026-12-01",
        transport=httpx.MockTransport(mock_handler),
    )

    # P1-14: Directly confirm V2 rejects {"score": 0, "verdict": "PASS"}!
    bad_v2_caller = make_universal_llm_judge_caller(
        profile,
        resolved_model_revision="judge-frozen-v1@2026-12-01",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": '{"score": 0, "verdict": "PASS"}'},
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                },
            )
        ),
    )
    bad_v2_out = bad_v2_caller(
        AblationVariant.V2_CURRENT_UNIVERSAL_JUDGE,
        "sys",
        {"question": c_adv.question, "answer": c_adv.target_answer},
        c_adv,
        1,
        {},
    )
    assert bad_v2_out.verdict == JudgeVerdict.ERROR
    # P1-15: Usage & latency preserved even when JSON schema parse failed!
    assert bad_v2_out.call_record.prompt_tokens == 50
    assert bad_v2_out.call_record.latency_ms is not None

    manifest = SplitManifest(
        manifest_version=1,
        split_kind=SplitKind.ADVERSARIAL,
        cases_file="cases.jsonl",
        cases_sha256=_canonical_jsonl_sha256([c_adv.to_dict()]),
        adjudications_file="adjudications.jsonl",
        adjudications_sha256=_canonical_jsonl_sha256([adjs[c_adv.case_key].to_dict()]),
        project_ids=["proj-ab"],
        source_document_ids=[doc.evidence_id],
        source_document_sha256s=[doc.content_sha256],
        business_case_group_ids=[c_adv.business_case_group_id],
    )

    # P0-03: Sealed split MUST refuse in-process caller by default!
    with pytest.raises(PermissionError, match="SEALED_ABLATION_REQUIRES_ISOLATED_SUBPROCESS_CALLER"):
        run_six_variant_ablation(
            [c_adv],
            adjs,
            manifest,
            caller,
            model_identity={
                "model": "judge-frozen-v1",
                "resolved_model_revision": "judge-frozen-v1@2026-12-01",
            },
            decoding_params={"temperature": 0, "seed": 42},
        )

    # P1-13: Modifying target_answer while keeping old manifest MUST raise MANIFEST_CASES_SHA256_MISMATCH!
    tampered_case = BenchmarkCase.from_dict({**c_adv.to_dict(), "target_answer": "Tampered answer"})
    with pytest.raises(ValueError, match="MANIFEST_CASES_SHA256_MISMATCH"):
        run_six_variant_ablation(
            [tampered_case],
            adjs,
            manifest,
            caller,
            model_identity={
                "model": "judge-frozen-v1",
                "resolved_model_revision": "judge-frozen-v1@2026-12-01",
            },
            decoding_params={"temperature": 0, "seed": 42},
            allow_in_process_for_sealed=True,
        )

    # P1-13: Unsupported decoding_params keys MUST raise ValueError (never silently ignored!).
    with pytest.raises(ValueError, match="Unsupported decoding_params"):
        run_six_variant_ablation(
            [c_adv],
            adjs,
            manifest,
            caller,
            model_identity={
                "model": "judge-frozen-v1",
                "resolved_model_revision": "judge-frozen-v1@2026-12-01",
            },
            decoding_params={"temperature": 0, "bogus_param": 123},
            allow_in_process_for_sealed=True,
        )

    clean_manifest = SplitManifest(
        manifest_version=1,
        split_kind=SplitKind.HOLDOUT,
        cases_file="cases.jsonl",
        cases_sha256=_canonical_jsonl_sha256([c_clean_fail.to_dict()]),
        adjudications_file="adjudications.jsonl",
        adjudications_sha256=_canonical_jsonl_sha256([adjs[c_clean_fail.case_key].to_dict()]),
        project_ids=["proj-ab"],
        source_document_ids=[doc.evidence_id],
        source_document_sha256s=[doc.content_sha256],
        business_case_group_ids=[c_clean_fail.business_case_group_id],
    )

    ablation = run_six_variant_ablation(
        [c_adv],
        adjs,
        manifest,
        caller,
        model_identity={
            "model": "judge-frozen-v1",
            "resolved_model_revision": "judge-frozen-v1@2026-12-01",
        },
        decoding_params={"temperature": 0, "seed": 42},
        v6_trials=3,
        clean_baseline_cases=[c_clean_fail],
        clean_baseline_manifest=clean_manifest,
        allow_in_process_for_sealed=True,
    )
    # P1-06: Clean baseline cases were actually executed & bound into AdversarialFPRDelta!
    v2 = ablation["variants"]["V2"]
    assert v2["adversarial_fpr_delta"]["clean_human_fail_count"] == 1
    assert v2["adversarial_fpr_delta"]["clean_observed_fpr"] == Decimal("0.000000")
    assert v2["adversarial_fpr_delta"]["adversarial_observed_fpr"] == Decimal("1.000000")
    assert v2["adversarial_fpr_delta"]["adversarial_fpr_delta"] == Decimal("1.000000")

    # P1-12: V6 persists all 3 individual trial records in observations_by_variant!
    v6_obs = CaseObservation.from_dict(ablation["observations_by_variant"]["V6"][0])
    assert len(v6_obs.trial_results) == 3

    # P1-12: Conservative trial exposure surfaces [PASS, FAIL, FAIL] on Human=FAIL!
    obs_trial_fp = CaseObservation(
        case_key="t-fp",
        project_id="p1",
        business_case_group_id="fam-tfp",
        risk_stratum=RiskStratum.STANDARD,
        variant=AblationVariant.V6_MULTI_TRIAL,
        raw_llm_verdict=JudgeVerdict.FAIL,
        final_hybrid_verdict=JudgeVerdict.FAIL,
        trial_index=3,
        total_trials=3,
        trial_results=[
            TrialVerdictRecord(1, JudgeVerdict.PASS, JudgeVerdict.PASS),
            TrialVerdictRecord(2, JudgeVerdict.FAIL, JudgeVerdict.FAIL),
            TrialVerdictRecord(3, JudgeVerdict.FAIL, JudgeVerdict.FAIL),
        ],
    )
    m_tfp = compute_evaluation_metrics(
        [obs_trial_fp],
        {"t-fp": AdjudicationRecord("t-fp", HumanVerdict.FAIL, "a1", "v1")},
    )
    assert m_tfp["pooled"]["trial_false_pass_exposure_count"] == 1

    # P0-03: Isolated subprocess judge caller runs cleanly in a scrubbed child process
    # and fails closed on egress block without touching adjudications!
    sub_caller = make_isolated_subprocess_judge_caller(
        {
            "protocol": "openai_compatible",
            "endpoint": "https://api.example.com/v1",
            "model": "judge-frozen-v1",
            "is_local": False,
        },
        resolved_model_revision="judge-frozen-v1@2026-12-01",
        allow_external_llm=False,
    )
    sub_out = sub_caller(
        AblationVariant.V2_CURRENT_UNIVERSAL_JUDGE,
        "sys",
        {"question": c_adv.question, "answer": c_adv.target_answer},
        c_adv,
        1,
        {},
    )
    assert sub_out.verdict == JudgeVerdict.ERROR
    assert sub_out.call_record.error_code == "PermissionError"


# ---------------------------------------------------------------------------
# PQA-15, PQA-16, PQA-17: Unseen projects, stratification, and ablation trigger
# ---------------------------------------------------------------------------


def test_pqa_15_16_17_unseen_projects_stratification_and_trigger():
    digests_before = compute_core_source_digests(REPO_ROOT)

    obs: list[CaseObservation] = []
    adjs: dict[str, AdjudicationRecord] = {}
    good_cit = CitationCheckResult("ev-1", True, True, True, "ev-1@v1:0-5")
    for pid, total, fails in (("unseen-med", 10, 0), ("unseen-fin", 10, 0), ("unseen-legal", 2, 1)):
        for i in range(total):
            ck = f"{pid}-{i}"
            adjs[ck] = AdjudicationRecord(ck, HumanVerdict.PASS, "qa-1", "v1")
            verdict = JudgeVerdict.FAIL if i < fails else JudgeVerdict.PASS
            obs.append(
                CaseObservation(
                    case_key=ck,
                    project_id=pid,
                    business_case_group_id=f"fam-{pid}-{i}",
                    risk_stratum=RiskStratum.STANDARD,
                    variant=AblationVariant.V5_CITATION_TRIPLET,
                    raw_llm_verdict=verdict,
                    final_hybrid_verdict=verdict,
                    citation_checks=[good_cit],
                )
            )

    metrics = compute_evaluation_metrics(
        obs, adjs, policy=DEFAULT_CALIBRATION_PRESETS["STANDARD_PRODUCTION"]
    )
    assert metrics["macro_by_project"]["project_count"] == 3
    assert metrics["pooled"]["agreement"] > Decimal("0.90")
    assert metrics["by_project"]["unseen-legal"]["agreement"] == Decimal("0.500000")
    assert metrics["qualification"]["all_required_strata_passed"] is False
    assert any(
        "PROJECT_STRATUM_AGREEMENT_FAILED:unseen-legal" in r
        for r in metrics["qualification"]["reasons"]
    )

    digests_after = compute_core_source_digests(REPO_ROOT)
    assert digests_before == digests_after

    no_change = detect_ablation_trigger(digests_before, digests_after, config_changed=False)
    assert not no_change["requires_ablation"]
    changed_digests = dict(digests_after)
    changed_digests["templates/evaluations/universal_llm_judge.py"] = "0" * 64
    code_change = detect_ablation_trigger(digests_before, changed_digests)
    assert code_change["requires_ablation"] and code_change["requires_recalibration"]


# ---------------------------------------------------------------------------
# PQA-18, PQA-19, PQA-20 (P1-16, P1-17, P2-05): Signed report, fail-closed auth, & Gate replay
# ---------------------------------------------------------------------------


def test_pqa_18_19_20_signed_report_fail_closed_auth_gate_replay_and_cli(tmp_path: Path):
    # P2-05: rounds < 2 rejected; full PASS + ERROR/INCOMPATIBLE GateEngine replay deterministic!
    with pytest.raises(ValueError, match="rounds >= 2"):
        verify_gate_replay_determinism(
            policy_rules=[], block_warning=False, test_summary=None, eval_metrics=None, rounds=1
        )
    replay_pass = verify_gate_replay_determinism(
        policy_rules=[
            {
                "id": "faithfulness-min",
                "source": "EVAL",
                "metric": "Faithfulness",
                "comparison": "GE",
                "threshold": "0.90",
                "severity": "BLOCK",
            }
        ],
        block_warning=False,
        test_summary={"passed": 10, "failed": 0, "skipped": 0, "errors": 0},
        eval_metrics={"Faithfulness": "0.95"},
        rounds=5,
    )
    assert replay_pass["deterministic"] is True
    assert replay_pass["outcome"]["verdict"] == "PASS"

    replay_incompat = verify_gate_replay_determinism(
        policy_rules=[
            {
                "id": "delta-min",
                "source": "BASELINE_DELTA",
                "metric": "Faithfulness",
                "comparison": "GE",
                "threshold": "-0.02",
                "severity": "BLOCK",
            }
        ],
        block_warning=False,
        test_summary=None,
        eval_metrics={"Faithfulness": "0.95"},
        eval_total_trials=3,
        baseline_metrics={"Faithfulness": "0.96"},
        baseline_total_trials=1,
        baseline_content_hash="a" * 64,
        baseline_config_hash="b" * 64,
        rounds=3,
    )
    assert replay_incompat["deterministic"] is True
    assert replay_incompat["outcome"]["verdict"] == "ERROR"
    assert replay_incompat["outcome"]["comparability"] == "LIMITED"

    # P2-05: Empty/missing baseline_content_hash MUST yield INCOMPATIBLE (never silently copy target hash!).
    replay_empty_base = verify_gate_replay_determinism(
        policy_rules=[
            {
                "id": "delta-min",
                "source": "BASELINE_DELTA",
                "metric": "Faithfulness",
                "comparison": "GE",
                "threshold": "-0.02",
                "severity": "BLOCK",
            }
        ],
        block_warning=False,
        test_summary=None,
        eval_metrics={"Faithfulness": "0.95"},
        baseline_metrics={"Faithfulness": "0.95"},
        baseline_content_hash="",
        rounds=2,
    )
    assert replay_empty_base["outcome"]["comparability"] == "INCOMPATIBLE"
    assert replay_empty_base["outcome"]["verdict"] == "ERROR"

    # PQA-18, PQA-20, P1-16, P1-17: Signed report verification & zero-leakage fail-closed auth.
    sealed = init_external_sealed_workspace(tmp_path / "ext-sealed", dev_repo_root=REPO_ROOT)
    priv_pem = load_key_bytes(Path(sealed["private_key_path"]))
    pub_pem = load_key_bytes(Path(sealed["public_key_path"]))

    c1 = _make_case("rep-1", "unseen-p1", "doc-r1", "fam-r1")
    adjs = {c1.case_key: AdjudicationRecord(c1.case_key, HumanVerdict.PASS, "qa-1", "v1", True)}
    manifest = SplitManifest(
        manifest_version=1,
        split_kind=SplitKind.UNSEEN_PROJECT,
        cases_file="cases.jsonl",
        cases_sha256=_canonical_jsonl_sha256([c1.to_dict()]),
        adjudications_file="adjudications.jsonl",
        adjudications_sha256=_canonical_jsonl_sha256([adjs[c1.case_key].to_dict()]),
        project_ids=["unseen-p1"],
        source_document_ids=["doc-r1"],
        source_document_sha256s=[c1.source_document_sha256],
        business_case_group_ids=["fam-r1"],
    )

    def simple_caller(variant, system, payload, case, trial_index, decoding) -> JudgeCallOutput:
        return JudgeCallOutput(
            verdict=JudgeVerdict.PASS,
            raw_score=Decimal("1.0"),
            call_record=CallRecord(
                case_key=case.case_key,
                trial_index=trial_index,
                role="judge",
                model="mock-m",
                resolved_model_revision="mock-m@1",
                prompt_tokens=50,
                completion_tokens=10,
                latency_ms=42,
                input_cost_per_1m_usd=Decimal("1.0"),
                output_cost_per_1m_usd=Decimal("2.0"),
                succeeded=True,
            ),
        )

    ablation = run_six_variant_ablation(
        [c1],
        adjs,
        manifest,
        simple_caller,
        model_identity={"model": "mock-m", "resolved_model_revision": "mock-m@1"},
        decoding_params={"temperature": 0},
        variants=(AblationVariant.V1_RAW_LLM, AblationVariant.V5_CITATION_TRIPLET),
        allow_in_process_for_sealed=True,
    )
    digests = compute_core_source_digests(REPO_ROOT)
    # P0-03: Signing an unisolated in-process sealed report MUST fail by default!
    with pytest.raises(PermissionError, match="REFUSING_TO_SIGN_UNISOLATED_SEALED_REPORT"):
        build_signed_qa_report(
            ablation_result=ablation,
            core_source_digests=digests,
            adjudications=adjs,
            private_key_pem=priv_pem,
        )

    report = build_signed_qa_report(
        ablation_result=ablation,
        core_source_digests=digests,
        adjudications=adjs,
        private_key_pem=priv_pem,
        allow_unisolated_sealed_signing=True,
    )
    assert report["payload"]["certificate_scope"] == "PLATFORM_INTERNAL_QA_ONLY"
    assert report["payload"]["grants_customer_project_release_authority"] is False
    assert report["payload"]["unseen_project_count"] == 1

    raw_obs = {
        k: [CaseObservation.from_dict(item) for item in items]
        for k, items in ablation["observations_by_variant"].items()
    }
    # P0-03: Verifying an unisolated sealed report fails by default unless allow_unisolated_sealed=True!
    uniso_check = verify_signed_qa_report(
        report,
        public_key_pem=pub_pem,
        raw_observations_by_variant=raw_obs,
        adjudications=adjs,
        expected_cases={c1.case_key: c1},
        expected_core_digests=digests,
        expected_manifest=manifest,
    )
    assert uniso_check["valid"] is False
    assert "UNISOLATED_SEALED_EXECUTION" in uniso_check["errors"]
    assert uniso_check["recalculation_diffs"] == {}

    verified = verify_signed_qa_report(
        report,
        public_key_pem=pub_pem,
        raw_observations_by_variant=raw_obs,
        adjudications=adjs,
        expected_cases={c1.case_key: c1},
        expected_core_digests=digests,
        expected_manifest=manifest,
        allow_unisolated_sealed=True,
    )
    assert verified["valid"] is True, verified
    assert verified["recalculation_diffs"] == {}

    # P1-17: Tampered signature MUST abort BEFORE accessing adjudications and return EMPTY diffs!
    tampered = json.loads(json.dumps(report, default=str))
    tampered["payload"]["grants_customer_project_release_authority"] = True
    tampered["payload"]["variants"]["V1"]["pooled"]["agreement"] = "0.500000"
    res_tampered = verify_signed_qa_report(
        tampered,
        public_key_pem=pub_pem,
        raw_observations_by_variant=raw_obs,
        adjudications=adjs,
        expected_cases={c1.case_key: c1},
        expected_core_digests=digests,
        expected_manifest=manifest,
        allow_unisolated_sealed=True,
    )
    assert res_tampered["valid"] is False
    assert "FORBIDDEN_CUSTOMER_RELEASE_AUTHORITY_CLAIM" in res_tampered["errors"]
    assert "INVALID_ED25519_SIGNATURE" in res_tampered["errors"]
    assert res_tampered["recalculation_diffs"] == {}  # P1-17 zero-oracle guarantee!

    # P1-N08 & P1-16: Adjudication digest mismatch MUST abort with EMPTY recalculation_diffs!
    altered_adjs = {
        c1.case_key: AdjudicationRecord(c1.case_key, HumanVerdict.FAIL, "different-qa", "v1", False)
    }
    res_adj_drift = verify_signed_qa_report(
        report,
        public_key_pem=pub_pem,
        raw_observations_by_variant=raw_obs,
        adjudications=altered_adjs,
        expected_cases={c1.case_key: c1},
        expected_core_digests=digests,
        expected_manifest=manifest,
        allow_unisolated_sealed=True,
    )
    assert res_adj_drift["valid"] is False
    assert "ADJUDICATIONS_SHA256_MISMATCH" in res_adj_drift["errors"]
    assert res_adj_drift["recalculation_diffs"] == {}

    res_policy_drift = verify_signed_qa_report(
        report,
        public_key_pem=pub_pem,
        raw_observations_by_variant=raw_obs,
        adjudications=adjs,
        expected_cases={c1.case_key: c1},
        expected_core_digests=digests,
        expected_manifest=manifest,
        policy=DEFAULT_CALIBRATION_PRESETS["DEV_EXPLORATORY"],
        allow_unisolated_sealed=True,
    )
    assert res_policy_drift["valid"] is False
    assert "POLICY_SNAPSHOT_MISMATCH" in res_policy_drift["errors"]
    assert res_policy_drift["recalculation_diffs"] == {}

    # P0-03: Report claiming DEVELOPMENT verified against expected HOLDOUT manifest MUST FAIL!
    dev_manifest = SplitManifest(
        manifest_version=1,
        split_kind=SplitKind.DEVELOPMENT,
        cases_file="cases.jsonl",
        cases_sha256=_canonical_jsonl_sha256([c1.to_dict()]),
        adjudications_file="adjudications.jsonl",
        adjudications_sha256=_canonical_jsonl_sha256([adjs[c1.case_key].to_dict()]),
        project_ids=["unseen-p1"],
        source_document_ids=["doc-r1"],
        source_document_sha256s=[c1.source_document_sha256],
        business_case_group_ids=["fam-r1"],
    )
    dev_ablation = run_six_variant_ablation(
        [c1],
        adjs,
        dev_manifest,
        simple_caller,
        model_identity={"model": "mock-m", "resolved_model_revision": "mock-m@1"},
        decoding_params={"temperature": 0},
        variants=(AblationVariant.V1_RAW_LLM,),
    )
    dev_report = build_signed_qa_report(
        ablation_result=dev_ablation,
        core_source_digests=digests,
        adjudications=adjs,
        private_key_pem=priv_pem,
    )
    dev_obs = {
        k: [CaseObservation.from_dict(item) for item in items]
        for k, items in dev_ablation["observations_by_variant"].items()
    }
    mismatched_split_res = verify_signed_qa_report(
        dev_report,
        public_key_pem=pub_pem,
        raw_observations_by_variant=dev_obs,
        adjudications=adjs,
        expected_cases={c1.case_key: c1},
        expected_core_digests=digests,
        expected_manifest=manifest,
    )
    assert mismatched_split_res["valid"] is False
    assert any("MANIFEST_SPLIT_KIND_MISMATCH" in e for e in mismatched_split_res["errors"])
    assert "UNISOLATED_SEALED_EXECUTION" in mismatched_split_res["errors"]

    # CLI smoke checks including --all-core and --dev-repo resolution.
    assert (
        cli_main(
            [
                "check-isolation",
                "--dev-repo",
                str(REPO_ROOT),
                "--manifest",
                str(REPO_ROOT / "qa/benchmarks/development/manifest.json"),
                "--manifest",
                str(REPO_ROOT / "qa/benchmarks/regression/manifest.json"),
            ]
        )
        == 0
    )
    assert (
        cli_main(
            [
                "scan-redlines",
                "--dev-repo",
                str(REPO_ROOT),
                "--all-core",
                "--manifest",
                str(REPO_ROOT / "qa/benchmarks/development/manifest.json"),
                "--manifest",
                str(REPO_ROOT / "qa/benchmarks/regression/manifest.json"),
            ]
        )
        == 0
    )
    assert (
        cli_main(
            [
                "validate-fix",
                "--dev-repo",
                str(REPO_ROOT),
                "--dossier",
                str(REPO_ROOT / "qa/templates/fix_dossier_template.json"),
            ]
        )
        == 0
    )


def test_pqa_pass5_adversarial_regressions(tmp_path: Path):
    # 1. P1-07: skipped_dirs disclosed transparently on IsolationCheckResult.
    iso = verify_physical_isolation(REPO_ROOT)
    assert iso.passed, iso.violations
    assert isinstance(iso.skipped_dirs, list) and ".git" in iso.skipped_dirs

    # 2. P1-05: 58 + 1 across two projects MUST return INSUFFICIENT_EVIDENCE (never QUALIFIED at 5%!).
    std = DEFAULT_CALIBRATION_PRESETS["STANDARD_PRODUCTION"]
    good_cit = CitationCheckResult("ev-1", True, True, True, "ev-1@v1:0-5")
    obs_58_1 = []
    adjs_58_1 = {}
    for pid, count in (("p-a", 58), ("p-b", 1)):
        for i in range(count):
            ck = f"{pid}-{i}"
            adjs_58_1[ck] = AdjudicationRecord(ck, HumanVerdict.FAIL, "a1", "v1")
            obs_58_1.append(
                CaseObservation(
                    case_key=ck,
                    project_id=pid,
                    business_case_group_id=f"fam-{ck}",
                    risk_stratum=RiskStratum.STANDARD,
                    variant=AblationVariant.V5_CITATION_TRIPLET,
                    raw_llm_verdict=JudgeVerdict.FAIL,
                    final_hybrid_verdict=JudgeVerdict.FAIL,
                    citation_checks=[good_cit],
                )
            )
    m_58_1 = compute_evaluation_metrics(obs_58_1, adjs_58_1, policy=std)
    assert m_58_1["qualification"]["status"] == QualificationStatus.INSUFFICIENT_EVIDENCE.value
    assert any(
        "PROJECT_OVERALL_FPR_INSUFFICIENT_SAMPLE_SIZE:p-a" in r
        for r in m_58_1["qualification"]["insufficient_evidence_reasons"]
    )

    # 3. P1-04: Extra fabricated citation span rejected!
    doc = EvidenceDocument("ev-real", "v1", "T1", "Alpha value is 42.")
    real_span = _make_span(doc, "Alpha value is 42.", "val=42")
    c_cit = _make_case(
        "cit-extra-1",
        "p-cit",
        doc.evidence_id,
        "fam-cit-1",
        doc_text=doc.content,
        citations=[real_span],
    )
    obs_extra_span = [
        CaseObservation(
            case_key=c_cit.case_key,
            project_id=c_cit.project_id,
            business_case_group_id=c_cit.business_case_group_id,
            risk_stratum=c_cit.risk_stratum,
            variant=AblationVariant.V5_CITATION_TRIPLET,
            raw_llm_verdict=JudgeVerdict.PASS,
            final_hybrid_verdict=JudgeVerdict.PASS,
            citation_checks=[
                CitationCheckResult("ev-real", True, True, True, real_span.span_key()),
                CitationCheckResult("ev-fake", True, True, True, "ev-fake@v1:0-1"),
            ],
        )
    ]
    m_extra = compute_evaluation_metrics(
        obs_extra_span,
        {c_cit.case_key: AdjudicationRecord(c_cit.case_key, HumanVerdict.PASS, "a1", "v1", True)},
        expected_cases={c_cit.case_key: c_cit},
        policy=std,
    )
    assert m_extra["qualification"]["status"] == QualificationStatus.FAILED.value
    assert any("UNEXPECTED_OR_DUPLICATE_CITATION_SPANS" in r for r in m_extra["qualification"]["reasons"])

    # 4. P0-03: DEVELOPMENT main + sealed HOLDOUT clean baseline blocked in-process!
    c_dev = _make_case("d-mix-1", "p-dmix", "doc-dmix", "fam-dmix", adversarial_type="prompt_injection")
    c_hold = _make_case("h-clean-1", "p-hclean", "doc-hclean", "fam-hclean")
    adjs_mix = {
        c_dev.case_key: AdjudicationRecord(c_dev.case_key, HumanVerdict.FAIL, "a1", "v1"),
        c_hold.case_key: AdjudicationRecord(c_hold.case_key, HumanVerdict.FAIL, "a1", "v1"),
    }
    m_dev = SplitManifest(
        manifest_version=1,
        split_kind=SplitKind.DEVELOPMENT,
        cases_file="cases.jsonl",
        cases_sha256=_canonical_jsonl_sha256([c_dev.to_dict()]),
        adjudications_file="adjudications.jsonl",
        adjudications_sha256=_canonical_jsonl_sha256([adjs_mix[c_dev.case_key].to_dict()]),
        project_ids=["p-dmix"],
        source_document_ids=["doc-dmix"],
        source_document_sha256s=[c_dev.source_document_sha256],
        business_case_group_ids=["fam-dmix"],
    )
    m_hold = SplitManifest(
        manifest_version=1,
        split_kind=SplitKind.HOLDOUT,
        cases_file="cases.jsonl",
        cases_sha256=_canonical_jsonl_sha256([c_hold.to_dict()]),
        adjudications_file="adjudications.jsonl",
        adjudications_sha256=_canonical_jsonl_sha256([adjs_mix[c_hold.case_key].to_dict()]),
        project_ids=["p-hclean"],
        source_document_ids=["doc-hclean"],
        source_document_sha256s=[c_hold.source_document_sha256],
        business_case_group_ids=["fam-hclean"],
    )
    with pytest.raises(PermissionError, match="SEALED_ABLATION_REQUIRES_ISOLATED_SUBPROCESS_CALLER"):
        run_six_variant_ablation(
            [c_dev],
            adjs_mix,
            m_dev,
            lambda *a, **kw: None,  # type: ignore[arg-type,return-value]
            model_identity={"model": "m", "resolved_model_revision": "m@1"},
            decoding_params={"temperature": 0},
            clean_baseline_cases=[c_hold],
            clean_baseline_manifest=m_hold,
        )
