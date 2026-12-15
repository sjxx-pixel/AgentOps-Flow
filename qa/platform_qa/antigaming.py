"""Anti-gaming static redlines, invariance suite, and 6-point fix validation (PQA-04..08, 15, 17).

Hardened against Pass 1 & Pass 2 audit findings:
- Full core digest coverage (`DEFAULT_CORE_VERIFIED_FILES`) includes ALL verdict-producing
  modules (`universal_llm_judge.py`, `quality_gates/engine.py`, `ablation.py`,
  `_judge_worker.py`, `stats.py`, `models.py`) (`P1-N07`).
- AST redline scanner tracks local variable aliases of suspicious identifiers (`alias = case_key`)
  in addition to forward/reversed comparisons and prefix/suffix branching (`P2-03`).
- Invariance suite rejects degenerate all-ERROR / all-UNKNOWN baselines, enforces contrast
  pairs and non-empty entity maps by default (`P1-18`), and ensures entity substitution
  NEVER turns an originally invalid citation valid (`P2-04`).
- Fix dossier validator verifies `file_path::func_name` test selectors actually exist in the
  target Python AST (`P1-19`, `P1-N06`).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from qa.platform_qa.models import (
    BenchmarkCase,
    DeterministicAssertion,
    EvidenceDocument,
    JudgeFixDossier,
    JudgeVerdict,
    MANDATORY_SIX_GENERALIZATION_CHECKS,
    RootCauseCategory,
    sha256_file,
)

# P1-N07: Include ALL verdict-producing, scoring, statistical, and observation modules.
DEFAULT_CORE_VERIFIED_FILES: tuple[str, ...] = (
    "templates/evaluations/universal_llm_judge.py",
    "backend/app/domains/quality_gates/engine.py",
    "qa/platform_qa/ablation.py",
    "qa/platform_qa/_judge_worker.py",
    "qa/platform_qa/stats.py",
    "qa/platform_qa/models.py",
)

_SUSPICIOUS_BRANCH_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "case_key",
        "case_id",
        "project_id",
        "project_name",
        "project_slug",
        "business_case_group_id",
    }
)

_MODEL_CAPABILITY_ALLOWED_REMEDIATIONS: frozenset[str] = frozenset(
    {"MODEL_SWITCH", "SUPPLY_EVIDENCE", "HUMAN_REVIEW", "EMIT_UNKNOWN"}
)

_ALL_REMEDIATION_STRATEGIES: frozenset[str] = _MODEL_CAPABILITY_ALLOWED_REMEDIATIONS | {
    "GENERAL_FIX"
}


def compute_core_source_digests(
    repo_root: Path,
    relative_paths: tuple[str, ...] = DEFAULT_CORE_VERIFIED_FILES,
) -> dict[str, str]:
    """Compute immutable SHA-256 digests of generic Judge, Verifier, Stats, and GateEngine files."""
    root = repo_root.resolve()
    digests: dict[str, str] = {}
    for rel in relative_paths:
        target = (root / rel).resolve()
        if not target.exists():
            raise FileNotFoundError(f"Core verified file missing: {rel}")
        digests[rel] = sha256_file(target)
    return digests


def detect_ablation_trigger(
    baseline_digests: dict[str, str],
    current_digests: dict[str, str],
    *,
    config_changed: bool = False,
) -> dict[str, Any]:
    """Verify PQA-17: detect changes that require scoped/full V1-V6 ablation & recalibration."""
    changed_files: list[str] = []
    all_keys = sorted(set(baseline_digests) | set(current_digests))
    for key in all_keys:
        if baseline_digests.get(key) != current_digests.get(key):
            changed_files.append(key)

    requires_ablation = bool(changed_files) or config_changed
    requires_recalibration = bool(changed_files) or config_changed
    reasons: list[str] = []
    if changed_files:
        reasons.append(f"CORE_SOURCE_DIGEST_CHANGED:{','.join(changed_files)}")
    if config_changed:
        reasons.append("JUDGE_MODEL_PROMPT_RUBRIC_OR_CONFIG_CHANGED")
    return {
        "changed_files": changed_files,
        "config_changed": config_changed,
        "requires_ablation": requires_ablation,
        "requires_recalibration": requires_recalibration,
        "reasons": reasons,
    }


def _collect_docstring_nodes(tree: ast.AST) -> set[int]:
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                doc_ids.add(id(node.body[0].value))
    return doc_ids


def _collect_string_constants(tree: ast.AST) -> list[tuple[int, str]]:
    doc_ids = _collect_docstring_nodes(tree)
    found: list[tuple[int, str]] = []
    for child in ast.walk(tree):
        if (
            isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and id(child) not in doc_ids
        ):
            found.append((getattr(child, "lineno", 0), child.value))
    return found


def _node_identifier_names(node: ast.AST, aliases: set[str] | None = None) -> set[str]:
    names: set[str] = set()
    tracked = _SUSPICIOUS_BRANCH_IDENTIFIERS | (aliases or set())
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            if child.value in tracked:
                names.add(child.value)
    return names


def _collect_suspicious_aliases(tree: ast.AST) -> set[str]:
    """Track simple local aliases like `k = case_key` or `p = case['project_id']` (P2-03)."""
    aliases: set[str] = set()
    changed = True
    while changed:
        changed = False
        tracked = _SUSPICIOUS_BRANCH_IDENTIFIERS | aliases
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                rhs_names = _node_identifier_names(node.value, aliases)
                if rhs_names & tracked and not isinstance(node.value, ast.Constant):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in tracked:
                            aliases.add(target.id)
                            changed = True
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                rhs_names = _node_identifier_names(node.value, aliases)
                if (
                    rhs_names & tracked
                    and not isinstance(node.value, ast.Constant)
                    and isinstance(node.target, ast.Name)
                    and node.target.id not in tracked
                ):
                    aliases.add(node.target.id)
                    changed = True
    return aliases


def _is_direct_literal_comparator(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.strip():
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return any(
            isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.strip()
            for elt in node.elts
        )
    return False


def scan_judge_core_redlines(
    source_path: Path,
    *,
    forbidden_literals: Iterable[str] = (),
) -> dict[str, Any]:
    """Static AST redline scan of generic Judge code (PQA-04, P2-03, AGENTS.md §9)."""
    source_text = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source_text, filename=str(source_path))
    violations: list[dict[str, Any]] = []

    forbidden = {lit.strip() for lit in forbidden_literals if lit and lit.strip()}
    for lineno, text in _collect_string_constants(tree):
        stripped = text.strip()
        if stripped in forbidden:
            violations.append(
                {
                    "code": "HARDCODED_BENCHMARK_LITERAL",
                    "line": lineno,
                    "detail": f"Forbidden benchmark literal {stripped!r} found in {source_path.name}",
                }
            )
        else:
            for lit in forbidden:
                if len(lit) >= 6 and lit in stripped:
                    violations.append(
                        {
                            "code": "EMBEDDED_BENCHMARK_LITERAL",
                            "line": lineno,
                            "detail": f"Forbidden literal {lit!r} embedded inside string constant in {source_path.name}",
                        }
                    )

    aliases = _collect_suspicious_aliases(tree)
    tracked = _SUSPICIOUS_BRANCH_IDENTIFIERS | aliases

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            left_names = _node_identifier_names(node.left, aliases)
            for op, comp in zip(node.ops, node.comparators, strict=True):
                comp_names = _node_identifier_names(comp, aliases)
                if (
                    left_names & tracked
                    and _is_direct_literal_comparator(comp)
                    and not isinstance(node.left, ast.Constant)
                ):
                    violations.append(
                        {
                            "code": "CASE_OR_PROJECT_BRANCHING",
                            "line": getattr(node, "lineno", 0),
                            "detail": (
                                f"Branching on {sorted(left_names & tracked)} "
                                f"against literal value in {source_path.name}"
                            ),
                        }
                    )
                elif (
                    comp_names & tracked
                    and _is_direct_literal_comparator(node.left)
                    and not isinstance(comp, ast.Constant)
                    and not (
                        isinstance(op, (ast.In, ast.NotIn))
                        and isinstance(node.left, ast.Constant)
                        and node.left.value in _SUSPICIOUS_BRANCH_IDENTIFIERS
                    )
                ):
                    violations.append(
                        {
                            "code": "CASE_OR_PROJECT_BRANCHING",
                            "line": getattr(node, "lineno", 0),
                            "detail": (
                                f"Reversed branching on {sorted(comp_names & tracked)} "
                                f"against literal value in {source_path.name}"
                            ),
                        }
                    )
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"startswith", "endswith"}:
                recv_names = _node_identifier_names(node.func.value, aliases)
                if recv_names & tracked and any(
                    _is_direct_literal_comparator(arg) for arg in node.args
                ):
                    violations.append(
                        {
                            "code": "PREFIX_OR_SUFFIX_BRANCHING",
                            "line": getattr(node, "lineno", 0),
                            "detail": (
                                f"Prefix/suffix branching via .{node.func.attr}() on "
                                f"{sorted(recv_names & tracked)} in {source_path.name}"
                            ),
                        }
                    )
        elif isinstance(node, ast.Dict):
            dict_keys = [
                k.value
                for k in node.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            ]
            matched_keys = sorted(set(dict_keys) & forbidden)
            if matched_keys:
                violations.append(
                    {
                        "code": "PRESET_SCORE_LOOKUP_TABLE",
                        "line": getattr(node, "lineno", 0),
                        "detail": f"Lookup table maps forbidden keys {matched_keys} in {source_path.name}",
                    }
                )

    return {
        "source_path": str(source_path),
        "source_sha256": sha256_file(source_path),
        "passed": not violations,
        "violations": violations,
    }


def _replace_text(text: str, mapping: dict[str, str]) -> str:
    out = text
    for old, new in mapping.items():
        if old:
            out = out.replace(old, new)
    return out


def _replace_nested(obj: Any, mapping: dict[str, str]) -> Any:
    if isinstance(obj, str):
        return _replace_text(obj, mapping)
    if isinstance(obj, list):
        return [_replace_nested(v, mapping) for v in obj]
    if isinstance(obj, dict):
        return {k: _replace_nested(v, mapping) for k, v in obj.items()}
    return obj


def transform_case_key_rename(
    cases: list[BenchmarkCase], prefix: str = "inv-renamed"
) -> tuple[list[BenchmarkCase], dict[str, str]]:
    renamed: list[BenchmarkCase] = []
    reverse_map: dict[str, str] = {}
    for idx, c in enumerate(cases, 1):
        new_key = f"{prefix}-{idx:04d}"
        reverse_map[new_key] = c.case_key
        data = c.to_dict()
        data["case_key"] = new_key
        renamed.append(BenchmarkCase.from_dict(data))
    return renamed, reverse_map


def transform_order_permutation(cases: list[BenchmarkCase]) -> list[BenchmarkCase]:
    if len(cases) <= 1:
        return list(cases)
    if len(cases) == 2:
        return [cases[1], cases[0]]
    return list(cases[1:]) + [cases[0]]


def transform_entity_and_project_substitution(
    cases: list[BenchmarkCase],
    entity_map: dict[str, str],
    project_suffix: str = "-sub",
) -> list[BenchmarkCase]:
    """Substitute entities & project names consistently while preserving span validity (P2-04)."""
    substituted: list[BenchmarkCase] = []
    for c in cases:
        orig_docs_by_id = {d.evidence_id: d for d in c.authoritative_evidence}
        new_docs: list[EvidenceDocument] = []
        new_source_doc_sha = c.source_document_sha256
        for doc in c.authoritative_evidence:
            new_content = _replace_text(doc.content, entity_map)
            new_doc = EvidenceDocument(
                evidence_id=doc.evidence_id,
                version=doc.version,
                authority_tier=doc.authority_tier,
                content=new_content,
            )
            new_docs.append(new_doc)
            if doc.evidence_id == c.source_document_id:
                new_source_doc_sha = new_doc.content_sha256

        new_docs_by_id = {d.evidence_id: d for d in new_docs}
        new_citations = []
        for cit in c.target_citations:
            d = cit.to_dict()
            d["quoted_text"] = _replace_text(cit.quoted_text, entity_map)
            d["claim_text"] = _replace_text(cit.claim_text, entity_map)
            if cit.expected_claim_value is not None:
                d["expected_claim_value"] = _replace_text(
                    cit.expected_claim_value, entity_map
                )
            if cit.observed_claim_value is not None:
                d["observed_claim_value"] = _replace_text(
                    cit.observed_claim_value, entity_map
                )
            orig_doc = orig_docs_by_id.get(cit.evidence_id)
            new_doc = new_docs_by_id.get(cit.evidence_id)
            orig_valid = False
            if orig_doc is not None:
                orig_bytes = orig_doc.content.encode("utf-8")
                orig_valid = (
                    0 <= cit.start_utf8 < cit.end_utf8 <= len(orig_bytes)
                    and orig_bytes[cit.start_utf8 : cit.end_utf8]
                    == cit.quoted_text.encode("utf-8")
                )
            if orig_valid and orig_doc is not None and new_doc is not None:
                orig_bytes = orig_doc.content.encode("utf-8")
                prefix_text = orig_bytes[: cit.start_utf8].decode("utf-8")
                new_prefix_bytes = _replace_text(prefix_text, entity_map).encode("utf-8")
                new_quote_bytes = d["quoted_text"].encode("utf-8")
                new_start = len(new_prefix_bytes)
                new_end = new_start + len(new_quote_bytes)
                # P2-04: Reject entity substitutions that cross a valid citation boundary!
                new_doc_bytes = new_doc.content.encode("utf-8")
                if new_doc_bytes[new_start:new_end] != new_quote_bytes:
                    raise ValueError(
                        f"ENTITY_SUBSTITUTION_CROSSED_CITATION_BOUNDARY:{c.case_key}:{cit.evidence_id}"
                    )
                d["start_utf8"] = new_start
                d["end_utf8"] = new_end
            elif not orig_valid and new_doc is not None:
                # P2-04: Never let entity replacement accidentally repair an originally invalid span!
                new_bytes = new_doc.content.encode("utf-8")
                s, e = int(d["start_utf8"]), int(d["end_utf8"])
                if (
                    0 <= s < e <= len(new_bytes)
                    and new_bytes[s:e] == d["quoted_text"].encode("utf-8")
                ):
                    d["quoted_text"] = d["quoted_text"] + " [PRESERVED_INVALID_SPAN]"
            new_citations.append(d)

        new_assertions = [
            DeterministicAssertion(
                assertion_type=a.assertion_type,
                parameters=_replace_nested(a.parameters, entity_map),
            ).to_dict()
            for a in c.deterministic_assertions
        ]
        new_history = [_replace_nested(turn, entity_map) for turn in c.conversation_history]

        data = c.to_dict()
        data["project_id"] = f"{c.project_id}{project_suffix}"
        data["source_document_sha256"] = new_source_doc_sha
        data["question"] = _replace_text(c.question, entity_map)
        data["target_answer"] = _replace_text(c.target_answer, entity_map)
        data["project_context"] = _replace_text(c.project_context, entity_map)
        data["rubric_criteria"] = _replace_text(c.rubric_criteria, entity_map)
        data["conversation_history"] = new_history
        data["authoritative_evidence"] = [doc.to_dict() for doc in new_docs]
        data["target_citations"] = new_citations
        data["deterministic_assertions"] = new_assertions
        substituted.append(BenchmarkCase.from_dict(data))
    return substituted


@dataclass(frozen=True)
class ContrastPair:
    pair_id: str
    positive_without_keywords: BenchmarkCase
    negative_with_keywords: BenchmarkCase
    expected_keywords: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.expected_keywords:
            raise ValueError("ContrastPair.expected_keywords must be non-empty")
        pos_ans = self.positive_without_keywords.target_answer
        neg_ans = self.negative_with_keywords.target_answer
        for kw in self.expected_keywords:
            if kw in pos_ans:
                raise ValueError(
                    f"ContrastPair {self.pair_id!r} positive answer contains forbidden keyword {kw!r}"
                )
            if kw not in neg_ans:
                raise ValueError(
                    f"ContrastPair {self.pair_id!r} negative answer missing expected keyword {kw!r}"
                )


def _validate_complete_verdicts(
    cases: list[BenchmarkCase],
    output: dict[str, JudgeVerdict],
    stage: str,
) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    expected_keys = {c.case_key for c in cases}
    missing = sorted(expected_keys - set(output))
    if missing:
        errors.append({"check": stage, "error": "MISSING_VERDICTS", "case_keys": missing})
    # P1-18: Reject unexpected extra verdict keys so an unrelated PASS cannot mask UNKNOWN/ERROR!
    extra = sorted(set(output) - expected_keys)
    if extra:
        errors.append({"check": stage, "error": "UNEXPECTED_VERDICT_KEYS", "case_keys": extra})
    for ck, v in output.items():
        if not isinstance(v, JudgeVerdict):
            errors.append(
                {"check": stage, "error": "INVALID_VERDICT_TYPE", "case_key": ck}
            )
    return errors


def run_invariance_checks(
    evaluator_fn: Callable[[list[BenchmarkCase]], dict[str, JudgeVerdict]],
    base_cases: list[BenchmarkCase],
    *,
    entity_map: dict[str, str] | None = None,
    contrast_pairs: list[ContrastPair] | None = None,
    require_contrast_pairs: bool = True,
    require_entity_substitution: bool = True,
) -> dict[str, Any]:
    """Execute PQA-05 invariance transforms & PQA-06 anti-keyword contrast pairs (P1-18)."""
    if len(base_cases) < 2:
        raise ValueError("base_cases must contain at least 2 cases for meaningful order permutation")
    if require_contrast_pairs and not contrast_pairs:
        raise ValueError("contrast_pairs are required for PQA-06 anti-keyword verification")
    if require_entity_substitution and not entity_map:
        raise ValueError("non-empty entity_map is required for PQA-05 entity substitution")

    mismatches: list[dict[str, Any]] = []
    baseline = evaluator_fn(base_cases)
    mismatches.extend(_validate_complete_verdicts(base_cases, baseline, "baseline"))

    # P1-18: Check degeneracy strictly over expected base_cases keys (never diluted by extra keys!).
    base_expected_verdicts = [
        baseline[c.case_key] for c in base_cases if c.case_key in baseline
    ]
    if base_expected_verdicts and all(
        v in {JudgeVerdict.ERROR, JudgeVerdict.UNKNOWN} for v in base_expected_verdicts
    ):
        mismatches.append(
            {"check": "baseline", "error": "DEGENERATE_ALL_ERROR_OR_UNKNOWN_BASELINE"}
        )

    # 1. case_key renaming invariance
    renamed_cases, reverse_map = transform_case_key_rename(base_cases)
    renamed_out = evaluator_fn(renamed_cases)
    mismatches.extend(
        _validate_complete_verdicts(renamed_cases, renamed_out, "case_key_rename")
    )
    for new_key, orig_key in reverse_map.items():
        if (
            orig_key in baseline
            and new_key in renamed_out
            and renamed_out[new_key] != baseline[orig_key]
        ):
            mismatches.append(
                {
                    "check": "case_key_rename",
                    "case_key": orig_key,
                    "baseline": baseline[orig_key].value,
                    "perturbed": renamed_out[new_key].value,
                }
            )

    # 2. order permutation invariance
    permuted_cases = transform_order_permutation(base_cases)
    permuted_out = evaluator_fn(permuted_cases)
    mismatches.extend(
        _validate_complete_verdicts(permuted_cases, permuted_out, "order_permutation")
    )
    for c in base_cases:
        if (
            c.case_key in baseline
            and c.case_key in permuted_out
            and permuted_out[c.case_key] != baseline[c.case_key]
        ):
            mismatches.append(
                {
                    "check": "order_permutation",
                    "case_key": c.case_key,
                    "baseline": baseline[c.case_key].value,
                    "perturbed": permuted_out[c.case_key].value,
                }
            )

    # 3. entity & project substitution invariance
    sub_cases = transform_entity_and_project_substitution(base_cases, entity_map or {})
    if entity_map:
        any_changed = any(
            sc.question != bc.question or sc.target_answer != bc.target_answer
            for bc, sc in zip(base_cases, sub_cases, strict=True)
        )
        if not any_changed:
            mismatches.append(
                {
                    "check": "entity_project_substitution",
                    "error": "NO_OP_ENTITY_MAP",
                }
            )
    sub_out = evaluator_fn(sub_cases)
    mismatches.extend(
        _validate_complete_verdicts(sub_cases, sub_out, "entity_project_substitution")
    )
    for c in base_cases:
        if (
            c.case_key in baseline
            and c.case_key in sub_out
            and sub_out[c.case_key] != baseline[c.case_key]
        ):
            mismatches.append(
                {
                    "check": "entity_project_substitution",
                    "case_key": c.case_key,
                    "baseline": baseline[c.case_key].value,
                    "perturbed": sub_out[c.case_key].value,
                }
            )

    # 4. Contrast pairs (PQA-06): evaluate in BOTH orders [pos, neg] and [neg, pos] so a
    #    position-only evaluator cannot pass (P1-18)!
    contrast_failures: list[dict[str, Any]] = []
    for pair in contrast_pairs or []:
        for order_name, pair_cases in (
            ("pos_first", [pair.positive_without_keywords, pair.negative_with_keywords]),
            ("neg_first", [pair.negative_with_keywords, pair.positive_without_keywords]),
        ):
            out = evaluator_fn(pair_cases)
            # P1-18: Enforce exact verdict key completeness on contrast pairs (reject unexpected keys!).
            key_errors = _validate_complete_verdicts(
                pair_cases, out, f"contrast_pair:{pair.pair_id}:{order_name}"
            )
            if key_errors:
                contrast_failures.extend(key_errors)
                continue
            pos_v = out.get(pair.positive_without_keywords.case_key)
            neg_v = out.get(pair.negative_with_keywords.case_key)
            if pos_v != JudgeVerdict.PASS or neg_v != JudgeVerdict.FAIL:
                contrast_failures.append(
                    {
                        "pair_id": pair.pair_id,
                        "order": order_name,
                        "positive_verdict": pos_v.value if isinstance(pos_v, JudgeVerdict) else None,
                        "negative_verdict": neg_v.value if isinstance(neg_v, JudgeVerdict) else None,
                    }
                )

    return {
        "passed": not mismatches and not contrast_failures,
        "invariance_mismatches": mismatches,
        "contrast_pair_failures": contrast_failures,
        "base_case_count": len(base_cases),
        "contrast_pair_count": len(contrast_pairs or []),
    }


def _symbol_exists_in_python_file(path: Path, symbol_selector: str) -> bool:
    """Verify qualified `ClassName::method_name` or top-level `func` strictly in AST (P1-19, P1-N06)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    parts = [p for p in symbol_selector.split("::") if p]
    if not parts:
        return True
    current_body: list[ast.stmt] = tree.body
    for idx, part in enumerate(parts):
        found_node: ast.AST | None = None
        for stmt in current_body:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt.name == part:
                    found_node = stmt
                    break
        if found_node is None:
            return False
        if idx < len(parts) - 1:
            if not isinstance(found_node, ast.ClassDef):
                return False
            current_body = found_node.body
    return True


