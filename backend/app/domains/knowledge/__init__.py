"""Knowledge domain: read-only external knowledge sources and immutable snapshots (v1.6-A).

Strict acyclic domain dependencies: audit, workspaces, projects only.
Commits short DB transactions before and after external connector I/O.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from time import monotonic
from typing import Any

from pydantic import SecretBytes
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.protocols import (
    KnowledgeConnector,
    KnowledgeReadBudget,
    SealedSecret,
    SecretProvider,
)
from app.core.context import AccessContext
from app.core.db import immediate_write_transaction, one, scoped
from app.core.errors import ServiceError, forbidden, missing
from app.core.redaction import Redactor
from app.core.security_guards import canonical_digest
from app.domains.audit import append
from app.domains.projects import load_project
from app.models.base import new_id
from app.models.governance import Credential
from app.models.knowledge import KnowledgeSnapshot, KnowledgeSnapshotItem, KnowledgeSource
from app.schemas import knowledge as s

from .authority import (
    compute_limitation_badges,
    compute_snapshot_manifest_digest,
    detect_authority_conflicts,
    validate_eval_knowledge_binding,
    verify_snapshot_integrity,
)

__all__ = [
    "ALLOWED_CREDENTIAL_KINDS",
    "KnowledgeService",
    "compute_limitation_badges",
    "detect_authority_conflicts",
    "validate_eval_knowledge_binding",
    "verify_snapshot_integrity",
]

ALLOWED_CREDENTIAL_KINDS: dict[str, frozenset[str]] = {
    "LOCAL_FILE": frozenset(),
    "HTTP_API": frozenset({"knowledge_http"}),
    "MYSQL_VIEW": frozenset({"knowledge_mysql"}),
    "MILVUS_REST": frozenset({"knowledge_milvus"}),
}

CAPABILITY_SET = frozenset(s.ALL_KNOWLEDGE_CAPABILITIES)
MAX_METADATA_BYTES = 4096


def _require_operator(ctx: AccessContext) -> None:
    if ctx.role not in {"admin", "operator"}:
        raise forbidden()


def _require_admin(ctx: AccessContext) -> None:
    if ctx.role != "admin":
        raise forbidden()


def _ownership_scope(project_id: str | None) -> str:
    return "PROJECT_EXCLUSIVE" if project_id else "WORKSPACE_SHARED"


def _budget_from_json(raw: dict[str, Any] | None) -> KnowledgeReadBudget:
    validated = s.ReadBudgetInput.model_validate(raw or {})
    return KnowledgeReadBudget(
        max_items=validated.max_items,
        max_bytes=validated.max_bytes,
        max_item_bytes=validated.max_item_bytes,
        timeout_seconds=validated.timeout_seconds,
    )


def _expand_secret_fragments(raw: str) -> list[str]:
    """Expand compound JSON or user:password secrets so individual values are always redacted."""
    values: list[str] = []
    cleaned = raw.strip()
    if cleaned:
        values.append(cleaned)
    if cleaned.startswith("{") and cleaned.endswith("}"):
        try:
            parsed = json.loads(cleaned)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            for v in parsed.values():
                if isinstance(v, str) and len(v) >= 4:
                    values.append(v)
            return values
    _, sep, rhs = cleaned.partition(":")
    if sep and len(rhs) >= 4:
        values.append(rhs)
    return values


def _effective_capabilities(
    connector: KnowledgeConnector | None,
    source: KnowledgeSource,
) -> list[str]:
    adapter_caps = (
        frozenset(connector.supported_capabilities)
        if connector is not None
        else frozenset()
    )
    # Fail closed: explicitly empty enabled_capabilities_json=[] grants ZERO capabilities (F-11).
    if source.enabled_capabilities_json is None:
        source_caps = adapter_caps
    else:
        source_caps = frozenset(source.enabled_capabilities_json)
    effective = adapter_caps & source_caps & CAPABILITY_SET
    if source.status != "ACTIVE":
        effective = frozenset()
    return [c for c in s.ALL_KNOWLEDGE_CAPABILITIES if c in effective]


def _source_view(
    source: KnowledgeSource, connector: KnowledgeConnector | None
) -> s.KnowledgeSourceView:
    return s.KnowledgeSourceView(
        id=source.id,
        created_at=source.created_at,
        workspace_id=source.workspace_id,
        project_id=source.project_id,
        ownership_scope="PROJECT_EXCLUSIVE" if source.project_id else "WORKSPACE_SHARED",
        version_no=source.version_no,
        name=source.name,
        connector_kind=source.connector_kind,  # type: ignore[arg-type]
        authority_tier=source.authority_tier,  # type: ignore[arg-type]
        sensitivity_level=source.sensitivity_level,  # type: ignore[arg-type]
        allow_external_llm=source.allow_external_llm,
        credential_id=source.credential_id,
        config_json=dict(source.config_json or {}),
        enabled_capabilities_json=list(source.enabled_capabilities_json or []),
        effective_capabilities=_effective_capabilities(connector, source),
        read_budget_json=dict(source.read_budget_json or {}),
        status=source.status,  # type: ignore[arg-type]
    )


def _snapshot_view(snapshot: KnowledgeSnapshot) -> s.KnowledgeSnapshotView:
    return s.KnowledgeSnapshotView(
        id=snapshot.id,
        created_at=snapshot.created_at,
        workspace_id=snapshot.workspace_id,
        source_id=snapshot.source_id,
        project_id=snapshot.project_id,
        ownership_scope="PROJECT_EXCLUSIVE" if snapshot.project_id else "WORKSPACE_SHARED",
        connector_kind=snapshot.connector_kind,  # type: ignore[arg-type]
        authority_tier=snapshot.authority_tier,  # type: ignore[arg-type]
        sensitivity_level=snapshot.sensitivity_level,  # type: ignore[arg-type]
        allow_external_llm=snapshot.allow_external_llm,
        version_strength=snapshot.version_strength,  # type: ignore[arg-type]
        coverage_status=snapshot.coverage_status,  # type: ignore[arg-type]
        observed_total_items=snapshot.observed_total_items,
        captured_item_count=snapshot.captured_item_count,
        captured_bytes=snapshot.captured_bytes,
        truncated=snapshot.truncated,
        source_version_label=snapshot.source_version_label,
        retrieval_config_json=dict(snapshot.retrieval_config_json or {}),
        retrieval_config_sha256=snapshot.retrieval_config_sha256,
        content_sha256=snapshot.content_sha256,
        limitation_badges_json=list(snapshot.limitation_badges_json or []),
        provenance_json=dict(snapshot.provenance_json or {}),
    )


def _sanitize_meta(value: Any, redactor: Redactor) -> Any:
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, dict):
        return {
            redactor.redact(str(k)): _sanitize_meta(v, redactor)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_meta(v, redactor) for v in value]
    return value


def _bound_metadata(meta: dict[str, Any], redactor: Redactor) -> tuple[dict[str, Any], int, bool]:
    sanitized = _sanitize_meta(meta, redactor)
    if not isinstance(sanitized, dict):
        return {}, 2, False
    encoded = json.dumps(sanitized, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(encoded) <= MAX_METADATA_BYTES:
        return sanitized, len(encoded), False
    bounded: dict[str, Any] = {}
    for k, v in sanitized.items():
        if k == "_metadata_truncated":
            continue
        candidate = {**bounded, k: v, "_metadata_truncated": True}
        if len(json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode("utf-8")) > MAX_METADATA_BYTES:
            continue
        bounded[k] = v
    bounded["_metadata_truncated"] = True
    final_len = len(json.dumps(bounded, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return bounded, final_len, True


class KnowledgeService:
    """Deep domain service for read-only knowledge sources and immutable snapshots."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        connectors: dict[str, KnowledgeConnector],
        secrets: SecretProvider | None = None,
        redactor_factory: Callable[[AccessContext], Redactor] | None = None,
    ):
        self.sessions = sessions
        self.connectors = connectors
        self.secrets = secrets
        self.redactor_factory = redactor_factory

    def _connector(self, kind: str) -> KnowledgeConnector:
        connector = self.connectors.get(kind)
        if connector is None:
            raise ServiceError(
                422,
                "UNSUPPORTED_KNOWLEDGE_CONNECTOR",
                f"Knowledge connector '{kind}' is not configured",
            )
        return connector

    def _validate_credential(
        self,
        db: Session,
        ctx: AccessContext,
        connector_kind: str,
        credential_id: str | None,
    ) -> Credential | None:
        allowed_kinds = ALLOWED_CREDENTIAL_KINDS[connector_kind]
        if credential_id is None:
            if connector_kind == "MYSQL_VIEW":
                raise ServiceError(
                    422,
                    "CREDENTIAL_REQUIRED",
                    "MYSQL_VIEW sources require a dedicated read-only knowledge_mysql credential",
                )
            return None
        if not allowed_kinds:
            raise ServiceError(
                422,
                "INVALID_CREDENTIAL_KIND",
                f"{connector_kind} sources cannot bind external credentials",
            )
        cred = db.scalar(
            scoped(ctx, Credential).where(Credential.id == credential_id)
        )
        if cred is None:
            raise missing()
        if cred.kind.lower() not in allowed_kinds:
            raise ServiceError(
                422,
                "INVALID_CREDENTIAL_KIND",
                f"Credential kind '{cred.kind}' is not allowed for {connector_kind}; expected one of {sorted(allowed_kinds)}",
            )
        return cred

    def _open_secret(
        self, db: Session, ctx: AccessContext, credential_id: str | None
    ) -> tuple[SecretBytes | None, list[str]]:
        if credential_id is None:
            return None, []
        if self.secrets is None:
            raise ServiceError(
                500, "SECRET_PROVIDER_UNAVAILABLE", "Secret provider unavailable"
            )
        cred = db.scalar(
            scoped(ctx, Credential).where(Credential.id == credential_id)
        )
        if cred is None:
            raise missing()
        opened = self.secrets.open(
            ctx, cred.id, SealedSecret(cred.ciphertext, cred.key_version)
        )
        raw = opened.get_secret_value().decode("utf-8", errors="ignore")
        return opened, _expand_secret_fragments(raw)

    def _build_redactor(
        self, ctx: AccessContext, extra_fragments: list[str] | None = None
    ) -> Redactor:
        """Build workspace-wide redactor (active + retired secrets) merged with active credential fragments."""
        frags = list(extra_fragments or ())
        if self.redactor_factory is not None:
            ws_redactor = self.redactor_factory(ctx)
            if not frags:
                return ws_redactor
            return Redactor([*ws_redactor.secrets, *frags])
        return Redactor(frags)

    def _assert_project_active(
        self, db: Session, ctx: AccessContext, project_id: str | None
    ) -> None:
        if project_id is None:
            return
        project = load_project(db, ctx, project_id)
        if project.status != "ACTIVE":
            raise ServiceError(
                409,
                "PROJECT_ARCHIVED",
                "Archived projects are read-only and cannot modify or capture knowledge resources",
            )

    def _require_capability(
        self,
        connector: KnowledgeConnector,
        source: KnowledgeSource,
        requested: str,
    ) -> list[str]:
        effective = _effective_capabilities(connector, source)
        if requested not in effective:
            raise ServiceError(
                422,
                "UNSUPPORTED_KNOWLEDGE_OPERATION",
                f"Operation '{requested}' is not enabled or supported for knowledge source '{source.name}'",
            )
        return effective

    def list_sources(
        self,
        ctx: AccessContext,
        *,
        project_id: str | None = None,
        include_shared: bool = True,
    ) -> list[s.KnowledgeSourceView]:
        with self.sessions() as db:
            query = scoped(ctx, KnowledgeSource)
            if project_id is not None:
                load_project(db, ctx, project_id)
                if include_shared:
                    query = query.where(
                        or_(
                            KnowledgeSource.project_id == project_id,
                            KnowledgeSource.project_id.is_(None),
                        )
                    )
                else:
                    query = query.where(KnowledgeSource.project_id == project_id)
            rows = list(
                db.scalars(
                    query.order_by(
                        KnowledgeSource.created_at.desc(), KnowledgeSource.id.desc()
                    )
                )
            )
            return [_source_view(r, self.connectors.get(r.connector_kind)) for r in rows]

    def get_source(
        self, ctx: AccessContext, source_id: str
    ) -> s.KnowledgeSourceView:
        with self.sessions() as db:
            row = one(
                db, scoped(ctx, KnowledgeSource).where(KnowledgeSource.id == source_id)
            )
            return _source_view(row, self.connectors.get(row.connector_kind))

    def create_source(
        self, ctx: AccessContext, data: s.KnowledgeSourceCreate
    ) -> s.KnowledgeSourceView:
        _require_operator(ctx)
        # Credential-bearing destinations require admin authorization (F-06).
        if data.credential_id is not None:
            _require_admin(ctx)
        connector = self._connector(data.connector_kind)
        try:
            validated_config = s.validate_connector_config(
                data.connector_kind, data.config_json
            )
        except ValueError as exc:
            redactor = self._build_redactor(ctx)
            raise ServiceError(422, "VALIDATION_ERROR", redactor.redact(str(exc))) from None

        enabled_caps = (
            list(dict.fromkeys(data.enabled_capabilities))
            if data.enabled_capabilities is not None
            else [
                c
                for c in s.ALL_KNOWLEDGE_CAPABILITIES
                if c in connector.supported_capabilities
            ]
        )
        unsupported = [c for c in enabled_caps if c not in connector.supported_capabilities]
        if unsupported:
            raise ServiceError(
                422,
                "UNSUPPORTED_KNOWLEDGE_OPERATION",
                f"Connector {data.connector_kind} does not support capabilities: {', '.join(unsupported)}",
            )

        project_id = str(data.project_id) if data.project_id else None
        credential_id = str(data.credential_id) if data.credential_id else None

        with self.sessions() as db, immediate_write_transaction(db):
            self._assert_project_active(db, ctx, project_id)
            self._validate_credential(db, ctx, data.connector_kind, credential_id)

            source = KnowledgeSource(
                id=new_id(),
                workspace_id=ctx.workspace_id,
                project_id=project_id,
                name=data.name.strip(),
                connector_kind=data.connector_kind,
                authority_tier=data.authority_tier,
                sensitivity_level=data.sensitivity_level,
                allow_external_llm=data.allow_external_llm,
                credential_id=credential_id,
                config_json=validated_config,
                enabled_capabilities_json=enabled_caps,
                read_budget_json=data.read_budget.model_dump(mode="json"),
                status="ACTIVE",
            )
            db.add(source)
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                raise ServiceError(
                    409,
                    "CONFLICT",
                    "A knowledge source with this name already exists in this scope",
                ) from None

            append(
                db,
                ctx,
                "knowledge.source.create",
                "knowledge_source",
                source.id,
                details={
                    "name": source.name,
                    "ownership_scope": _ownership_scope(source.project_id),
                    "project_id": source.project_id,
                    "connector_kind": source.connector_kind,
                    "authority_tier": source.authority_tier,
                    "allow_external_llm": source.allow_external_llm,
                    "allow_local_or_private_network": bool(
                        validated_config.get("allow_local_or_private_network", False)
                    ),
                },
            )
            db.commit()
            db.refresh(source)
            return _source_view(source, connector)

    def _apply_source_updates(
        self,
        db: Session,
        ctx: AccessContext,
        source: KnowledgeSource,
        connector: KnowledgeConnector,
        data: s.KnowledgeSourceUpdate,
    ) -> None:
        for field in (
            "authority_tier",
            "sensitivity_level",
            "allow_external_llm",
            "status",
        ):
            val = getattr(data, field)
            if val is not None:
                setattr(source, field, val)
        if data.name is not None:
            source.name = data.name.strip()
        if data.clear_credential:
            self._validate_credential(db, ctx, source.connector_kind, None)
            source.credential_id = None
        elif data.credential_id is not None:
            cred_id = str(data.credential_id)
            self._validate_credential(db, ctx, source.connector_kind, cred_id)
            source.credential_id = cred_id
        if data.config_json is not None:
            try:
                source.config_json = s.validate_connector_config(
                    source.connector_kind, data.config_json  # type: ignore[arg-type]
                )
            except ValueError as exc:
                redactor = self._build_redactor(ctx)
                raise ServiceError(422, "VALIDATION_ERROR", redactor.redact(str(exc))) from None
        if data.enabled_capabilities is not None:
            caps = list(dict.fromkeys(data.enabled_capabilities))
            unsupported = [c for c in caps if c not in connector.supported_capabilities]
            if unsupported:
                raise ServiceError(
                    422,
                    "UNSUPPORTED_KNOWLEDGE_OPERATION",
                    f"Connector {source.connector_kind} does not support capabilities: {', '.join(unsupported)}",
                )
            source.enabled_capabilities_json = [str(c) for c in caps]
        if data.read_budget is not None:
            source.read_budget_json = data.read_budget.model_dump(mode="json")

    def update_source(
        self, ctx: AccessContext, source_id: str, data: s.KnowledgeSourceUpdate
    ) -> s.KnowledgeSourceView:
        _require_operator(ctx)
        with self.sessions() as db, immediate_write_transaction(db):
            source = one(
                db,
                scoped(ctx, KnowledgeSource)
                .where(KnowledgeSource.id == source_id)
                .with_for_update(),
            )
            if source.version_no != data.version_no:
                raise ServiceError(
                    409, "STALE_VERSION", "Knowledge source was modified concurrently"
                )
            self._assert_project_active(db, ctx, source.project_id)
            connector = self._connector(source.connector_kind)

            # Destination or credential changes on credential-bearing sources require admin (F-06).
            will_have_cred = (
                (not data.clear_credential and source.credential_id is not None)
                or data.credential_id is not None
            )
            if (
                data.credential_id is not None
                or data.clear_credential
                or (will_have_cred and data.config_json is not None)
            ):
                _require_admin(ctx)

            self._apply_source_updates(db, ctx, source, connector, data)

            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                raise ServiceError(
                    409,
                    "CONFLICT",
                    "A knowledge source with this name already exists in this scope",
                ) from None

            append(
                db,
                ctx,
                "knowledge.source.update",
                "knowledge_source",
                source.id,
                details={
                    "name": source.name,
                    "status": source.status,
                    "authority_tier": source.authority_tier,
                    "allow_external_llm": source.allow_external_llm,
                },
            )
            db.commit()
            db.refresh(source)
            return _source_view(source, connector)

    def delete_source(self, ctx: AccessContext, source_id: str) -> dict[str, Any]:
        _require_operator(ctx)
        with self.sessions() as db, immediate_write_transaction(db):
            source = one(
                db,
                scoped(ctx, KnowledgeSource)
                .where(KnowledgeSource.id == source_id)
                .with_for_update(),
            )
            self._assert_project_active(db, ctx, source.project_id)
            snap_count = db.scalar(
                select(KnowledgeSnapshot.id)
                .where(
                    KnowledgeSnapshot.workspace_id == ctx.workspace_id,
                    KnowledgeSnapshot.source_id == source.id,
                )
                .limit(1)
            )
            if snap_count is not None:
                raise ServiceError(
                    409,
                    "KNOWLEDGE_SOURCE_HAS_SNAPSHOTS",
                    "Cannot delete a knowledge source that has immutable snapshots; disable it instead or delete the owning project",
                )
            source_name = source.name
            db.delete(source)
            append(
                db,
                ctx,
                "knowledge.source.delete",
                "knowledge_source",
                source_id,
                details={"name": source_name},
            )
            db.commit()
            return {"deleted": True, "source_id": source_id}

    def test_connection(
        self, ctx: AccessContext, source_id: str
    ) -> s.KnowledgeConnectionTestView:
        _require_operator(ctx)
        with self.sessions() as db:
            source = one(
                db, scoped(ctx, KnowledgeSource).where(KnowledgeSource.id == source_id)
            )
            connector = self._connector(source.connector_kind)
            self._require_capability(connector, source, "TEST_CONNECTION")
            config = dict(source.config_json or {})
            if source.project_id is not None:
                config["_project_id"] = source.project_id
            budget = _budget_from_json(source.read_budget_json)
            secret, redact_vals = self._open_secret(db, ctx, source.credential_id)

        redactor = self._build_redactor(ctx, redact_vals)
        try:
            result = connector.test_connection(ctx, config, secret, budget)
        except ServiceError as exc:
            raise ServiceError(
                exc.status,
                exc.code,
                redactor.redact(str(exc)),
                details=_sanitize_meta(exc.details, redactor) if exc.details else None,
            ) from None

        safe_detail = redactor.redact(result.detail) if result.detail else None
        safe_label = (
            redactor.redact(result.source_version_label)[:255]
            if result.source_version_label
            else None
        )
        safe_prov = _sanitize_meta(dict(result.provenance), redactor)

        with self.sessions() as db, immediate_write_transaction(db):
            append(
                db,
                ctx,
                "knowledge.source.test_connection",
                "knowledge_source",
                source_id,
                details={"ok": result.ok, "version_strength": result.version_strength},
            )
            db.commit()

        return s.KnowledgeConnectionTestView(
            source_id=source_id,
            ok=result.ok,
            version_strength=result.version_strength,
            source_version_label=safe_label,
            observed_total_items=result.observed_total_items,
            detail=safe_detail,
            provenance_json=safe_prov,
        )

    def _normalize_items(
        self,
        raw_items: tuple[Any, ...],
        *,
        budget: KnowledgeReadBudget,
        redactor: Redactor,
        initial_truncated: bool,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        normalized: list[dict[str, Any]] = []
        total_bytes = 0
        truncated = initial_truncated
        for raw_item in raw_items:
            if len(normalized) >= budget.max_items:
                truncated = True
                break
            text = redactor.redact(raw_item.content_text)
            encoded = text.encode("utf-8")
            if len(encoded) > budget.max_item_bytes:
                encoded = encoded[: budget.max_item_bytes]
                text = encoded.decode("utf-8", errors="ignore")
                truncated = True
            safe_meta, meta_bytes, meta_trunc = _bound_metadata(
                dict(raw_item.metadata), redactor
            )
            if meta_trunc:
                truncated = True
            content_bytes = len(text.encode("utf-8"))
            if total_bytes + content_bytes + meta_bytes > budget.max_bytes:
                truncated = True
                break
            total_bytes += content_bytes + meta_bytes
            item_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            safe_ext_id = redactor.redact(str(raw_item.external_id))[:255]
            safe_locator = redactor.redact(raw_item.locator)[:512]
            safe_title = (
                redactor.redact(raw_item.title)[:255] if raw_item.title else None
            )
            normalized.append(
                {
                    "external_id": safe_ext_id,
                    "title": safe_title,
                    "locator": safe_locator,
                    "content_text": text,
                    "content_sha256": item_sha,
                    "byte_size": content_bytes,
                    "metadata_json": safe_meta,
                }
            )
        return normalized, total_bytes, truncated

    def capture_snapshot(
        self,
        ctx: AccessContext,
        source_id: str,
        data: s.KnowledgeSnapshotCaptureRequest,
    ) -> s.KnowledgeSnapshotDetailView:
        _require_operator(ctx)
        requested_project_id = str(data.project_id) if data.project_id else None

        # Step 1: Read & freeze source authorization state in short tx before external I/O.
        with self.sessions() as db:
            source = one(
                db, scoped(ctx, KnowledgeSource).where(KnowledgeSource.id == source_id)
            )
            if source.project_id is not None:
                if requested_project_id and requested_project_id != source.project_id:
                    raise ServiceError(
                        422,
                        "KNOWLEDGE_SCOPE_MISMATCH",
                        "Project-exclusive knowledge source cannot capture snapshots for another project",
                    )
                target_project_id = source.project_id
            else:
                target_project_id = requested_project_id

            self._assert_project_active(db, ctx, target_project_id)
            connector = self._connector(source.connector_kind)
            effective_caps = self._require_capability(connector, source, "READ_ITEMS")
            if data.query or data.filters:
                self._require_capability(connector, source, "SEARCH")
            if data.item_ids:
                self._require_capability(connector, source, "RESOLVE_IDS")

            config = dict(source.config_json or {})
            if source.project_id is not None:
                config["_project_id"] = source.project_id
            budget = _budget_from_json(source.read_budget_json)
            if data.limit is not None:
                budget = KnowledgeReadBudget(
                    max_items=min(budget.max_items, data.limit),
                    max_bytes=budget.max_bytes,
                    max_item_bytes=budget.max_item_bytes,
                    timeout_seconds=budget.timeout_seconds,
                )
            frozen = {
                "source_id": source.id,
                "source_version_no": source.version_no,
                "source_name": source.name,
                "connector_kind": source.connector_kind,
                "authority_tier": source.authority_tier,
                "sensitivity_level": source.sensitivity_level,
                "allow_external_llm": source.allow_external_llm,
                "target_project_id": target_project_id,
                "effective_capabilities": effective_caps,
            }
            secret, redact_vals = self._open_secret(db, ctx, source.credential_id)

        retrieval_config: dict[str, Any] = {
            "query": data.query,
            "item_ids": sorted(dict.fromkeys(data.item_ids)) if data.item_ids else None,
            "path": data.path,
            "filters": dict(sorted(data.filters.items())) if data.filters else None,
            "limit": budget.max_items,
            "offset": data.offset,
        }
        redactor = self._build_redactor(ctx, redact_vals)
        persisted_retrieval_config = _sanitize_meta(retrieval_config, redactor)
        retrieval_config_sha256 = canonical_digest(persisted_retrieval_config)

        # Pass project ownership into ephemeral connector config for hostd command lifecycle (F-13).
        connector_config = dict(config)
        if frozen["target_project_id"] is not None:
            connector_config["_project_id"] = frozen["target_project_id"]

        # Step 2: Execute external read-only connector outside DB transaction.
        started = monotonic()
        try:
            read_result = connector.read_snapshot(
                ctx, connector_config, secret, retrieval_config, budget
            )
        except ServiceError as exc:
            raise ServiceError(
                exc.status,
                exc.code,
                redactor.redact(str(exc)),
                details=_sanitize_meta(exc.details, redactor) if exc.details else None,
            ) from None
        elapsed_ms = int((monotonic() - started) * 1000)

        # Step 3: Redact all outputs, enforce cumulative budgets, compute canonical digests.
        normalized_items, total_bytes, truncated = self._normalize_items(
            read_result.items,
            budget=budget,
            redactor=redactor,
            initial_truncated=bool(read_result.truncated),
        )
        coverage_status = read_result.coverage_status
        if truncated and coverage_status == "COMPLETE":
            coverage_status = "SAMPLED"

        content_sha256 = compute_snapshot_manifest_digest(
            normalized_items,
            authority_tier=frozen["authority_tier"],
            sensitivity_level=frozen["sensitivity_level"],
            allow_external_llm=bool(frozen["allow_external_llm"]),
        )
        safe_version_label = (
            redactor.redact(read_result.source_version_label)[:255]
            if read_result.source_version_label
            else None
        )
        badges = compute_limitation_badges(
            authority_tier=frozen["authority_tier"],
            version_strength=read_result.version_strength,
            coverage_status=coverage_status,
            truncated=truncated,
            allow_external_llm=frozen["allow_external_llm"],
        )
        provenance = _sanitize_meta(
            {
                **dict(read_result.provenance),
                "source_origin": (
                    "SUT_DERIVED"
                    if frozen["authority_tier"] == "T5"
                    else str(read_result.provenance.get("source_origin") or "EXTERNAL_KNOWLEDGE")
                ),
                "source_name": frozen["source_name"],
                "source_version_no": frozen["source_version_no"],
                "effective_capabilities": frozen["effective_capabilities"],
                "elapsed_ms": elapsed_ms,
                "budget": {
                    "max_items": budget.max_items,
                    "max_bytes": budget.max_bytes,
                    "max_item_bytes": budget.max_item_bytes,
                },
            },
            redactor,
        )

        # Step 4: Lock source, reject concurrent updates (F-12), and persist atomically.
        with self.sessions() as db, immediate_write_transaction(db):
            live_source = one(
                db,
                scoped(ctx, KnowledgeSource)
                .where(KnowledgeSource.id == source_id)
                .with_for_update(),
            )
            if live_source.status != "ACTIVE":
                raise ServiceError(
                    409, "KNOWLEDGE_SOURCE_DISABLED", "Knowledge source was disabled"
                )
            if live_source.version_no != frozen["source_version_no"]:
                raise ServiceError(
                    409,
                    "STALE_VERSION",
                    "Knowledge source authorization or configuration changed during snapshot capture; retry capture",
                )
            self._assert_project_active(db, ctx, frozen["target_project_id"])

            snapshot = KnowledgeSnapshot(
                id=new_id(),
                workspace_id=ctx.workspace_id,
                source_id=live_source.id,
                project_id=frozen["target_project_id"],
                connector_kind=frozen["connector_kind"],
                authority_tier=frozen["authority_tier"],
                sensitivity_level=frozen["sensitivity_level"],
                allow_external_llm=frozen["allow_external_llm"],
                version_strength=read_result.version_strength,
                coverage_status=coverage_status,
                observed_total_items=read_result.observed_total_items,
                captured_item_count=len(normalized_items),
                captured_bytes=total_bytes,
                truncated=truncated,
                source_version_label=safe_version_label,
                retrieval_config_json=persisted_retrieval_config,
                retrieval_config_sha256=retrieval_config_sha256,
                content_sha256=content_sha256,
                limitation_badges_json=badges,
                provenance_json=provenance,
            )
            db.add(snapshot)
            db.flush()

            item_rows: list[KnowledgeSnapshotItem] = []
            for idx, it in enumerate(normalized_items):
                row = KnowledgeSnapshotItem(
                    id=new_id(),
                    workspace_id=ctx.workspace_id,
                    snapshot_id=snapshot.id,
                    item_index=idx,
                    external_id=it["external_id"],
                    title=it["title"],
                    locator=it["locator"],
                    content_text=it["content_text"],
                    content_sha256=it["content_sha256"],
                    byte_size=it["byte_size"],
                    metadata_json=it["metadata_json"],
                )
                db.add(row)
                item_rows.append(row)

            append(
                db,
                ctx,
                "knowledge.snapshot.capture",
                "knowledge_snapshot",
                snapshot.id,
                details={
                    "source_id": live_source.id,
                    "source_version_no": frozen["source_version_no"],
                    "project_id": snapshot.project_id,
                    "authority_tier": snapshot.authority_tier,
                    "coverage_status": snapshot.coverage_status,
                    "captured_item_count": snapshot.captured_item_count,
                    "truncated": snapshot.truncated,
                    "content_sha256": snapshot.content_sha256,
                },
            )
            db.commit()
            db.refresh(snapshot)
            for r in item_rows:
                db.refresh(r)
            return s.KnowledgeSnapshotDetailView(
                **_snapshot_view(snapshot).model_dump(),
                items=[s.KnowledgeSnapshotItemView.model_validate(r) for r in item_rows],
            )

    def list_snapshots(
        self,
        ctx: AccessContext,
        *,
        source_id: str | None = None,
        project_id: str | None = None,
        include_shared: bool = True,
    ) -> list[s.KnowledgeSnapshotView]:
        with self.sessions() as db:
            query = scoped(ctx, KnowledgeSnapshot)
            if source_id is not None:
                query = query.where(KnowledgeSnapshot.source_id == source_id)
            if project_id is not None:
                load_project(db, ctx, project_id)
                if include_shared:
                    query = query.where(
                        or_(
                            KnowledgeSnapshot.project_id == project_id,
                            KnowledgeSnapshot.project_id.is_(None),
                        )
                    )
                else:
                    query = query.where(KnowledgeSnapshot.project_id == project_id)
            rows = list(
                db.scalars(
                    query.order_by(
                        KnowledgeSnapshot.created_at.desc(), KnowledgeSnapshot.id.desc()
                    )
                )
            )
            return [_snapshot_view(r) for r in rows]

    def get_snapshot(
        self, ctx: AccessContext, snapshot_id: str
    ) -> s.KnowledgeSnapshotDetailView:
        with self.sessions() as db:
            snapshot = one(
                db,
                scoped(ctx, KnowledgeSnapshot).where(KnowledgeSnapshot.id == snapshot_id),
            )
            items = list(
                db.scalars(
                    scoped(ctx, KnowledgeSnapshotItem)
                    .where(KnowledgeSnapshotItem.snapshot_id == snapshot.id)
                    .order_by(KnowledgeSnapshotItem.item_index.asc())
                )
            )
            return s.KnowledgeSnapshotDetailView(
                **_snapshot_view(snapshot).model_dump(),
                items=[s.KnowledgeSnapshotItemView.model_validate(r) for r in items],
            )

    def check_authority_conflict(
        self, ctx: AccessContext, data: s.AuthorityConflictCheckRequest
    ) -> s.AuthorityConflictReportView:
        with self.sessions() as db:
            ref_snap = verify_snapshot_integrity(db, ctx, str(data.reference_snapshot_id))
            cmp_snap = verify_snapshot_integrity(db, ctx, str(data.comparison_snapshot_id))
            ref_items = list(
                db.scalars(
                    scoped(ctx, KnowledgeSnapshotItem)
                    .where(KnowledgeSnapshotItem.snapshot_id == ref_snap.id)
                    .order_by(KnowledgeSnapshotItem.item_index.asc())
                )
            )
            cmp_items = list(
                db.scalars(
                    scoped(ctx, KnowledgeSnapshotItem)
                    .where(KnowledgeSnapshotItem.snapshot_id == cmp_snap.id)
                    .order_by(KnowledgeSnapshotItem.item_index.asc())
                )
            )
            report = detect_authority_conflicts(ref_snap, ref_items, cmp_snap, cmp_items)
            return s.AuthorityConflictReportView.model_validate(report)
