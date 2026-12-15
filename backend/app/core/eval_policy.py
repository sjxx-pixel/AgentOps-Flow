"""Resolve trusted Workspace profiles independently of evaluator-supplied locality flags."""

import base64
import hashlib
import ipaddress
import json
from urllib.parse import urlsplit

from app.schemas.governance import ModelProfile

OFFLINE = (None, "mock", "deterministic", "local_rule")
ROLES = ("target", "judge")
VALID_EXECUTION_MODES = ("LEGACY_INLINE", "PLATFORM_ATTESTED")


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
        if selected_profiles and models.get("mode") != "live":
            raise ValueError(
                "Deterministic PLATFORM_ATTESTED evaluation cannot bind live model profiles"
            )
    return mode


class EgressDenied(ValueError):
    pass


class UnknownModelProfile(ValueError):
    pass


def evaluation_options(stage: dict) -> dict:
    live = (stage.get("model_config_json") or {}).get("mode") == "live"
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
) -> str:
    payload = dict(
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
        return (ip.is_loopback or ip.is_private) and not ip.is_link_local
    except (ValueError, TypeError, AttributeError):
        return False


def _loopback(endpoint):
    return is_local_endpoint(endpoint)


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
        endpoint = node.get("endpoint")
        if (
            node.get("mode") not in OFFLINE
            or node.get("provider") not in (*OFFLINE, "local")
            or node.get("external_llm") is True
            or (
                endpoint is not None
                and endpoint != local_endpoint
                and not _loopback(endpoint)
            )
        ):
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
                    "input_cost_per_1m_usd",
                    "output_cost_per_1m_usd",
                },
            ),
        }
    return base64.b64encode(json.dumps(public, sort_keys=True).encode()).decode("ascii")
