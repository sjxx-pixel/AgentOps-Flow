"""Protocol and typed configuration for opt-in outbound sandboxed coding agents (v1.7 P12-B)."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal, Protocol

from app.adapters.protocols import DiagnosticInput, EgressPolicy, SourceFile
from app.core.context import AccessContext

CodingAgentProviderKind = Literal["codex_cli", "claude_code", "custom_container"]
IsolationMode = Literal["disposable_container", "isolated_subprocess"]
NetworkMode = Literal["none", "restricted"]

FORBIDDEN_HOST_WRAPPERS = frozenset(
    {"codex-dispatch", "codex-dispatch.cmd", "codex-dispatch.ps1", "codex-b", "codex-b.cmd", "codex-a", "codex-a.cmd"}
)


@dataclass(frozen=True)
class CodingAgentConfig:
    """Strictly opt-in configuration for an isolated external coding agent adapter.

    Disabled by default (`enabled=False`) per ADR-0014 so the platform remains 100%
    operable without external coding agents (`LLM-Optional`).
    """

    enabled: bool = False
    provider: CodingAgentProviderKind = "codex_cli"
    isolation_mode: IsolationMode = "disposable_container"
    container_runtime: Literal["docker", "podman"] = "docker"
    container_image: str | None = None
    command: tuple[str, ...] = ()
    timeout_seconds: float = 120.0
    max_output_bytes: int = 128 * 1024
    memory_limit_mb: int = 1024
    cpu_limit: str = "1.0"
    pids_limit: int = 128
    network_mode: NetworkMode = "none"
    allowed_source_roots: tuple[str, ...] | None = None
    sandbox_base_dir: Path | None = None

    def __post_init__(self) -> None:
        if not 1.0 <= self.timeout_seconds <= 600.0:
            raise ValueError("timeout_seconds must be between 1.0 and 600.0")
        if not 1024 <= self.max_output_bytes <= 512 * 1024:
            raise ValueError("max_output_bytes must be between 1024 and 524288")
        if not 128 <= self.memory_limit_mb <= 8192:
            raise ValueError("memory_limit_mb must be between 128 and 8192")
        if not 16 <= self.pids_limit <= 1024:
            raise ValueError("pids_limit must be between 16 and 1024")
        if self.container_runtime not in {"docker", "podman"}:
            raise ValueError("container_runtime must be 'docker' or 'podman'")
        try:
            cpus = Decimal(self.cpu_limit)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("cpu_limit must be a positive decimal string") from exc
        if not cpus.is_finite() or cpus <= 0 or cpus > Decimal("8"):
            raise ValueError("cpu_limit must be > 0 and <= 8")
        if self.command:
            exe_name = Path(self.command[0]).name.casefold()
            if exe_name in FORBIDDEN_HOST_WRAPPERS:
                raise ValueError(
                    "Host personal Codex CLI dispatch wrappers are strictly forbidden"
                )


@dataclass(frozen=True)
class CodingAgentRequest:
    """Bounded remediation input delivered to an isolated coding agent."""

    workspace_id: str
    project_id: str
    source_pipeline_run_id: str
    base_commit_sha: str
    diagnostic: DiagnosticInput = field(repr=False)
    source_files: tuple[SourceFile, ...] = field(repr=False)
    allowed_source_roots: tuple[str, ...] | None = None
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class CodingAgentResult:
    """Validated, redacted remediation patch returned from an isolated coding agent."""

    summary: str = field(repr=False)
    patch_unified_diff: str = field(repr=False)
    patch_sha256: str
    touched_files: tuple[str, ...]
    changed_lines: int
    provider: str
    isolation_mode: str


class CodingAgentAdapter(Protocol):
    """Outbound protocol for delegating bounded patch preparation to an isolated coding CLI."""

    provider: str

    def is_enabled(self) -> bool: ...

    def propose_bounded_patch(
        self,
        ctx: AccessContext,
        request: CodingAgentRequest,
        policy: EgressPolicy,
    ) -> CodingAgentResult: ...
