"""Minimal AST-based domain boundary, cycle, private-import, and write-ownership checks (Stage 3).

Uses Python stdlib `ast` only (zero extra dependencies) and tracks historical Stage-4/legacy
exceptions explicitly so new violations fail immediately without over-claiming runtime proofs.
"""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.domains.evaluations.citations import citation_report_outcome
from app.domains.projects import Projects
from app.domains.quality_gates import reviews as gate_reviews, service as gate_service
from app.domains.quality_gates.policy import compile_gate_policy
from app.schemas.projects import ProjectCreate

DOMAINS_ROOT = Path(__file__).resolve().parents[1] / "app" / "domains"
CORE_ROOT = Path(__file__).resolve().parents[1] / "app" / "core"

# Strict acyclic allowlist per AGENTS.md §3 and docs/architecture/system-design.md.
ALLOWED_DOMAIN_DEPS: dict[str, frozenset[str]] = {
    "audit": frozenset(),
    "workspaces": frozenset({"audit"}),
    "projects": frozenset({"audit", "workspaces"}),
    "local_workspace": frozenset({"audit", "workspaces", "projects"}),
    "knowledge": frozenset({"audit", "workspaces", "projects"}),
    "evaluations": frozenset({"audit", "projects", "workspaces", "knowledge"}),
    "quality_gates": frozenset({"audit", "projects", "evaluations"}),
    "deployments": frozenset({"audit", "workspaces", "projects", "evaluations", "quality_gates"}),
    "pipelines": frozenset(
        {"audit", "workspaces", "projects", "evaluations", "quality_gates", "deployments"}
    ),
    "diagnostics": frozenset({"audit", "projects", "evaluations", "pipelines"}),
    "remediations": frozenset(
        {"audit", "projects", "evaluations", "quality_gates", "pipelines", "diagnostics"}
    ),
}

# Historical disallowed domain imports (all Stage 4 reconciler cycles eliminated).
LEGACY_DISALLOWED_IMPORTS: frozenset[tuple[str, str, str]] = frozenset()

# Historical cross-domain reconciler coupling (eliminated in Stage 4 via app/reconciliation.py).
LEGACY_RECONCILER_COUPLING: frozenset[tuple[str, str]] = frozenset()

# Explicit historical baseline for cross-domain private symbol imports (zero legacy debt in v1.7 P12-A).
LEGACY_PRIVATE_IMPORTS: frozenset[tuple[str, str, str]] = frozenset()

# Single write-ownership table for core ORM aggregates.
AGGREGATE_OWNERS: dict[str, str] = {
    "AuditEntry": "audit",
    "AgentApiToken": "workspaces",
    "DevelopmentHost": "local_workspace",
    "AuthorizedRoot": "local_workspace",
    "LocalProjectBinding": "local_workspace",
    "DevelopmentService": "local_workspace",
    "DevelopmentRuntime": "local_workspace",
    "PortLease": "local_workspace",
    "DevelopmentHostCommand": "local_workspace",
    "KnowledgeSource": "knowledge",
    "KnowledgeSnapshot": "knowledge",
    "KnowledgeSnapshotItem": "knowledge",
    "ProjectContextNote": "projects",
    "SourceSnapshot": "projects",
    "SourceSnapshotGrant": "projects",
    "EvalDataset": "evaluations",
    "EvalDatasetVersion": "evaluations",
    "EvalCase": "evaluations",
    "EvalExecution": "evaluations",
    "EvalRun": "evaluations",
    "EvalCaseResult": "evaluations",
    "EvalCallRecord": "evaluations",
    "TestGenerationRun": "evaluations",
    "EvaluationCandidate": "evaluations",
    "QualityGatePolicy": "quality_gates",
    "QualityGateDecision": "quality_gates",
    "GateWaiver": "quality_gates",
    "GateHumanReview": "quality_gates",
    "PipelineBlueprint": "pipelines",
    "PipelineRun": "pipelines",
    "StageExecution": "pipelines",
    "DeploymentEnvironment": "deployments",
    "Release": "deployments",
    "RemediationProposal": "remediations",
    "RemediationAttempt": "remediations",
}


