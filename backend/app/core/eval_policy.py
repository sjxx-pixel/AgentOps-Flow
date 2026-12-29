"""Resolve trusted Workspace profiles, composable eval engines, and egress policy."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import hashlib
import ipaddress
import json
import re
from typing import Any
from urllib.parse import urlsplit

from app.core.security_guards import BENCHMARK_FAKEIP
from app.schemas.governance import ModelProfile

OFFLINE = (None, "mock", "deterministic", "local_rule")
ROLES = ("target", "judge")
VALID_EXECUTION_MODES = ("LEGACY_INLINE", "PLATFORM_ATTESTED")
EVAL_PROVIDERS = ("deterministic", "deepeval", "promptfoo")
SEMVER_PATTERN = r"^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$"
SEMVER_RE = re.compile(SEMVER_PATTERN)
FAIL_CLOSED_ERROR_CODES = frozenset(
    {
        "MISSING_ENGINE_REPORT",
        "ENGINE_SCHEMA_MISMATCH",
        "ENGINE_VERSION_MISMATCH",
        "METRIC_OWNERSHIP_CONFLICT",
        "EGRESS_DENIED",
    }
)


class EvalIngestionError(ValueError):
    """Fail-Closed evaluation planning or report ingestion error with a canonical code."""

    def __init__(self, code: str, detail: str | None = None):
        if code not in FAIL_CLOSED_ERROR_CODES:
            raise ValueError(f"Unknown fail-closed error code: {code}")
        self.code = code
        self.detail = detail or code
        super().__init__(f"{code}: {detail}" if detail and detail != code else code)


class EgressDenied(EvalIngestionError):
    def __init__(self, detail: str = "EGRESS_DENIED"):
        super().__init__("EGRESS_DENIED", detail)


class UnknownModelProfile(ValueError):
    pass


def validate_semver(version: str | None) -> str | None:
    """Validate strict X.Y.Z semantic version override (None means worker pinned default)."""
    if version is None:
        return None
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise ValueError("Invalid semantic version (expected strict X.Y.Z)")
    return version


def promptfoo_requires_llm(cfg: Mapping[str, Any] | None) -> bool:
    """Single authoritative predicate: True iff a Promptfoo engine config requires an LLM."""
    if not isinstance(cfg, Mapping):
        return False
    judge_id = cfg.get("judge_profile_id")
    if isinstance(judge_id, str) and judge_id.strip():
        return True
    if cfg.get("redteam_mode") == "redteam":
        return True
    config_path = cfg.get("config_path")
    if isinstance(config_path, str) and config_path.strip():
        return True
    suites = cfg.get("suites")
    if isinstance(suites, Sequence) and not isinstance(suites, (str, bytes)):
        if any(isinstance(s, str) and s.startswith("redteam_") for s in suites):
            return True
    plugins = cfg.get("plugins")
    if isinstance(plugins, Sequence) and not isinstance(plugins, (str, bytes)):
        if any(isinstance(p, str) and p.strip() for p in plugins):
            return True
    return False


def _stage_uses_live_engines(stage: Mapping[str, Any]) -> bool:
    engines = stage.get("engines")
    if not isinstance(engines, list):
        return False
    for entry in engines:
        if not isinstance(entry, Mapping) or entry.get("enabled", True) is False:
            continue
        provider = entry.get("provider")
        raw_cfg = entry.get("config")
        cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
        if provider == "deepeval":
            return True
        if provider == "promptfoo" and promptfoo_requires_llm(cfg):
            return True
    return False


def normalize_stage_engines(stage: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return canonical enabled/configured engine specs for an eval stage.

    - Explicit ``engines`` list: validated & normalized dicts.
    - Omitted ``engines`` + custom ``script``: empty list (legacy custom repo script mode).
    - Omitted ``engines`` + no ``script``: offline zero-LLM ``deterministic`` default.
    """
    raw_engines = stage.get("engines")
    if raw_engines is None:
        if stage.get("script"):
            return []
        return [
            {
                "provider": "deterministic",
                "enabled": True,
                "version": None,
                "metrics": [],
                "config": {},
            }
        ]
    if not isinstance(raw_engines, list):
        raise ValueError("Invalid evaluation engines configuration")
    normalized: list[dict[str, Any]] = []
    seen_providers: set[str] = set()
    for entry in raw_engines:
        if not isinstance(entry, Mapping):
            raise ValueError("Invalid evaluation engine entry")
        provider = entry.get("provider")
        if not isinstance(provider, str) or provider not in EVAL_PROVIDERS:
            raise ValueError("Unsupported evaluation engine provider")
        if provider in seen_providers:
            raise ValueError("Duplicate evaluation engine provider")
        seen_providers.add(provider)
        enabled = entry.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError("Invalid evaluation engine enabled flag")
        version = validate_semver(entry.get("version"))
        metrics = entry.get("metrics", [])
        if not isinstance(metrics, list) or not all(
            isinstance(m, str) and m.strip() for m in metrics
        ):
            raise ValueError("Invalid evaluation engine metrics")
        config = entry.get("config", {})
        if not isinstance(config, Mapping):
            raise ValueError("Invalid evaluation engine config")
        normalized.append(
            {
                "provider": provider,
                "enabled": enabled,
                "version": version,
                "metrics": list(metrics),
                "config": dict(config),
            }
        )
    if not any(item["enabled"] for item in normalized):
        raise ValueError("At least one evaluation engine must be enabled")
    return normalized


