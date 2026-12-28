"""Optional external Langfuse ObservabilityProvider adapter (pure httpx, zero SDK deps).

All external I/O enforces:
- DNS-pinned SSRF protection via ``resolve_endpoint`` + ``PinnedGitTransport`` (no redirects)
- Strict 10s HTTP timeout and 4 MiB streaming response size cap
- Secret redaction on every returned payload and diagnostic detail
- Strictly non-blocking behavior for CI/CD runs, eval ingestion, and quality gates
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import ipaddress
import json
import logging
import re
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import JsonValue
from sqlalchemy import select

from app.adapters.git.remote import PinnedGitTransport
from app.adapters.protocols import (
    ConnectionStatus,
    FailedTraceSample,
    JsonObject,
    ObservabilityProvider,
    RedactedEvent,
    SealedSecret,
    SecretProvider,
)
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.eval_policy import is_local_endpoint
from app.core.redaction import Redactor
from app.core.security_guards import BENCHMARK_FAKEIP, resolve_endpoint
from app.models import Credential, Workspace
from app.schemas.governance import ObservabilitySettings

logger = logging.getLogger("agentopsflow.observability.langfuse")

LANGFUSE_TIMEOUT_SECONDS = 10.0
LANGFUSE_MAX_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MiB cap
LANGFUSE_CREDENTIAL_KIND = "langfuse"
_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_PROJECT_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}$")
_MAX_TRACE_URL_LENGTH = 512
_MAX_TRACE_LIMIT = 50
_FAILURE_MARKERS = frozenset({"ERROR", "FAIL", "FAILED", "CRITICAL"})


class ObservabilityUnavailable(ServiceError):
    """Raised on explicit interactive observability queries when the remote service is unreachable."""

    def __init__(self, message: str):
        super().__init__(503, "OBSERVABILITY_UNAVAILABLE", message)


class _ResponseTooLarge(ValueError):
    pass


@dataclass(frozen=True)
class _ResolvedLangfuseConfig:
    base_url: str
    public_key: str
    secret_key: str
    project_slug: str | None
    emit_eval_scores: bool
    enable_trace_import: bool


def parse_langfuse_credential(raw_secret: str) -> tuple[str, str]:
    """Parse and validate a Vault 'langfuse' credential JSON secret."""
    try:
        parsed = json.loads(raw_secret)
    except ValueError as exc:
        raise ValueError("Langfuse credential must be a JSON object") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Langfuse credential must be a JSON object")
    pk = parsed.get("public_key")
    sk = parsed.get("secret_key")
    if not isinstance(pk, str) or not isinstance(sk, str):
        raise ValueError("Langfuse credential requires string 'public_key' and 'secret_key'")
    pk_clean, sk_clean = pk.strip(), sk.strip()
    if not pk_clean or not sk_clean:
        raise ValueError("Langfuse 'public_key' and 'secret_key' must be non-empty")
    if len(pk_clean) > 512 or len(sk_clean) > 512:
        raise ValueError("Langfuse key exceeds maximum length")
    for key_val in (pk_clean, sk_clean):
        if any(ord(c) <= 32 or ord(c) == 127 for c in key_val):
            raise ValueError("Langfuse keys must not contain whitespace or control characters")
    return pk_clean, sk_clean


def _is_safe_base_url_syntax(base_url: str) -> bool:
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.query
        or "\\" in base_url
        or any(ord(c) < 33 or ord(c) == 127 for c in base_url)
    ):
        return False
    try:
        ip = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip in BENCHMARK_FAKEIP:
        return False
    return not (
        ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or (ip.is_reserved and not ip.is_loopback)
    )


def safe_trace_url(
    base_url: str | None, project_slug: str | None, trace_id: str | None
) -> str | None:
    """Build a safe http(s) Langfuse trace URL or return None on any invalid input."""
    if not isinstance(base_url, str) or not isinstance(trace_id, str):
        return None
    cleaned_base = base_url.strip().rstrip("/")
    cleaned_trace = trace_id.strip()
    if not cleaned_base or not _TRACE_ID_RE.fullmatch(cleaned_trace):
        return None
    if not _is_safe_base_url_syntax(cleaned_base):
        return None
    encoded_trace = quote(cleaned_trace, safe="")
    if project_slug:
        slug = project_slug.strip()
        if not _PROJECT_SLUG_RE.fullmatch(slug):
            return None
        url = f"{cleaned_base}/project/{quote(slug, safe='')}/traces/{encoded_trace}"
    else:
        url = f"{cleaned_base}/traces/{encoded_trace}"
    return url if len(url) <= _MAX_TRACE_URL_LENGTH else None


def _redact_json_value(value: Any, redactor: Redactor) -> JsonValue:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, list):
        return [_redact_json_value(item, redactor) for item in value]
    if isinstance(value, dict):
        return {
            redactor.redact(str(k)): _redact_json_value(v, redactor)
            for k, v in value.items()
        }
    return redactor.redact(str(value))


def _read_bounded_json(response: httpx.Response, max_bytes: int = LANGFUSE_MAX_RESPONSE_BYTES) -> Any:
    header_len = response.headers.get("content-length")
    if header_len is not None:
        try:
            if int(header_len) > max_bytes:
                raise _ResponseTooLarge("Langfuse response exceeded 4 MiB limit")
        except ValueError:
            pass
    buf = bytearray()
    for chunk in response.iter_bytes(chunk_size=16384):
        if len(buf) + len(chunk) > max_bytes:
            raise _ResponseTooLarge("Langfuse response exceeded 4 MiB limit")
        buf.extend(chunk)
    try:
        return json.loads(buf.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Invalid JSON response from Langfuse") from exc


def _to_decimal_score(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return val if val.is_finite() else None


def _extract_trace_min_score(item: Mapping[str, Any]) -> Decimal | None:
    scores: list[Decimal] = []
    direct = _to_decimal_score(item.get("score"))
    if direct is not None:
        scores.append(direct)
    raw_scores = item.get("scores")
    if isinstance(raw_scores, list):
        for entry in raw_scores:
            if isinstance(entry, Mapping):
                val = _to_decimal_score(entry.get("value"))
                if val is not None:
                    scores.append(val)
    return min(scores) if scores else None


def _is_explicit_trace_failure(item: Mapping[str, Any], tags: tuple[str, ...]) -> bool:
    for field_name in ("level", "status"):
        val = item.get(field_name)
        if isinstance(val, str) and val.strip().upper() in _FAILURE_MARKERS:
            return True
    meta = item.get("metadata")
    if isinstance(meta, Mapping):
        for key in ("status", "level", "outcome"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip().upper() in _FAILURE_MARKERS:
                return True
        if meta.get("error"):
            return True
    if any(t.strip().lower() in {"error", "fail", "failed"} for t in tags):
        return True
    return False


def _trace_matches_failure_filter(
    item: Mapping[str, Any],
    *,
    tags: tuple[str, ...],
    score: Decimal | None,
    tag_filter: str | None,
    max_score: Decimal | None,
) -> bool:
    if tag_filter and tag_filter not in tags:
        return False
    explicit_fail = _is_explicit_trace_failure(item, tags)
    if max_score is not None:
        if score is not None:
            return score <= max_score
        return explicit_fail
    if explicit_fail:
        return True
    return score is not None and score < Decimal("1")


def _parse_iso_datetime(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class LangfuseObservabilityAdapter:
    """Optional external Langfuse ObservabilityProvider layered over structured logging."""

    def __init__(
        self,
        sessions,
        secrets: SecretProvider,
        *,
        fallback: ObservabilityProvider | None = None,
        redactor_factory: Callable[[AccessContext], Redactor] | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.sessions = sessions
        self.secrets = secrets
        if fallback is None:
            from app.adapters.observability import StructuredLogObservabilityAdapter

            fallback = StructuredLogObservabilityAdapter(Redactor())
        self.fallback = fallback
        self.redactor_factory = redactor_factory
        self.transport = transport

    def _build_redactor(self, ctx: AccessContext, extra_secrets: tuple[str, ...] = ()) -> Redactor:
        base_secrets: list[str] = list(extra_secrets)
        if self.redactor_factory is not None:
            try:
                ws_redactor = self.redactor_factory(ctx)
                base_secrets.extend(ws_redactor.secrets)
            except Exception:
                pass
        return Redactor(base_secrets)

    def _load_settings(self, ctx: AccessContext) -> ObservabilitySettings:
        with self.sessions() as db:
            raw = db.scalar(
                select(Workspace.observability_settings_json).where(
                    Workspace.id == ctx.workspace_id
                )
            )
        return ObservabilitySettings.model_validate(raw or {})

    def _load_config(self, ctx: AccessContext) -> tuple[ObservabilitySettings, _ResolvedLangfuseConfig | None, str | None]:
        """Load settings and unseal Langfuse keys in a single short DB transaction."""
        with self.sessions() as db:
            raw = db.scalar(
                select(Workspace.observability_settings_json).where(
                    Workspace.id == ctx.workspace_id
                )
            )
            settings = ObservabilitySettings.model_validate(raw or {})
            if settings.provider != "langfuse" or not settings.enabled:
                return settings, None, "External observability is disabled"
            if not settings.base_url:
                return settings, None, "Langfuse base URL is not configured"
            if not settings.credential_id:
                return settings, None, "Langfuse credential is not configured"
            row = db.execute(
                select(Credential.ciphertext, Credential.key_version).where(
                    Credential.workspace_id == ctx.workspace_id,
                    Credential.id == str(settings.credential_id),
                    Credential.kind == LANGFUSE_CREDENTIAL_KIND,
                )
            ).one_or_none()
            if row is None:
                return settings, None, "Langfuse credential not found or incompatible"
            raw_secret = (
                self.secrets.open(ctx, str(settings.credential_id), SealedSecret(*row))
                .get_secret_value()
                .decode("utf-8")
            )
        try:
            public_key, secret_key = parse_langfuse_credential(raw_secret)
        except ValueError as exc:
            return settings, None, f"Invalid Langfuse credential: {exc}"
        cfg = _ResolvedLangfuseConfig(
            base_url=settings.base_url.rstrip("/"),
            public_key=public_key,
            secret_key=secret_key,
            project_slug=settings.project_slug,
            emit_eval_scores=bool(settings.emit_eval_scores),
            enable_trace_import=bool(settings.enable_trace_import),
        )
        return settings, cfg, None

    def _make_client(self, cfg: _ResolvedLangfuseConfig) -> httpx.Client:
        pinned_ip = resolve_endpoint(cfg.base_url, allow_operator_local=True)
        return httpx.Client(
            base_url=cfg.base_url + "/",
            auth=(cfg.public_key, cfg.secret_key),
            headers={"Accept": "application/json", "User-Agent": "AgentOpsFlow-Observability/1.0"},
            transport=self.transport or PinnedGitTransport(pinned_ip),
            timeout=httpx.Timeout(LANGFUSE_TIMEOUT_SECONDS),
            follow_redirects=False,
            trust_env=False,
        )

    def emit(self, ctx: AccessContext, event: RedactedEvent) -> None:
        """Emit structured log locally; optionally forward eval.score to Langfuse non-blockingly."""
        self.fallback.emit(ctx, event)
        if event.name != "eval.score":
            return
        try:
            self._emit_score_best_effort(ctx, event)
        except Exception as exc:
            redactor = self._build_redactor(ctx)
            logger.warning(
                "Non-blocking Langfuse score emission skipped: %s",
                redactor.redact(str(exc))[:256],
            )

    def _emit_score_best_effort(self, ctx: AccessContext, event: RedactedEvent) -> None:
        _, cfg, err = self._load_config(ctx)
        if err is not None or cfg is None or not cfg.emit_eval_scores:
            return
        allow_external = bool(event.attributes.get("allow_external_llm", False))
        if not allow_external and not is_local_endpoint(cfg.base_url):
            return
        trace_id = str(event.attributes.get("trace_id") or "").strip()
        metric_name = str(event.attributes.get("metric") or "").strip()
        score_val = _to_decimal_score(event.attributes.get("value"))
        if not _TRACE_ID_RE.fullmatch(trace_id) or not metric_name or score_val is None:
            return
        redactor = self._build_redactor(ctx, (cfg.public_key, cfg.secret_key))
        body = {
            "traceId": trace_id,
            "name": redactor.redact(metric_name)[:120],
            "value": float(score_val),
            "comment": redactor.redact(str(event.attributes.get("comment") or ""))[:256] or None,
        }
        with self._make_client(cfg) as client:
            with client.stream("POST", "api/public/scores", json=body) as resp:
                if 200 <= resp.status_code < 300:
                    _read_bounded_json(resp)

    def test_connection(self, ctx: AccessContext) -> ConnectionStatus:
        """Verify Langfuse reachability and credentials with SSRF, timeout, and size guards."""
        try:
            _, cfg, err = self._load_config(ctx)
        except Exception as exc:
            redactor = self._build_redactor(ctx)
            return ConnectionStatus(
                connected=False,
                detail=redactor.redact(f"Observability configuration error: {exc}")[:256],
            )
        if err is not None or cfg is None:
            return ConnectionStatus(connected=False, detail=err)

        redactor = self._build_redactor(ctx, (cfg.public_key, cfg.secret_key))
        try:
            with self._make_client(cfg) as client:
                status = self._probe_langfuse(client)
                return ConnectionStatus(
                    connected=status.connected,
                    detail=redactor.redact(status.detail)[:256] if status.detail else None,
                )
        except ValueError as exc:
            return ConnectionStatus(
                connected=False,
                detail=redactor.redact(f"Endpoint rejected by SSRF/response policy: {exc}")[:256],
            )
        except httpx.TimeoutException:
            return ConnectionStatus(
                connected=False, detail="Langfuse connection timed out after 10s"
            )
        except httpx.HTTPError as exc:
            return ConnectionStatus(
                connected=False,
                detail=redactor.redact(f"Langfuse connection failed: {exc}")[:256],
            )
        except Exception as exc:
            return ConnectionStatus(
                connected=False,
                detail=redactor.redact(f"Langfuse probe error: {exc}")[:256],
            )

    def _probe_langfuse(self, client: httpx.Client) -> ConnectionStatus:
        for path in ("api/public/projects", "api/public/traces?limit=1"):
            with client.stream("GET", path) as resp:
                if 300 <= resp.status_code < 400:
                    return ConnectionStatus(
                        connected=False, detail="Langfuse redirect blocked by SSRF policy"
                    )
                if resp.status_code in (401, 403):
                    return ConnectionStatus(
                        connected=False,
                        detail=f"Langfuse authentication failed (HTTP {resp.status_code})",
                    )
                if resp.status_code == 404 and path == "api/public/projects":
                    continue
                if resp.status_code >= 400:
                    return ConnectionStatus(
                        connected=False,
                        detail=f"Langfuse probe returned HTTP {resp.status_code}",
                    )
                _read_bounded_json(resp)
                return ConnectionStatus(connected=True, detail="Langfuse connection verified")
        return ConnectionStatus(connected=False, detail="Langfuse probe endpoint not found")

    def trace_url_for(self, ctx: AccessContext, trace_id: str) -> str | None:
        """Resolve a safe http(s) external Langfuse URL for trace_id, never raising."""
        try:
            settings = self._load_settings(ctx)
        except Exception:
            return None
        if settings.provider != "langfuse" or not settings.enabled:
            return None
        return safe_trace_url(settings.base_url, settings.project_slug, trace_id)

    def fetch_failed_traces(
        self,
        ctx: AccessContext,
        *,
        limit: int = 20,
        since: datetime | None = None,
        tag: str | None = None,
        max_score: Decimal | None = None,
    ) -> tuple[FailedTraceSample, ...]:
        """Fetch bounded, redacted failed traces from Langfuse for DRAFT candidate staging."""
        clamped_limit = max(1, min(int(limit), _MAX_TRACE_LIMIT))
        _, cfg, err = self._load_config(ctx)
        if err is not None or cfg is None:
            raise ServiceError(422, "LANGFUSE_TRACE_IMPORT_DISABLED", err or "Langfuse is disabled")
        if not cfg.enable_trace_import:
            raise ServiceError(
                422,
                "LANGFUSE_TRACE_IMPORT_DISABLED",
                "Langfuse trace import is disabled in workspace observability settings",
            )
        redactor = self._build_redactor(ctx, (cfg.public_key, cfg.secret_key))
        payload = self._fetch_traces_payload(cfg, redactor, clamped_limit, since=since, tag=tag)
        raw_items = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(raw_items, list):
            raise ObservabilityUnavailable("Unexpected Langfuse traces payload shape")
        return self._normalize_failed_traces(
            raw_items,
            cfg=cfg,
            redactor=redactor,
            limit=clamped_limit,
            tag=tag,
            max_score=max_score,
        )

    def _fetch_traces_payload(
        self,
        cfg: _ResolvedLangfuseConfig,
        redactor: Redactor,
        limit: int,
        *,
        since: datetime | None,
        tag: str | None,
    ) -> Any:
        params: dict[str, Any] = {"limit": min(limit * 2, 100)}
        if since is not None:
            dt = since if since.tzinfo is not None else since.replace(tzinfo=timezone.utc)
            params["fromTimestamp"] = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        if tag:
            params["tags"] = tag
        try:
            client = self._make_client(cfg)
        except ValueError as exc:
            raise ServiceError(
                422,
                "DISALLOWED_OBSERVABILITY_ENDPOINT",
                redactor.redact(f"Langfuse endpoint rejected by SSRF policy: {exc}")[:256],
            ) from None
        try:
            with client:
                with client.stream("GET", "api/public/traces", params=params) as resp:
                    if 300 <= resp.status_code < 400:
                        raise ObservabilityUnavailable("Langfuse redirect blocked by SSRF policy")
                    if resp.status_code in (401, 403):
                        raise ObservabilityUnavailable(
                            f"Langfuse authentication failed (HTTP {resp.status_code})"
                        )
                    if resp.status_code >= 400:
                        raise ObservabilityUnavailable(
                            f"Langfuse traces API returned HTTP {resp.status_code}"
                        )
                    return _read_bounded_json(resp)
        except ServiceError:
            raise
        except (_ResponseTooLarge, ValueError) as exc:
            raise ObservabilityUnavailable(redactor.redact(str(exc))[:256]) from None
        except httpx.TimeoutException:
            raise ObservabilityUnavailable("Langfuse request timed out after 10s") from None
        except httpx.HTTPError as exc:
            raise ObservabilityUnavailable(
                redactor.redact(f"Langfuse unreachable: {exc}")[:256]
            ) from None

    def _normalize_failed_traces(
        self,
        raw_items: list[Any],
        *,
        cfg: _ResolvedLangfuseConfig,
        redactor: Redactor,
        limit: int,
        tag: str | None,
        max_score: Decimal | None,
    ) -> tuple[FailedTraceSample, ...]:
        samples: list[FailedTraceSample] = []
        for item in raw_items:
            if len(samples) >= limit:
                break
            if not isinstance(item, Mapping):
                continue
            raw_id = item.get("id")
            if not isinstance(raw_id, str) or not _TRACE_ID_RE.fullmatch(raw_id.strip()):
                continue
            trace_id = raw_id.strip()
            raw_tags = item.get("tags")
            tags = tuple(
                redactor.redact(str(t))[:64]
                for t in (raw_tags if isinstance(raw_tags, list) else ())
                if isinstance(t, str) and t.strip()
            )
            score = _extract_trace_min_score(item)
            if not _trace_matches_failure_filter(
                item, tags=tags, score=score, tag_filter=tag, max_score=max_score
            ):
                continue
            raw_meta = item.get("metadata")
            redacted_meta = _redact_json_value(raw_meta, redactor) if isinstance(raw_meta, dict) else {}
            metadata: JsonObject = redacted_meta if isinstance(redacted_meta, dict) else {}
            raw_name = item.get("name")
            name = redactor.redact(raw_name)[:160] if isinstance(raw_name, str) and raw_name.strip() else None
            samples.append(
                FailedTraceSample(
                    trace_id=trace_id,
                    name=name,
                    input_payload=_redact_json_value(item.get("input"), redactor),
                    output_payload=_redact_json_value(item.get("output"), redactor),
                    trace_url=safe_trace_url(cfg.base_url, cfg.project_slug, trace_id),
                    score=score,
                    tags=tags,
                    timestamp=_parse_iso_datetime(item.get("timestamp")),
                    metadata=metadata,
                )
            )
        return tuple(samples)
