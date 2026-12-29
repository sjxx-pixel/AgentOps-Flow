"""Redacted, egress-governed AI root-cause explanation for runtime & platform errors."""

from __future__ import annotations

from collections.abc import Callable
import re
from typing import Any, Literal

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.adapters.llm import ModelConfig, ModelSuggestions, egress_denied
from app.adapters.protocols import DiagnosticInput, EgressPolicy, LLMProvider, SecretProvider
from app.core.context import AccessContext
from app.core.db import scoped
from app.core.errors import ServiceError
from app.core.eval_policy import is_local_endpoint
from app.core.redaction import MASK, Redactor
from app.domains.audit import append
from app.domains.evaluations.egress import eval_runs_allow_external_llm
from app.domains.projects import load_project, require_operator
from app.models import EvalDataset
from app.schemas.diagnostics import (
    DiagnosticModelReadinessView,
    ErrorExplainRequest,
    ErrorExplainView,
    ModelReadinessProfileView,
)
from app.schemas.governance import ModelProfile, ModelSettings

_WIN_ABS_PATH_RE = re.compile(r"[A-Za-z]:(?:\\[^\s\"'`<>|;,)\]]+|/[^\s\"'`<>|;,)\]]+)")
_POSIX_HOME_PATH_RE = re.compile(r"/(?:Users|home)/[^\s\"'`<>|;,)\]]+")
_SENSITIVE_KEY_RE = re.compile(
    r"(secret|token|password|passwd|api[_-]?key|private[_-]?key|authorization|cookie|credential|dsn)",
    re.IGNORECASE,
)
_MAX_EXCERPT_BYTES = 8 * 1024
_MAX_TEXT_CHARS = 1200


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore") + "\n...[truncated]"


