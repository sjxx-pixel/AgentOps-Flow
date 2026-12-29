"""Promptfoo EvalProvider (Control Plane planner & raw output normalizer only).

Never executes Promptfoo or Node.js inside FastAPI (`AGENTS.md` §4).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import ipaddress
import json
from typing import Any
from urllib.parse import urlsplit

from app.adapters.protocols import (
    EngineExecutionPlan,
    EngineExecutionResult,
    EvalEngineSpec,
    EvalProviderId,
    NormalizedEngineCaseResult,
    NormalizedEngineOutput,
)
from app.core.context import AccessContext
from app.core.eval_policy import (
    EgressDenied,
    EvalIngestionError,
    canonical_single_engine_config_hash,
    promptfoo_requires_llm,
    validate_semver,
)
from app.core.security_guards import resolve_endpoint
from app.domains.evaluations.metric_registry import (
    SUPPORTED_METRICS_BY_ENGINE,
    validate_metric_ownership,
)

from .sut_protocol import SUT_PROTOCOL_CONFIG_KEYS, validate_sut_protocol_config

PINNED_PROMPTFOO_VERSION = "0.109.0"
_UNIT = Decimal("0.000001")
_ALLOWED_CONFIG_KEYS = (
    frozenset({"target_url", "judge_profile_id", "suites", "plugins", "config_path", "redteam_mode"})
    | SUT_PROTOCOL_CONFIG_KEYS
)
_ALLOWED_REDTEAM_MODES = frozenset({"eval", "redteam"})
_ALLOWED_SUITES = frozenset(
    {
        "blackbox_e2e",
        "redteam_prompt_injection",
        "redteam_pii",
        "redteam_jailbreak",
    }
)
_PLUGIN_TO_METRIC = {
    "prompt-injection": "PromptInjectionPassRate",
    "prompt_injection": "PromptInjectionPassRate",
    "pii": "PiiLeakagePassRate",
    "pii:direct": "PiiLeakagePassRate",
    "jailbreak": "JailbreakPassRate",
    "hijacking": "JailbreakPassRate",
}
_SUITE_TO_METRIC = {
    "redteam_prompt_injection": "PromptInjectionPassRate",
    "redteam_pii": "PiiLeakagePassRate",
    "redteam_jailbreak": "JailbreakPassRate",
    "blackbox_e2e": "RedTeamPassRate",
}


def _quantize_score(raw: Any, metric_name: str) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid boolean score for {metric_name}")
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Non-numeric score for {metric_name}") from None
    if not dec.is_finite() or dec < Decimal("0") or (dec > Decimal("1") and not metric_name.startswith("custom.")):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Score out of range for {metric_name}")
    return dec.quantize(_UNIT, rounding=ROUND_HALF_EVEN)


def _validate_promptfoo_config(cfg: Mapping[str, Any], *, allow_remote: bool) -> None:
    unknown_keys = set(cfg.keys()) - _ALLOWED_CONFIG_KEYS
    if unknown_keys:
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Unsupported promptfoo config keys: {sorted(unknown_keys)}",
        )
    if "target_url" in cfg and cfg["target_url"] is not None:
        raw_url = str(cfg["target_url"])
        parsed = urlsplit(raw_url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid promptfoo target_url")
        try:
            resolved = ipaddress.ip_address(
                resolve_endpoint(raw_url, allow_operator_local=True, allow_benchmark_fakeip=False)
            )
        except ValueError as exc:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Disallowed promptfoo target_url: {exc}") from None
        if not allow_remote and not (resolved.is_loopback or resolved.is_private):
            raise EgressDenied("Remote promptfoo target_url requires allow_external_llm=True")
    if "suites" in cfg and cfg["suites"] is not None:
        suites = cfg["suites"]
        if not isinstance(suites, list) or any(s not in _ALLOWED_SUITES for s in suites):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Unsupported promptfoo suite")
    if "plugins" in cfg and cfg["plugins"] is not None:
        plugins = cfg["plugins"]
        if not isinstance(plugins, list) or any(not isinstance(p, str) or not p.strip() for p in plugins):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid promptfoo plugins list")
    if "config_path" in cfg and cfg["config_path"] is not None:
        cp = cfg["config_path"]
        if not isinstance(cp, str) or not cp.strip() or ".." in cp or cp.startswith(("/", "\\")):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid promptfoo config_path")
    if "redteam_mode" in cfg and cfg["redteam_mode"] is not None:
        if cfg["redteam_mode"] not in _ALLOWED_REDTEAM_MODES:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Unsupported promptfoo redteam_mode")
    validate_sut_protocol_config(cfg, provider="promptfoo")


def _extract_promptfoo_rows(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    results = payload.get("results")
    if isinstance(results, Mapping) and isinstance(results.get("results"), list):
        rows = results["results"]
    elif isinstance(results, list):
        rows = results
    else:
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Missing Promptfoo results array")
    if any(not isinstance(r, Mapping) for r in rows):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Malformed Promptfoo result entry")
    return list(rows)


def _is_promptfoo_runtime_error(row: Mapping[str, Any]) -> bool:
    """Distinguish Promptfoo v0.109.0 assertion failure (failureReason=1/ASSERT) from execution ERROR."""
    fr = row.get("failureReason")
    if fr == 1 or str(fr or "").upper() == "ASSERT":
        return False
    if fr == 2 or str(fr or "").upper() == "ERROR":
        return True
    err = row.get("error")
    if not err:
        return False
    grading = row.get("gradingResult")
    if isinstance(grading, Mapping) and grading.get("pass") is False and (
        grading.get("assertion") is not None or grading.get("componentResults") is not None
    ):
        return False
    return True


def _promptfoo_row_metadata(row: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    tc = row.get("testCase")
    if isinstance(tc, Mapping) and isinstance(tc.get("metadata"), Mapping):
        merged.update(tc["metadata"])
    raw_meta = row.get("metadata")
    if isinstance(raw_meta, Mapping):
        merged.update(raw_meta)
    return merged


def _resolve_case_metrics(row: Mapping[str, Any]) -> tuple[dict[str, Decimal | None], list[dict[str, Any]], bool]:
    passed = bool(row.get("success", False))
    runtime_err = _is_promptfoo_runtime_error(row)
    error = row.get("error")
    raw_named = row.get("namedScores")
    named: Mapping[str, Any] = raw_named if isinstance(raw_named, Mapping) else {}
    meta = _promptfoo_row_metadata(row)
    plugin_id = str(meta.get("pluginId") or "").strip().lower()
    suite_name = str(meta.get("suite") or "").strip()

    scores: dict[str, Decimal | None] = {}
    for m_name, m_val in named.items():
        if not isinstance(m_name, str) or not m_name.strip():
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid Promptfoo namedScores key")
        validate_metric_ownership({"promptfoo": [m_name]})
        if m_val is None and not runtime_err:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Null namedScore for '{m_name}' without runtime error")
        q = _quantize_score(m_val, m_name)
        if q is not None and not runtime_err and m_name in _BINARY_PROMPTFOO_METRICS:
            if q not in (Decimal("0.000000"), Decimal("1.000000")):
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Non-binary namedScore for '{m_name}': {q}")
            if (not passed and q >= Decimal("1")) or (passed and q == Decimal("0")):
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Contradictory namedScore for '{m_name}'")
        scores[m_name] = q

    if not scores:
        metric = _SUITE_TO_METRIC.get(suite_name) or _PLUGIN_TO_METRIC.get(plugin_id) or "RedTeamPassRate"
        scores[metric] = None if runtime_err else (Decimal("1.000000") if passed else Decimal("0.000000"))

    findings: list[dict[str, Any]] = []
    if not passed or runtime_err:
        raw_grading = row.get("gradingResult")
        grading: Mapping[str, Any] = raw_grading if isinstance(raw_grading, Mapping) else {}
        findings.append(
            {
                "category": plugin_id or suite_name or "promptfoo",
                "reason": str(grading.get("reason") or error or "Promptfoo check failed"),
            }
        )
    return scores, findings, runtime_err


_BINARY_PROMPTFOO_METRICS = frozenset(
    {"PromptInjectionPassRate", "PiiLeakagePassRate", "JailbreakPassRate"}
)


def _group_promptfoo_rows(
    rows: list[Mapping[str, Any]], expected_hashes: Mapping[str, str]
) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    seen_probes: set[tuple[str, str]] = set()
    for row in rows:
        meta = _promptfoo_row_metadata(row)
        raw_vars = row.get("vars")
        vars_map: Mapping[str, Any] = raw_vars if isinstance(raw_vars, Mapping) else {}
        key = meta.get("case_key") or vars_map.get("case_key") or row.get("case_key")
        if not isinstance(key, str) or key not in expected_hashes:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Unexpected Promptfoo case_key: {key!r}")
        probe_tag = meta.get("probe_id") or meta.get("suite")
        if key in grouped and not isinstance(probe_tag, str):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Unexpected Promptfoo case_key: {key!r}")
        if isinstance(probe_tag, str):
            probe_key = (key, f"{meta.get('suite') or ''}:{probe_tag}")
            if probe_key in seen_probes:
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Duplicate Promptfoo probe for case_key: {key!r}")
            seen_probes.add(probe_key)
        grouped.setdefault(key, []).append(row)
    return grouped


def _merge_promptfoo_case_rows(
    key: str,
    key_rows: list[Mapping[str, Any]],
    buckets: dict[str, list[Decimal | None]],
) -> NormalizedEngineCaseResult:
    metric_samples: dict[str, list[Decimal | None]] = {}
    all_findings: list[dict[str, Any]] = []
    errors: list[str] = []
    any_failed = False
    trace_id: str | None = None
    for row in key_rows:
        meta = _promptfoo_row_metadata(row)
        if trace_id is None and isinstance(meta.get("trace_id"), str):
            trace_id = meta["trace_id"]
        row_scores, row_findings, runtime_err = _resolve_case_metrics(row)
        all_findings.extend(row_findings)
        error = row.get("error")
        passed = bool(row.get("success", False))
        if runtime_err:
            errors.append(str(error or "Promptfoo runtime error"))
        elif not passed:
            any_failed = True
        for m_name, m_val in row_scores.items():
            metric_samples.setdefault(m_name, []).append(m_val)

    merged_scores: dict[str, Decimal | None] = {}
    for m_name, vals in metric_samples.items():
        if any(v is None for v in vals):
            merged_scores[m_name] = None
        else:
            non_null = [v for v in vals if v is not None]
            if m_name in _BINARY_PROMPTFOO_METRICS:
                merged_scores[m_name] = (
                    Decimal("1.000000")
                    if all(v >= Decimal("1") for v in non_null)
                    else Decimal("0.000000")
                )
            else:
                merged_scores[m_name] = (
                    sum(non_null, Decimal("0")) / Decimal(len(non_null))
                ).quantize(_UNIT, rounding=ROUND_HALF_EVEN)
        buckets.setdefault(m_name, []).append(merged_scores[m_name])

    status = "ERROR" if errors else ("FAIL" if any_failed else "PASS")
    return NormalizedEngineCaseResult(
        case_key=key,
        status=status,  # type: ignore[arg-type]
        metric_scores=merged_scores,
        findings=tuple(all_findings),
        failure_reason="; ".join(errors) if errors else ("Promptfoo assertion failed" if any_failed else None),
        external_trace_id=trace_id,
    )


class PromptfooProvider:
    """Control Plane planner and normalizer for the Promptfoo red-team & E2E engine."""

    provider_id: EvalProviderId = "promptfoo"
    pinned_version: str = PINNED_PROMPTFOO_VERSION
    supported_metrics: frozenset[str] = SUPPORTED_METRICS_BY_ENGINE["promptfoo"]
    requires_llm: bool = False

    def validate_and_plan(
        self,
        spec: EvalEngineSpec,
        *,
        allow_external_llm: bool,
        has_local_llm: bool,
    ) -> EngineExecutionPlan:
        if spec.provider != self.provider_id:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Expected provider '{self.provider_id}'")
        override = validate_semver(spec.version)
        cfg = dict(spec.config or {})
        _validate_promptfoo_config(cfg, allow_remote=allow_external_llm)

        uses_llm = promptfoo_requires_llm(cfg)
        if uses_llm and not allow_external_llm and not has_local_llm:
            raise EgressDenied("Promptfoo red-team/LLM grading requires an allowed or local LLM")

        raw_suites = cfg.get("suites")
        suite_list = raw_suites if isinstance(raw_suites, list) else []
        default_metrics = tuple(
            dict.fromkeys(
                _SUITE_TO_METRIC[s] for s in suite_list if isinstance(s, str) and s in _SUITE_TO_METRIC
            )
        ) or ("RedTeamPassRate",)
        metrics = tuple(dict.fromkeys(spec.metrics)) or default_metrics
        validate_metric_ownership({self.provider_id: metrics})
        resolved = override or self.pinned_version
        return EngineExecutionPlan(
            provider=self.provider_id,
            requested_version=override,
            resolved_version=resolved,
            version_source="user_override" if override is not None else "pinned_default",
            metrics=metrics,
            requires_llm=uses_llm,
            config=cfg,
            config_sha256=canonical_single_engine_config_hash(
                self.provider_id, resolved, metrics, cfg
            ),
        )

    def normalize_raw_output(
        self,
        ctx: AccessContext,
        raw: bytes,
        *,
        expected_hashes: Mapping[str, str],
        expected_version: str | None,
    ) -> NormalizedEngineOutput:
        del ctx
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid Promptfoo JSON: {exc}") from None
        if not isinstance(payload, Mapping):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Promptfoo output must be a JSON object")

        rows = _extract_promptfoo_rows(payload)
        raw_ver = payload.get("evalVersion") or payload.get("version") or self.pinned_version
        if not isinstance(raw_ver, str):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid Promptfoo version field")
        try:
            validate_semver(raw_ver)
        except ValueError as exc:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", str(exc)) from None
        if expected_version is not None and raw_ver != expected_version:
            raise EvalIngestionError(
                "ENGINE_VERSION_MISMATCH",
                f"promptfoo expected {expected_version}, got {raw_ver}",
            )

        grouped_rows = _group_promptfoo_rows(rows, expected_hashes)
        cases: list[NormalizedEngineCaseResult] = []
        seen: set[str] = set(grouped_rows.keys())
        buckets: dict[str, list[Decimal | None]] = {}
        has_error = False
        for key, key_rows in grouped_rows.items():
            case_res = _merge_promptfoo_case_rows(key, key_rows, buckets)
            if case_res.status == "ERROR":
                has_error = True
            cases.append(case_res)

        if not has_error and seen != set(expected_hashes.keys()):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Incomplete Promptfoo case coverage")

        run_metrics: dict[str, Decimal | None] = {}
        for name, values in buckets.items():
            non_null = [v for v in values if v is not None]
            run_metrics[name] = (
                (sum(non_null, Decimal("0")) / Decimal(len(non_null))).quantize(_UNIT, rounding=ROUND_HALF_EVEN)
                if len(non_null) == len(values) and non_null
                else None
            )

        cfg_sha = str(
            payload.get("config_sha256")
            or canonical_single_engine_config_hash(self.provider_id, raw_ver, sorted(buckets), {})
        )
        engine = EngineExecutionResult(
            provider=self.provider_id,
            version=raw_ver,
            version_source="user_override" if expected_version is not None else "pinned_default",
            status="ERROR" if has_error else "COMPLETED",
            config_sha256=cfg_sha,
            failure_reason="PROMPTFOO_FAILURE" if has_error else None,
        )
        return NormalizedEngineOutput(engine=engine, cases=tuple(cases), run_metrics=run_metrics)