def _iter_domain_files():
    for path in sorted(DOMAINS_ROOT.rglob("*.py")):
        rel = path.relative_to(DOMAINS_ROOT)
        if len(rel.parts) < 2:
            continue
        yield rel.parts[0], rel.as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _package_parts(rel_posix: str) -> list[str]:
    parts = rel_posix[:-3].split("/") if rel_posix.endswith(".py") else rel_posix.split("/")
    if parts[-1] == "__init__":
        return ["app", "domains", *parts[:-1]]
    return ["app", "domains", *parts[:-1]]


def _resolve_import_from(rel_posix: str, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    pkg = _package_parts(rel_posix)
    up = node.level - 1
    if up > len(pkg):
        return None
    base = pkg[: len(pkg) - up] if up > 0 else pkg
    return ".".join([*base, *(node.module.split(".") if node.module else [])])


def _record_import_from(
    src: str,
    rel_posix: str,
    node: ast.ImportFrom,
    edges: list[tuple[str, str, str, str, tuple[str, ...]]],
    private_hits: set[tuple[str, str, str]],
    pipeline_transitions: list[str],
    domain_aliases: dict[str, tuple[str, str]],
    model_classes: dict[str, str],
) -> None:
    resolved = _resolve_import_from(rel_posix, node)
    if not resolved:
        return
    if resolved == "app.domains":
        for alias in node.names:
            if alias.name != src:
                mod = f"app.domains.{alias.name}"
                edges.append((src, rel_posix, alias.name, mod, ()))
                domain_aliases[alias.asname or alias.name] = (alias.name, mod)
    elif resolved.startswith("app.domains."):
        dst = resolved.split(".")[2]
        if dst == src:
            return
        edges.append((src, rel_posix, dst, resolved, tuple(a.name for a in node.names)))
        for alias in node.names:
            if alias.name.startswith("_"):
                private_hits.add((rel_posix, resolved, alias.name))
            if resolved == "app.domains.pipelines.state_machine" and alias.name == "transition":
                pipeline_transitions.append(rel_posix)
            domain_aliases[alias.asname or alias.name] = (dst, f"{resolved}.{alias.name}")
    elif resolved == "app.models" or resolved.startswith("app.models."):
        for alias in node.names:
            if alias.name in AGGREGATE_OWNERS:
                model_classes[alias.asname or alias.name] = alias.name


def _collect_import_facts(src: str, rel_posix: str, tree: ast.AST):
    edges: list[tuple[str, str, str, str, tuple[str, ...]]] = []
    private_hits: set[tuple[str, str, str]] = set()
    pipeline_transitions: list[str] = []
    domain_aliases: dict[str, tuple[str, str]] = {}
    model_classes: dict[str, str] = {}
    model_modules: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            _record_import_from(
                src,
                rel_posix,
                node,
                edges,
                private_hits,
                pipeline_transitions,
                domain_aliases,
                model_classes,
            )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                if alias.name.startswith("app.domains."):
                    dst = alias.name.split(".")[2]
                    if dst != src:
                        edges.append((src, rel_posix, dst, alias.name, ()))
                        domain_aliases[local] = (dst, alias.name)
                elif alias.name == "app.models" or alias.name.startswith("app.models."):
                    model_modules.add(local)
    return edges, private_hits, pipeline_transitions, domain_aliases, model_classes, model_modules


def _extract_file_cross_domain_facts(src: str, rel_posix: str, tree: ast.AST):
    """Extract cross-domain import edges, private accesses, and aggregate writes from one AST."""
    edges, private_hits, pipeline_transitions, domain_aliases, model_classes, model_modules = (
        _collect_import_facts(src, rel_posix, tree)
    )
    constructions: list[tuple[str, str, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in domain_aliases and node.attr.startswith("_"):
                _, mod = domain_aliases[node.value.id]
                private_hits.add((rel_posix, mod, node.attr))
        elif isinstance(node, ast.Call):
            cls_name = _called_aggregate_class(node.func, model_classes, model_modules)
            if cls_name and AGGREGATE_OWNERS[cls_name] != src:
                constructions.append((rel_posix, cls_name, AGGREGATE_OWNERS[cls_name]))

    return edges, private_hits, constructions, pipeline_transitions


def _called_aggregate_class(
    func: ast.expr, model_classes: dict[str, str], model_modules: set[str]
) -> str | None:
    if isinstance(func, ast.Name):
        return model_classes.get(func.id) or (func.id if func.id in AGGREGATE_OWNERS else None)
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in model_modules
        and func.attr in AGGREGATE_OWNERS
    ):
        return func.attr
    return None


def test_domain_dependency_allowlist_and_no_new_cycles():
    disallowed: set[tuple[str, str, str]] = set()
    reconciler_imports: set[tuple[str, str]] = set()
    graph: dict[str, set[str]] = {d: set() for d in ALLOWED_DOMAIN_DEPS}

    for src, rel_posix, tree in _iter_domain_files():
        edges, _, _, _ = _extract_file_cross_domain_facts(src, rel_posix, tree)
        for _src, path, dst, module_name, _ in edges:
            assert src in ALLOWED_DOMAIN_DEPS, f"Unregistered domain '{src}' in {path}"
            if module_name.endswith(".reconciler"):
                reconciler_imports.add((path, module_name))
            if dst not in ALLOWED_DOMAIN_DEPS[src]:
                disallowed.add((path, dst, module_name))
            elif (path, dst, module_name) not in LEGACY_DISALLOWED_IMPORTS:
                graph[src].add(dst)

    new_violations = disallowed - LEGACY_DISALLOWED_IMPORTS
    assert not new_violations, f"Disallowed cross-domain imports: {sorted(new_violations)}"
    new_reconciler = reconciler_imports - LEGACY_RECONCILER_COUPLING
    assert not new_reconciler, f"New cross-domain reconciler imports: {sorted(new_reconciler)}"

    state: dict[str, int] = {}
    cycles: list[list[str]] = []

    def dfs(node: str, trail: list[str]) -> None:
        state[node] = 1
        for nxt in sorted(graph.get(node, ())):
            if state.get(nxt, 0) == 1:
                cycles.append([*trail[trail.index(nxt) :], nxt])
            elif state.get(nxt, 0) == 0:
                dfs(nxt, [*trail, nxt])
        state[node] = 2

    for dom in sorted(graph):
        if state.get(dom, 0) == 0:
            dfs(dom, [dom])
    assert not cycles, f"Domain dependency cycles detected: {cycles}"


def test_no_new_private_cross_domain_imports():
    private_imports: set[tuple[str, str, str]] = set()
    for src, rel_posix, tree in _iter_domain_files():
        _, hits, _, _ = _extract_file_cross_domain_facts(src, rel_posix, tree)
        private_imports.update(hits)
    new_private = private_imports - LEGACY_PRIVATE_IMPORTS
    assert not new_private, f"New private cross-domain imports: {sorted(new_private)}"


def test_core_aggregate_write_ownership_guards():
    cross_constructions: list[tuple[str, str, str]] = []
    cross_pipeline_transitions: list[str] = []

    for src, rel_posix, tree in _iter_domain_files():
        _, _, constructions, transitions = _extract_file_cross_domain_facts(
            src, rel_posix, tree
        )
        cross_constructions.extend(constructions)
        cross_pipeline_transitions.extend(transitions)

    assert not cross_constructions, f"Cross-domain aggregate constructions: {cross_constructions}"
    assert not cross_pipeline_transitions, (
        f"Non-pipelines domain importing PipelineRun transition: {cross_pipeline_transitions}"
    )


def test_ast_boundary_scanner_catches_relative_package_and_aliased_evasions():
    sample = "\n".join(
        [
            "from ..pipelines.runs import advance",
            "from app.domains import pipelines",
            "import app.domains.projects as proj",
            "proj._secret()",
            "from app.models import QualityGatePolicy as Policy",
            "Policy()",
            "import app.models as models",
            "models.AuditEntry()",
        ]
    )
    edges, privs, constructions, _ = _extract_file_cross_domain_facts(
        "evaluations", "evaluations/sample.py", ast.parse(sample)
    )
    dst_modules = {(dst, mod) for _, _, dst, mod, _ in edges}
    assert ("pipelines", "app.domains.pipelines.runs") in dst_modules
    assert ("pipelines", "app.domains.pipelines") in dst_modules
    assert ("evaluations/sample.py", "app.domains.projects", "_secret") in privs
    constructed = {(cls, owner) for _, cls, owner in constructions}
    assert ("QualityGatePolicy", "quality_gates") in constructed
    assert ("AuditEntry", "audit") in constructed


def test_app_core_does_not_import_domains():
    violations: list[tuple[str, str]] = []
    for path in sorted(CORE_ROOT.rglob("*.py")):
        rel_posix = path.relative_to(CORE_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app.domains"):
                violations.append((rel_posix, node.module))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("app.domains"):
                        violations.append((rel_posix, alias.name))
    assert not violations, f"app/core must never import app/domains: {violations}"


def test_missing_cross_domain_hooks_fail_closed():
    ctx = AccessContext(Principal("actor-1", "ws-1"), "ws-1", "admin", "corr-1")
    projects = Projects(Mock(), Mock(), Mock())
    with pytest.raises(ServiceError) as proj_exc:
        projects.create(
            ctx,
            ProjectCreate(
                slug="demo",
                name="Demo",
                provider="local",
                repository_url="/tmp/demo",
                default_branch="main",
            ),
        )
    assert proj_exc.value.code == "MISCONFIGURED"

    with pytest.raises(ServiceError) as waive_exc:
        gate_service.waive(Mock(), ctx, "run-1", Mock(), "k1", on_run_waived=None)  # type: ignore[arg-type]
    assert waive_exc.value.code == "MISCONFIGURED"

    with pytest.raises(ServiceError) as settle_exc:
        gate_reviews.settle_timed_out_review(
            Mock(), ctx, Mock(), Mock(), on_run_transition=None  # type: ignore[arg-type]
        )
    assert settle_exc.value.code == "MISCONFIGURED"

    with pytest.raises(ServiceError) as adj_exc:
        gate_reviews.adjudicate_gate_review(
            Mock(),
            ctx,
            "run-1",
            decision_action="APPROVE",
            note="ok",
            expected_version=1,
            idempotency_key="k2",
            view_fn=lambda r, d, s: {},
            on_run_transition=None,  # type: ignore[arg-type]
        )
    assert adj_exc.value.code == "MISCONFIGURED"


def test_compiled_gate_policy_single_authoritative_rules():
    det_policy = SimpleNamespace(
        id="p-det",
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        risk_tier="HIGH_RISK_PRODUCTION",
        calibration_preset_json=None,
        human_review_timeout_minutes=720,
        rules_json=[
            {"id": "r1", "source": "TEST", "metric": "pass_rate", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
            {"id": "r2", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "0.9", "severity": "BLOCK"},
        ],
    )
    compiled_det = compile_gate_policy(det_policy)
    assert compiled_det.uses_llm_metrics is False
    assert compiled_det.requires_mandatory_human_review is False
    assert compiled_det.requires_deterministic_hard_gate is False
    assert compiled_det.has_deterministic_hard_gate is True
    assert compiled_det.max_trial_stddev is None
    assert compiled_det.test_rule_ids == frozenset({"r1"})
    assert compiled_det.human_review_timeout_minutes == 720

    hr_llm = SimpleNamespace(
        id="p-hr",
        enabled=True,
        block_warning=True,
        allow_skipped_eval=False,
        risk_tier="HIGH_RISK_PRODUCTION",
        human_review_timeout_minutes=None,
        rules_json=[
            {"id": "j1", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.9", "severity": "BLOCK"},
            {"id": "c1", "source": "EVAL", "metric": "CitationSupportRate", "comparison": "GE", "threshold": "1.0", "severity": "BLOCK"},
            {"id": "d1", "source": "BASELINE_DELTA", "metric": "ExactMatch", "comparison": "GE", "threshold": "-0.02", "severity": "BLOCK"},
        ],
    )
    compiled_hr = compile_gate_policy(hr_llm)
    assert compiled_hr.uses_llm_metrics is True
    assert compiled_hr.uses_citations is True
    assert compiled_hr.requires_deterministic_hard_gate is True
    assert compiled_hr.requires_mandatory_human_review is True
    assert compiled_hr.allows_protected_release is True
    assert compiled_hr.max_trial_stddev == Decimal("0.100000")
    assert compiled_hr.human_review_timeout_minutes == 1440
    assert compiled_hr.baseline_delta_rule_ids == frozenset({"d1"})

    std_llm = SimpleNamespace(
        id="p-std",
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        risk_tier="STANDARD_PRODUCTION",
        human_review_timeout_minutes=1440,
        rules_json=[
            {"id": "j1", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.85", "severity": "BLOCK"},
        ],
    )
    compiled_std = compile_gate_policy(std_llm)
    assert compiled_std.uses_llm_metrics is True
    assert compiled_std.requires_deterministic_hard_gate is False
    assert compiled_std.requires_mandatory_human_review is False
    assert compiled_std.allows_protected_release is True
    assert compiled_std.max_trial_stddev == Decimal("0.150000")

    dev_llm = SimpleNamespace(
        id="p-dev",
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        risk_tier="DEV_EXPLORATORY",
        human_review_timeout_minutes=60,
        rules_json=[
            {"id": "j1", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.8", "severity": "BLOCK"},
        ],
    )
    compiled_dev = compile_gate_policy(dev_llm)
    assert compiled_dev.uses_llm_metrics is True
    assert compiled_dev.allows_protected_release is False
    assert compiled_dev.requires_mandatory_human_review is False
    assert compiled_dev.max_trial_stddev is None


def test_citation_report_outcome_authoritative_three_state():
    assert citation_report_outcome(None) == "NONE"
    assert citation_report_outcome({"existence_passed": True, "integrity_passed": True, "support_passed": True, "total_citations": 1, "all_passed": True}) == "PASSED"
    assert citation_report_outcome({"existence_passed": True, "integrity_passed": True, "support_passed": None, "total_citations": 2, "all_passed": False}) == "UNVERIFIED"
    assert citation_report_outcome({"existence_passed": False, "integrity_passed": True, "support_passed": None, "total_citations": 1, "all_passed": False}) == "FAILED"
    assert citation_report_outcome({"existence_passed": True, "integrity_passed": True, "support_passed": False, "total_citations": 1, "all_passed": False}) == "FAILED"
    assert citation_report_outcome({"existence_passed": True, "integrity_passed": True, "support_passed": True, "total_citations": 0, "all_passed": True}) == "PASSED"


def test_project_deletion_coordinator_respects_aggregate_ownership():
    coordinator = Path(__file__).resolve().parents[1] / "app" / "project_deletion.py"
    tree = ast.parse(coordinator.read_text(encoding="utf-8"))
    direct_model_imports: list[str] = []
    direct_dml_calls: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app.models"):
            direct_model_imports.extend(a.name for a in node.names)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {"delete", "update", "insert"}:
                direct_dml_calls.append(node.func.id)
    assert not direct_model_imports, f"Coordinator must delegate to domains, not import models: {direct_model_imports}"
    assert not direct_dml_calls, f"Coordinator must not execute direct DML: {direct_dml_calls}"