def canonical_single_engine_config_hash(
    provider: str,
    version: str | None,
    metrics: Sequence[str],
    config: Mapping[str, Any],
) -> str:
    """Compute canonical SHA-256 fingerprint for a single engine plan."""
    payload = {
        "provider": provider,
        "version": version,
        "metrics": sorted(metrics),
        "config": dict(config),
    }
    raw = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def canonical_engine_plan_hash(engines: Sequence[Mapping[str, Any]]) -> str:
    """Compute canonical SHA-256 fingerprint over all enabled engine specs sorted by provider."""
    enabled_specs: list[dict[str, Any]] = sorted(
        (
            {
                "provider": str(e["provider"]),
                "version": e.get("version"),
                "metrics": sorted(str(m) for m in (e.get("metrics") or ())),
                "config": dict(e.get("config") or {}),
            }
            for e in engines
            if e.get("enabled", True) is True
        ),
        key=lambda item: str(item["provider"]),
    )
    raw = json.dumps(
        enabled_specs,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_attested_stage_policy(
    stage: dict,
    *,
    existing_jenkinsfile: bool = False,
    enabled: bool = True,
    selected_profiles: dict[str, ModelProfile] | None = None,
) -> str:
    """Validate canonical evaluation execution_mode invariants in one shared place."""
    mode = stage.get("execution_mode") or "LEGACY_INLINE"
    if mode not in VALID_EXECUTION_MODES:
        raise ValueError("Invalid evaluation execution mode")
    if mode == "PLATFORM_ATTESTED":
        if existing_jenkinsfile:
            raise ValueError("EXISTING Jenkinsfiles cannot use PLATFORM_ATTESTED mode")
        if enabled and not stage.get("dataset_version_id"):
            raise ValueError("PLATFORM_ATTESTED eval stage requires dataset_version_id")
        models = stage.get("model_config_json") or {}
        if selected_profiles and models.get("mode") != "live" and not _stage_uses_live_engines(stage):
            raise ValueError(
                "Deterministic PLATFORM_ATTESTED evaluation cannot bind live model profiles"
            )
    return mode


def evaluation_options(stage: dict) -> dict:
    live = (stage.get("model_config_json") or {}).get("mode") == "live" or _stage_uses_live_engines(
        stage
    )
    concurrency = stage.get("eval_concurrency", 4 if live else 1)
    trials = stage.get("total_trials", 1)
    cache = stage.get("allow_cache", False)
    if type(concurrency) is not int or not 1 <= concurrency <= 16:
        raise ValueError("Invalid eval_concurrency")
    if type(trials) is not int or not 1 <= trials <= 5:
        raise ValueError("Invalid total_trials")
    if type(cache) is not bool:
        raise ValueError("Invalid allow_cache")
    if stage.get("aggregation_policy", "strict-v1") != "strict-v1":
        raise ValueError("Invalid aggregation_policy")
    return dict(
        eval_concurrency=concurrency,
        total_trials=trials,
        allow_cache=cache,
        aggregation_policy="strict-v1",
    )


def compute_cache_key(
    workspace_id,
    project_id,
    dataset_version_id,
    dataset_content_sha256,
    commit_sha,
    eval_config_hash,
    total_trials,
    allow_external_llm,
    sensitivity_level,
    model_config_public,
    pricing_snapshot,
    *,
    engines_plan_sha256: str | None = None,
) -> str:
    payload: dict[str, Any] = dict(
        workspace_id=workspace_id,
        project_id=project_id,
        dataset_version_id=dataset_version_id,
        dataset_content_sha256=dataset_content_sha256,
        commit_sha=commit_sha,
        eval_config_hash=eval_config_hash,
        total_trials=total_trials,
        allow_external_llm=allow_external_llm,
        sensitivity_level=sensitivity_level,
        model_config_public=model_config_public,
        pricing_snapshot=pricing_snapshot,
    )
    if engines_plan_sha256 is not None:
        payload["engines_plan_sha256"] = engines_plan_sha256
    raw = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def eval_stage(config):
    stage = next(
        (
            stage["parameters"]
            for stage in config["stages"]
            if stage["key"] == "eval" and stage["enabled"]
        ),
        None,
    )
    return {**stage, **evaluation_options(stage)} if stage is not None else None


def is_local_endpoint(endpoint) -> bool:
    try:
        url = urlsplit(endpoint)
        host = (url.hostname or "").strip().lower()
        if url.scheme not in ("http", "https") or not host or url.username:
            return False
        if host in ("localhost", "host.docker.internal") or host.endswith(
            (".local", ".internal")
        ):
            return True
        ip = ipaddress.ip_address(host)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip in BENCHMARK_FAKEIP:
            return False
        return (ip.is_loopback or ip.is_private) and not ip.is_link_local
    except (ValueError, TypeError, AttributeError):
        return False


def _loopback(endpoint):
    return is_local_endpoint(endpoint)


def _node_is_engine_spec(node: Mapping[str, Any]) -> bool:
    return node.get("provider") in EVAL_PROVIDERS and "enabled" in node


def _engine_has_local_llm_binding(
    node: Mapping[str, Any], profiles: Mapping[str, ModelProfile]
) -> bool:
    raw_cfg = node.get("config")
    cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
    bound: list[str] = []
    for key in ("judge_profile_id", "target_profile_id", "profile_id"):
        val = cfg.get(key)
        if isinstance(val, str):
            bound.append(val)
    if not bound:
        return False
    return all(pid in profiles and profiles[pid].is_local for pid in bound)


def _node_requires_egress(
    node: Mapping[str, Any],
    profiles: Mapping[str, ModelProfile],
    local_endpoint: str | None,
) -> bool:
    endpoint = node.get("endpoint")
    if endpoint is not None and endpoint != local_endpoint and not _loopback(endpoint):
        return True
    if node.get("external_llm") is True:
        return True
    if _node_is_engine_spec(node):
        provider = node.get("provider")
        if provider == "deepeval":
            return not _engine_has_local_llm_binding(node, profiles)
        if provider == "promptfoo":
            raw_cfg = node.get("config")
            cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
            if promptfoo_requires_llm(cfg):
                return not _engine_has_local_llm_binding(node, profiles)
        return False
    return node.get("mode") not in OFFLINE or node.get("provider") not in (*OFFLINE, "local")


def resolve_profiles(
    config: dict, profiles: dict[str, ModelProfile], allowed: bool
) -> dict[str, ModelProfile]:
    selected: dict[str, ModelProfile] = {}
    denied = False
    pending: list[tuple[dict | list, str | None]] = [(config, None)]
    while pending:
        node, role = pending.pop()
        if isinstance(node, list):
            pending.extend((item, role) for item in node)
            continue
        if not isinstance(node, dict):
            continue
        if _node_is_engine_spec(node) and node.get("enabled") is False:
            continue
        references: list[tuple[str | None, object]] = [
            (r, node.get(r + "_profile_id")) for r in ROLES
        ]
        references.append((role, node.get("profile_id")))
        local_endpoint = None
        for key, identifier in references:
            if identifier is None:
                continue
            if not isinstance(identifier, str) or identifier not in profiles:
                raise UnknownModelProfile("Unknown model profile")
            profile = profiles[identifier]
            if key and selected.setdefault(key, profile) != profile:
                raise ValueError("Conflicting model profiles")
            if not profile.is_local:
                denied = True
            elif key == role:
                local_endpoint = profile.endpoint
        if _node_requires_egress(node, profiles, local_endpoint):
            denied = True
        for key, value in node.items():
            if isinstance(value, (list, dict)):
                pending.append((value, key if key in ROLES else role))
    if denied and not allowed:
        raise EgressDenied("EGRESS_DENIED")
    return selected


def encoded_config(config: dict, selected: dict[str, ModelProfile]) -> str:
    if not selected and config.get("mode") != "live":
        return ""
    metrics = config.get("metrics", [])
    if not isinstance(metrics, list) or not all(isinstance(m, str) for m in metrics):
        raise ValueError("Invalid evaluation metrics")
    mode = config.get("mode")
    if mode is not None and not isinstance(mode, str):
        raise ValueError("Invalid evaluation mode")
    public: dict[str, object] = {"mode": mode, "metrics": metrics}
    for role, profile in selected.items():
        public[role] = {
            "profile_id": profile.id,
            **profile.model_dump(
                mode="json",
                include={
                    "vendor",
                    "protocol",
                    "endpoint",
                    "model",
                    "is_local",
                    "supports_json_mode",
                    "thinking_mode",
                    "billing_currency",
                    "input_cost_per_1m",
                    "output_cost_per_1m",
                    "tiered_pricing_enabled",
                    "off_peak_input_cost_per_1m",
                    "off_peak_output_cost_per_1m",
                    "peak_hours_window",
                    "input_cost_per_1m_usd",
                    "output_cost_per_1m_usd",
                },
            ),
        }
    return base64.b64encode(json.dumps(public, sort_keys=True).encode()).decode("ascii")