def scrub_text_for_ai(text: str, redactor: Redactor, *, max_chars: int = _MAX_TEXT_CHARS) -> str:
    """Redact workspace secrets/patterns and strip absolute host filesystem paths."""
    cleaned = redactor.redact(text)
    cleaned = _WIN_ABS_PATH_RE.sub("<HOST_PATH>", cleaned)
    cleaned = _POSIX_HOME_PATH_RE.sub("<HOST_PATH>", cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "...[truncated]"
    return cleaned


def scrub_context_for_ai(value: Any, redactor: Redactor, *, depth: int = 0) -> Any:
    """Recursively scrub secrets, sensitive keys, and host paths from error context."""
    if depth >= 5:
        return "[truncated]"
    if isinstance(value, str):
        return scrub_text_for_ai(value, redactor, max_chars=400)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (raw_k, raw_v) in enumerate(value.items()):
            if idx >= 32:
                break
            key = str(raw_k)[:80]
            if _SENSITIVE_KEY_RE.search(key):
                out[key] = MASK
            else:
                out[key] = scrub_context_for_ai(raw_v, redactor, depth=depth + 1)
        return out
    if isinstance(value, list):
        return [scrub_context_for_ai(item, redactor, depth=depth + 1) for item in value[:24]]
    return value


def _is_profile_local(profile: ModelProfile) -> bool:
    return bool(profile.model.strip() and profile.is_local and is_local_endpoint(profile.endpoint))


def _to_profile_view(profile: ModelProfile) -> ModelReadinessProfileView:
    return ModelReadinessProfileView(
        id=profile.id,
        label=profile.name or profile.model,
        vendor=profile.vendor,
        model=profile.model,
        is_local=_is_profile_local(profile),
    )


def _project_allows_cloud_explain(
    db: Session, ctx: AccessContext, project_id: str | None
) -> bool:
    if not project_id:
        return True
    load_project(db, ctx, project_id)
    if not eval_runs_allow_external_llm(
        db,
        ctx,
        project_id=project_id,
        eval_run_ids=(),
        check_approved_notes=True,
    ):
        return False
    restricted_dataset = db.scalar(
        scoped(ctx, EvalDataset)
        .with_only_columns(EvalDataset.id)
        .where(
            EvalDataset.project_id == project_id,
            or_(
                EvalDataset.sensitivity_level == "RESTRICTED",
                EvalDataset.allow_external_llm.is_(False),
            ),
        )
        .limit(1)
    )
    return restricted_dataset is None


def _pick_profile(
    settings: ModelSettings, requested_id: str | None
) -> tuple[ModelProfile | None, list[ModelProfile], list[ModelProfile]]:
    configured = [p for p in (settings.profiles or []) if p.model.strip()]
    local_profiles = [p for p in configured if _is_profile_local(p)]
    cloud_profiles = [p for p in configured if not _is_profile_local(p)]
    if requested_id:
        return settings.by_id.get(requested_id), local_profiles, cloud_profiles
    default = settings.by_id.get(settings.default_profile_id) if settings.default_profile_id else None
    if default and default.model.strip():
        return default, local_profiles, cloud_profiles
    if local_profiles:
        return local_profiles[0], local_profiles, cloud_profiles
    if cloud_profiles:
        return cloud_profiles[0], local_profiles, cloud_profiles
    return None, local_profiles, cloud_profiles


def check_model_readiness(
    db: Session,
    ctx: AccessContext,
    settings: ModelSettings,
    project_id: str | None = None,
) -> DiagnosticModelReadinessView:
    """Return zero-secret workspace LLM readiness for AI error troubleshooting."""
    selected, local_profiles, cloud_profiles = _pick_profile(settings, None)
    external_allowed = _project_allows_cloud_explain(db, ctx, project_id)
    status: Literal["LOCAL_READY", "CLOUD_READY", "UNCONFIGURED"]
    if selected is None:
        status = "UNCONFIGURED"
    elif _is_profile_local(selected):
        status = "LOCAL_READY"
    else:
        status = "CLOUD_READY"
    return DiagnosticModelReadinessView(
        status=status,
        recommended_profile=_to_profile_view(selected) if selected else None,
        local_profiles=[_to_profile_view(p) for p in local_profiles],
        cloud_profiles=[_to_profile_view(p) for p in cloud_profiles],
        has_local_model=bool(local_profiles),
        has_cloud_model=bool(cloud_profiles),
        external_llm_allowed=external_allowed,
    )


def _build_explain_evidence(
    data: ErrorExplainRequest, redactor: Redactor
) -> tuple[dict[str, Any], tuple[str, ...], dict[str, Any]]:
    facts: dict[str, Any] = {
        "task": "advisory_error_root_cause_diagnosis",
        "source": data.source,
        "error_code": scrub_text_for_ai(data.error_code or "UNKNOWN", redactor, max_chars=120),
        "error_title": scrub_text_for_ai(data.title, redactor, max_chars=500),
    }
    if data.detail:
        facts["error_detail"] = scrub_text_for_ai(data.detail, redactor, max_chars=1000)
    if data.context_json:
        facts["context"] = scrub_context_for_ai(data.context_json, redactor)
    excerpts: list[str] = []
    if data.log_lines:
        scrubbed_lines = [
            scrub_text_for_ai(line, redactor, max_chars=500)
            for line in data.log_lines[-80:]
            if isinstance(line, str) and line.strip()
        ]
        if scrubbed_lines:
            joined = _truncate_utf8("\n".join(scrubbed_lines), _MAX_EXCERPT_BYTES)
            excerpts.append(f"Recent redacted log tail:\n{joined}")
    preview = {
        "facts": facts,
        "excerpts": excerpts,
        "privacy_guarantees": [
            "No .env files or raw secret credentials included",
            "Known workspace secrets and token patterns masked",
            "Host absolute paths stripped to <HOST_PATH>",
            "Advisory diagnosis only — zero automatic shell execution",
        ],
    }
    return facts, tuple(excerpts), preview


def explain_error_with_model(
    db: Session,
    ctx: AccessContext,
    data: ErrorExplainRequest,
    *,
    settings: ModelSettings,
    resolve_config: Callable[[str | None], tuple[str, ModelConfig]],
    secrets: SecretProvider,
    redactor_fn: Callable[[AccessContext], Redactor],
    model_fn: Callable[[ModelConfig, Redactor], LLMProvider],
) -> ErrorExplainView:
    """Explain an error or local runtime crash using a local or user-confirmed cloud LLM."""
    del secrets
    require_operator(ctx)
    project_id = str(data.project_id) if data.project_id else None
    if project_id:
        load_project(db, ctx, project_id)

    selected_profile, _, _ = _pick_profile(settings, data.profile_id)
    redactor = redactor_fn(ctx)
    facts, excerpts, preview = _build_explain_evidence(data, redactor)

    if selected_profile is None:
        if data.preview_only:
            return ErrorExplainView(
                mode="PREVIEW",
                profile_id=None,
                profile_label=None,
                model=None,
                is_local=False,
                redacted_payload_preview=preview,
            )
        raise ServiceError(
            503,
            "AI_MODEL_UNCONFIGURED",
            "No AI model profile is configured. Configure a local model (such as Ollama) or a cloud model in Settings -> Models.",
        )

    profile_is_local = _is_profile_local(selected_profile)
    profile_label = selected_profile.name or selected_profile.model
    if data.preview_only:
        return ErrorExplainView(
            mode="PREVIEW",
            profile_id=selected_profile.id,
            profile_label=profile_label,
            model=selected_profile.model,
            is_local=profile_is_local,
            redacted_payload_preview=preview,
        )

    if not profile_is_local:
        if not _project_allows_cloud_explain(db, ctx, project_id):
            raise egress_denied()
        if not data.allow_cloud_send:
            raise ServiceError(
                409,
                "CLOUD_CONFIRMATION_REQUIRED",
                "Explicit user confirmation is required before sending redacted error context to a cloud model.",
            )

    profile_id, config = resolve_config(selected_profile.id)
    config_is_local = bool(config.is_local and is_local_endpoint(config.endpoint))
    if not config_is_local and not _project_allows_cloud_explain(db, ctx, project_id):
        raise egress_denied()

    # Commit short DB transaction before outbound LLM I/O (AGENTS.md §5).
    db.commit()

    suggestions = model_fn(config, redactor).diagnose(
        ctx,
        DiagnosticInput(facts, excerpts),
        EgressPolicy("model", True),
    )
    category: str | None = None
    confidence = None
    if isinstance(suggestions, ModelSuggestions):
        category, confidence = suggestions.root_cause_category, suggestions.confidence

    append(
        db,
        ctx,
        "POST /diagnostics/explain-error",
        "diagnostic_explain",
        project_id or ctx.workspace_id,
    )
    db.commit()

    return ErrorExplainView(
        mode="LOCAL_LLM" if config_is_local else "CLOUD_LLM",
        profile_id=profile_id,
        profile_label=profile_label,
        model=config.model,
        is_local=config_is_local,
        root_cause_category=category,
        confidence=confidence,
        hypotheses=list(suggestions.hypotheses),
        recommended_fixes=list(suggestions.recommended_fixes),
        redacted_payload_preview=preview,
    )
