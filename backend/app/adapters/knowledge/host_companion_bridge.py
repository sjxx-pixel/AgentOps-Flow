"""Composition-root bridge for HOST_COMPANION_ROOT local knowledge reads via v1.5 aof-hostd."""

from __future__ import annotations

from time import monotonic, sleep
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.adapters.protocols import KnowledgeReadBudget
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.domains.local_workspace import LocalWorkspace
from app.models.local_workspace import DevelopmentHostCommand
from app.schemas import local_workspace as lw_schemas


def make_host_companion_file_reader(sessions: sessionmaker[Session]):
    """Build a HostCompanionFileReader callback using v1.5 LocalWorkspace command dispatch."""

    def _read(
        ctx: AccessContext,
        config: dict[str, Any],
        retrieval_config: dict[str, Any],
        budget: KnowledgeReadBudget,
        test_only: bool,
    ) -> dict[str, Any]:
        host_id = str(config.get("host_id") or "")
        root_id = str(config.get("authorized_root_id") or "")
        base_rel = str(config.get("relative_path") or ".")
        req_path = retrieval_config.get("path")
        if req_path and base_rel != ".":
            extra = str(req_path).strip("/")
            rel = f"{base_rel.strip('/')}/{extra}" if extra and extra != "." else base_rel
        elif req_path:
            rel = str(req_path)
        else:
            rel = base_rel

        with sessions() as db:
            cmd = LocalWorkspace(db).queue_knowledge_read(
                ctx,
                host_id=host_id,
                root_id=root_id,
                relative_path=rel,
                allowed_extensions=[
                    str(e) for e in (config.get("allowed_extensions") or [".md", ".txt"])
                ],
                max_depth=int(config.get("max_depth", 3)),
                query=retrieval_config.get("query"),
                item_ids=retrieval_config.get("item_ids"),
                offset=int(retrieval_config.get("offset") or 0),
                max_items=budget.max_items,
                max_bytes=budget.max_bytes,
                max_item_bytes=budget.max_item_bytes,
                test_only=test_only,
                project_id=str(config["_project_id"]) if config.get("_project_id") else None,
            )

        deadline = monotonic() + budget.timeout_seconds
        current = cmd
        while current.status in {"PENDING", "CLAIMED"} and monotonic() < deadline:
            sleep(0.15)
            with sessions() as db:
                row = LocalWorkspace(db).get(ctx, DevelopmentHostCommand, current.id)
                current = lw_schemas.HostCommandView.model_validate(row)

        if current.status != "SUCCEEDED":
            reason = (
                "timed_out"
                if current.status in {"PENDING", "CLAIMED"}
                else (current.error_code or current.status.lower())
            )
            with sessions() as db:
                LocalWorkspace(db).scrub_knowledge_read_command(
                    ctx, command_id=current.id, reason=reason
                )
            raise ServiceError(
                502,
                current.error_code or "HOST_COMPANION_READ_FAILED",
                f"Host Companion knowledge read did not succeed (status={current.status})",
            )

        # Re-verify root/host authorization and scrub retained result_json atomically (F-13).
        with sessions() as db:
            return LocalWorkspace(db).consume_knowledge_read_result(
                ctx, command_id=current.id, host_id=host_id, root_id=root_id
            )

    return _read
