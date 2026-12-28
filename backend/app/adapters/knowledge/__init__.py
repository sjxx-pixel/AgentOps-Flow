"""Knowledge connector registry factory (v1.6-A)."""

from __future__ import annotations

from pathlib import Path

from app.adapters.protocols import KnowledgeConnector

from .http_api import HttpApiKnowledgeConnector
from .local_files import HostCompanionFileReader, LocalFileKnowledgeConnector
from .milvus_rest import MilvusRestKnowledgeConnector
from .mysql_view import MysqlViewKnowledgeConnector


def build_knowledge_connectors(
    control_plane_roots: tuple[Path, ...],
    *,
    shared_control_plane_roots: tuple[Path, ...] = (),
    host_companion_reader: HostCompanionFileReader | None = None,
) -> dict[str, KnowledgeConnector]:
    connectors: list[KnowledgeConnector] = [
        LocalFileKnowledgeConnector(
            control_plane_roots,
            shared_control_plane_roots=shared_control_plane_roots,
            host_companion_reader=host_companion_reader,
        ),
        HttpApiKnowledgeConnector(),
        MysqlViewKnowledgeConnector(),
        MilvusRestKnowledgeConnector(),
    ]
    return {c.kind: c for c in connectors}
