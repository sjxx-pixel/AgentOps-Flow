"""Promptfoo EvalProvider (Control Plane planner & raw output normalizer only).

Never executes Promptfoo or Node.js inside FastAPI (`AGENTS.md` §4).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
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
from app.domains.evaluations.metric_registry import (
    SUPPORTED_METRICS_BY_ENGINE,
    validate_metric_ownership,
)

PINNED_PROMPTFOO_VERSION = "0.109.0"
_UNIT = Decimal("0.000001")
_ALLOWED_CONFIG_KEYS = frozenset(
    {"target_url", "judge_profile_id", "suites", "plugins", "config_path"}
)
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


def _validate_promptfoo_config(cfg: Mapping[str, Any]) -> None:
    unknown_keys = set(cfg.keys()) - _ALLOWED_CONFIG_KEYS
    if unknown_keys:
        raise EvalIngestionError(
            "ENGINE_SCHEMA_MISMATCH",
            f"Unsupported promptfoo config keys: {sorted(unknown_keys)}",
        )
    if "target_url" in cfg and cfg["target_url"] is not None:
        parsed = urlsplit(str(cfg["target_url"]))
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid promptfoo target_url")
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


def _resolve_case_metrics(row: Mapping[str, Any]) -> tuple[dict[str, Decimal | None], list[dict[str, Any]]]:
    passed = bool(row.get("success", False))
    error = row.get("error")
    raw_named = row.get("namedScores")
    named: Mapping[str, Any] = raw_named if isinstance(raw_named, Mapping) else {}
    raw_meta = row.get("metadata")
    meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    plugin_id = str(meta.get("pluginId") or "").strip().lower()

    scores: dict[str, Decimal | None] = {}
    for m_name, m_val in named.items():
        if not isinstance(m_name, str) or not m_name.strip():
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid Promptfoo namedScores key")
        validate_metric_ownership({"promptfoo": [m_name]})
        scores[m_name] = _quantize_score(m_val, m_name)

    if not scores:
        metric = _PLUGIN_TO_METRIC.get(plugin_id, "RedTeamPassRate")
        scores[metric] = None if error else (Decimal("1.000000") if passed else Decimal("0.000000"))

    findings: list[dict[str, Any]] = []
    if not passed:
        raw_grading = row.get("gradingResult")
        grading: Mapping[str, Any] = raw_grading if isinstance(raw_grading, Mapping) else {}
        findings.append(
            {
                "category": plugin_id or "promptfoo",
                "reason": str(error or grading.get("reason") or "Promptfoo check failed"),
            }
        )
    return scores, findings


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
        _validate_promptfoo_config(cfg)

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

        cases: list[NormalizedEngineCaseResult] = []
        seen: set[str] = set()
        buckets: dict[str, list[Decimal | None]] = {}
        has_error = False
        for row in rows:
            raw_meta = row.get("metadata")
            meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
            raw_vars = row.get("vars")
            vars_map: Mapping[str, Any] = raw_vars if isinstance(raw_vars, Mapping) else {}
            key = meta.get("case_key") or vars_map.get("case_key") or row.get("case_key")
            if not isinstance(key, str) or key not in expected_hashes or key in seen:
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Unexpected Promptfoo case_key: {key!r}")
            seen.add(key)

            scores, findings = _resolve_case_metrics(row)
            error = row.get("error")
            passed = bool(row.get("success", False))
            status = "ERROR" if error else ("PASS" if passed else "FAIL")
            if status == "ERROR":
                has_error = True
            for m_name, m_val in scores.items():
                buckets.setdefault(m_name, []).append(m_val)
            cases.append(
                NormalizedEngineCaseResult(
                    case_key=key,
                    status=status,  # type: ignore[arg-type]
                    metric_scores=scores,
                    findings=tuple(findings),
                    failure_reason=str(error) if error else (None if passed else "Promptfoo assertion failed"),
                    external_trace_id=meta.get("trace_id") if isinstance(meta.get("trace_id"), str) else None,
                )
            )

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