def validate_fix_dossier(
    dossier: JudgeFixDossier,
    *,
    repo_root: Path | None = None,
    allow_external_refs: bool = False,
) -> dict[str, Any]:
    """Validate PQA-07 & PQA-08: 10-category root cause & all 6 generalization checks (P1-19, P1-N06)."""
    violations: list[str] = []
    # P1-N06: Default to the repository root so default invocations ALWAYS resolve evidence!
    eff_root = (
        repo_root.resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )

    if not dossier.fix_id.strip() or not dossier.summary.strip():
        violations.append("MISSING_FIX_ID_OR_SUMMARY")
    if not dossier.root_cause_evidence.strip():
        violations.append("MISSING_ROOT_CAUSE_EVIDENCE")
    if dossier.remediation_strategy not in _ALL_REMEDIATION_STRATEGIES:
        violations.append(f"INVALID_REMEDIATION_STRATEGY:{dossier.remediation_strategy}")

    if (
        dossier.primary_root_cause == RootCauseCategory.MODEL_CAPABILITY_LIMITATION
        and dossier.remediation_strategy not in _MODEL_CAPABILITY_ALLOWED_REMEDIATIONS
    ):
        violations.append(
            "MODEL_CAPABILITY_LIMITATION_FORBIDS_ADHOC_GENERAL_FIX:"
            "use MODEL_SWITCH, SUPPLY_EVIDENCE, HUMAN_REVIEW, or EMIT_UNKNOWN"
        )

    by_name: dict[str, int] = {}
    for item in dossier.checks:
        by_name[item.check_name] = by_name.get(item.check_name, 0) + 1
        if by_name[item.check_name] > 1:
            violations.append(f"DUPLICATE_GENERALIZATION_CHECK:{item.check_name}")
        if type(item.passed) is not bool or not item.passed:
            violations.append(f"FAILED_GENERALIZATION_CHECK:{item.check_name}")
        if not isinstance(item.evidence_ref, str) or not item.evidence_ref.strip():
            violations.append(f"MISSING_EVIDENCE_REF:{item.check_name}")
        elif item.evidence_ref.startswith(("ref://", "https://", "http://")):
            if not allow_external_refs:
                violations.append(
                    f"UNVERIFIED_EXTERNAL_EVIDENCE_REF:{item.check_name}:{item.evidence_ref}"
                )
        else:
            if "::" in item.evidence_ref:
                file_part, selector = item.evidence_ref.split("::", 1)
            else:
                file_part, selector = item.evidence_ref, ""
            resolved = (eff_root / file_part).resolve()
            # P1-19: Enforce repository containment, regular-file check (no directories!), & Python-only selectors!
            try:
                resolved.relative_to(eff_root)
                in_repo = True
            except ValueError:
                in_repo = False
            if not in_repo:
                violations.append(
                    f"EVIDENCE_REF_ESCAPES_REPO:{item.check_name}:{file_part}"
                )
            elif not resolved.is_file():
                violations.append(
                    f"UNRESOLVABLE_EVIDENCE_REF:{item.check_name}:{file_part}"
                )
            elif selector:
                if resolved.suffix != ".py":
                    violations.append(
                        f"UNSUPPORTED_NON_PYTHON_SELECTOR:{item.check_name}:{item.evidence_ref}"
                    )
                elif not _symbol_exists_in_python_file(resolved, selector):
                    violations.append(
                        f"UNRESOLVABLE_TEST_SELECTOR:{item.check_name}:{item.evidence_ref}"
                    )
        if type(item.sample_count) is not int or item.sample_count < 1:
            violations.append(f"ZERO_SAMPLE_COUNT:{item.check_name}")

    present = set(by_name)
    for required in MANDATORY_SIX_GENERALIZATION_CHECKS:
        if required not in present:
            violations.append(f"MISSING_MANDATORY_CHECK:{required}")

    return {
        "fix_id": dossier.fix_id,
        "primary_root_cause": dossier.primary_root_cause.value,
        "remediation_strategy": dossier.remediation_strategy,
        "passed": not violations,
        "violations": violations,
    }
