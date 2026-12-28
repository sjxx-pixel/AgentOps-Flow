"""Disposable isolated subprocess/container adapter for Codex CLI and Claude Code (v1.7 P12-B)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.adapters.protocols import (
    PATCH_DIFF_CONTRACT,
    DiagnosticInput,
    EgressPolicy,
    PatchProposalInput,
    PatchProposalOutput,
    SourceFile,
)
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.core.security_guards import jail_path
from app.domains.remediations.patch_guard import (
    MAX_PATCH_BYTES,
    MAX_PATCH_FILES,
    is_protected_asset_path,
    resolve_allowed_source_roots,
    validate_source_path,
    validate_unified_diff,
)

from .protocol import (
    FORBIDDEN_HOST_WRAPPERS,
    CodingAgentConfig,
    CodingAgentProviderKind,
    CodingAgentRequest,
    CodingAgentResult,
    IsolationMode,
)

FORBIDDEN_ENV_KEYS = frozenset(
    {
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITEE_TOKEN",
        "DOCKER_HOST",
        "DOCKER_CERT_PATH",
        "DOCKER_TLS_VERIFY",
        "KUBECONFIG",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "AGENTOPSFLOW_MASTER_KEY",
        "JWT_SECRET_KEY",
        "DATABASE_URL",
        "AOF_SIGNING_KEY",
        "AOF_VERIFIER_PRIVATE_KEY",
        "GIT_ASKPASS",
        "GIT_CONFIG_GLOBAL",
        "NPM_TOKEN",
        "PYPI_TOKEN",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    }
)
FORBIDDEN_ENV_PREFIXES = (
    "CODEX_",
    "CLAUDE_",
    "OPENAI_",
    "ANTHROPIC_",
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_APPLICATION_",
    "JENKINS_",
    "DOCKER_",
    "KUBE_",
    "AOF_CD_",
    "AOF_DEPLOY_",
    "AOF_SIGNING_",
    "AOF_VERIFIER_",
    "AOF_MASTER_",
)
FORBIDDEN_HOST_PATH_MARKERS = (
    "docker.sock",
    "docker_engine",
    ".codex",
    ".claude",
    ".ssh",
    ".aws",
    ".kube",
    ".gnupg",
    "master.key",
    "jwt.key",
    "eval_verifier_ed25519.key",
    "holdout",
    "sealed",
    "playbooks",
    "rubrics",
    "quality_gate",
)
FORBIDDEN_CONTAINER_FLAGS = frozenset(
    {
        "--privileged",
        "--pid=host",
        "--net=host",
        "--network=host",
        "--ipc=host",
        "--user=0",
        "--user=0:0",
        "--user=root",
        "--env-file",
        "--cap-add",
        "--device",
        "--volumes-from",
        "--gpus",
    }
)
_FORBIDDEN_CONTAINER_FLAG_PREFIXES = (
    "--env-file=",
    "--privileged=",
    "--cap-add=",
    "--device=",
    "--volumes-from=",
    "--gpus=",
)
_FORBIDDEN_CONTAINER_PAIR_VALUES: dict[str, frozenset[str]] = {
    "--network": frozenset({"host"}),
    "--net": frozenset({"host"}),
    "--pid": frozenset({"host"}),
    "--ipc": frozenset({"host"}),
    "--user": frozenset({"0", "0:0", "root"}),
    "-u": frozenset({"0", "0:0", "root"}),
}
_RESERVED_SANDBOX_ENV_KEYS = frozenset(
    {
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "PATH",
        "AOF_SANDBOX_MODE",
        "AOF_EVIDENCE_FILE",
        "AOF_OUTPUT_PATCH_FILE",
    }
)
FORBIDDEN_SHELL_EXECUTABLES = frozenset(
    {"sh", "bash", "zsh", "dash", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"}
)
FORBIDDEN_DIAGNOSTIC_KEYS = frozenset(
    {
        "expected_output_json",
        "expected_output",
        "gold_label",
        "gold_labels",
        "sealed_answer",
        "sealed_answers",
        "hidden_cases",
        "calibration_labels",
        "signing_key",
        "private_key",
        "credential_secret",
        "api_key",
        "access_token",
        "password",
        "master_key",
        "jwt_secret",
        "docker_socket",
        "cd_credentials",
        "deploy_credentials",
    }
)
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{1,255}$")


class _SandboxPatchPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    summary: str = Field(min_length=1, max_length=PATCH_DIFF_CONTRACT.max_summary_chars)
    patch_unified_diff: str = Field(max_length=MAX_PATCH_BYTES)


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _is_forbidden_env_key(key: str) -> bool:
    upper = key.upper()
    return upper in FORBIDDEN_ENV_KEYS or upper.startswith(FORBIDDEN_ENV_PREFIXES)


def _sanitize_path_env() -> str:
    if os.name != "nt":
        return "/usr/local/bin:/usr/bin:/bin"
    raw = os.environ.get("PATH", "")
    host_homes = {
        os.path.normcase(os.path.abspath(value))
        for name in ("USERPROFILE", "HOME")
        if (value := os.environ.get(name))
    }
    safe_entries: list[str] = []
    for entry in raw.split(os.pathsep):
        cleaned = entry.strip()
        if not cleaned:
            continue
        norm = os.path.normcase(os.path.abspath(cleaned))
        lowered = norm.casefold()
        if any(marker in lowered for marker in FORBIDDEN_HOST_PATH_MARKERS):
            continue
        if any(norm == home or norm.startswith(home + os.sep) for home in host_homes):
            continue
        safe_entries.append(cleaned)
    return os.pathsep.join(safe_entries)


def build_sanitized_env(
    sandbox_root: Path,
    evidence_file: Path,
    output_file: Path,
    *,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct a minimal allowlist-only environment with zero host credentials or HOME."""
    sandbox_home = sandbox_root / "home"
    sandbox_tmp = sandbox_root / "tmp"
    for directory in (
        sandbox_home,
        sandbox_home / "config",
        sandbox_home / "cache",
        sandbox_home / "data",
        sandbox_home / "appdata",
        sandbox_home / "localappdata",
        sandbox_tmp,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {
        "HOME": str(sandbox_home),
        "USERPROFILE": str(sandbox_home),
        "APPDATA": str(sandbox_home / "appdata"),
        "LOCALAPPDATA": str(sandbox_home / "localappdata"),
        "XDG_CONFIG_HOME": str(sandbox_home / "config"),
        "XDG_CACHE_HOME": str(sandbox_home / "cache"),
        "XDG_DATA_HOME": str(sandbox_home / "data"),
        "TMP": str(sandbox_tmp),
        "TEMP": str(sandbox_tmp),
        "TMPDIR": str(sandbox_tmp),
        "PATH": _sanitize_path_env(),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "NO_COLOR": "1",
        "TERM": "dumb",
        "AOF_SANDBOX_MODE": "1",
        "AOF_EVIDENCE_FILE": str(evidence_file),
        "AOF_OUTPUT_PATCH_FILE": str(output_file),
        "AOF_PATCH_MAX_BYTES": str(PATCH_DIFF_CONTRACT.max_bytes),
        "AOF_PATCH_MAX_FILES": str(PATCH_DIFF_CONTRACT.max_files),
        "AOF_PATCH_MAX_CHANGED_LINES": str(PATCH_DIFF_CONTRACT.max_changed_lines),
    }
    if os.name == "nt":
        for key in ("SYSTEMROOT", "COMSPEC"):
            if value := os.environ.get(key):
                env[key] = value
    if extra_env:
        for key, value in extra_env.items():
            if _is_forbidden_env_key(key) or key.upper() in _RESERVED_SANDBOX_ENV_KEYS:
                raise ServiceError(
                    403,
                    "SANDBOX_ISOLATION_VIOLATION",
                    f"Forbidden environment variable '{key}' cannot enter coding sandbox",
                )
            env[key] = value
    return env


def _scrub_evidence_value(value: Any, redactor: Redactor) -> Any:
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, list):
        return [_scrub_evidence_value(item, redactor) for item in value]
    if isinstance(value, tuple):
        return [_scrub_evidence_value(item, redactor) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str.casefold() in FORBIDDEN_DIAGNOSTIC_KEYS:
                continue
            cleaned[redactor.redact(key_str)] = _scrub_evidence_value(item, redactor)
        return cleaned
    return value


def sanitize_diagnostic_payload(
    diagnostic: DiagnosticInput, redactor: Redactor
) -> dict[str, Any]:
    """Strip sealed/hidden evaluation keys and redact all secrets before sandbox handoff."""
    return {
        "contract": {
            "max_bytes": PATCH_DIFF_CONTRACT.max_bytes,
            "max_files": PATCH_DIFF_CONTRACT.max_files,
            "max_changed_lines": PATCH_DIFF_CONTRACT.max_changed_lines,
            "strict_git_diff": True,
            "frozen_assets_forbidden": [
                "datasets",
                "playbooks",
                "rubrics",
                "quality_gate_policy",
                "calibrations",
                "judges",
                "tests",
            ],
        },
        "facts": _scrub_evidence_value(diagnostic.facts, redactor),
        "quoted_evidence": [
            redactor.redact(item)[:4096] for item in diagnostic.quoted_evidence[:8]
        ],
    }


def build_provider_invocation(provider: CodingAgentProviderKind) -> tuple[str, ...]:
    """Return bounded, non-interactive CLI invocation inside a disposable container."""
    prompt = PATCH_DIFF_CONTRACT.prompt_instructions()
    if provider == "codex_cli":
        return (
            "codex",
            "exec",
            "--sandbox",
            "read-only",
            "--ask-for-approval",
            "never",
            "--color",
            "never",
            "--output-last-message",
            "/workspace/output/proposal.json",
            prompt,
        )
    if provider == "claude_code":
        return (
            "claude",
            "-p",
            "--output-format",
            "json",
            "--permission-mode",
            "plan",
            "--max-turns",
            "1",
            prompt,
        )
    return ()


def _check_mount_source(mount_arg: str, sandbox_root: Path) -> None:
    lowered = mount_arg.casefold()
    if any(marker in lowered for marker in FORBIDDEN_HOST_PATH_MARKERS):
        raise ServiceError(
            403,
            "SANDBOX_ISOLATION_VIOLATION",
            "Sandbox mount references a forbidden host resource or protected asset",
        )
    source: str | None = None
    if "source=" in mount_arg or "src=" in mount_arg:
        for part in mount_arg.split(","):
            if part.startswith(("source=", "src=")):
                source = part.split("=", 1)[1]
                break
    elif ":" in mount_arg:
        source = mount_arg.split(":", 1)[0]
    if not source:
        raise ServiceError(
            403, "SANDBOX_ISOLATION_VIOLATION", "Sandbox mount source is missing"
        )
    resolved_src = Path(source).resolve()
    resolved_root = sandbox_root.resolve()
    if not resolved_src.is_relative_to(resolved_root):
        raise ServiceError(
            403,
            "SANDBOX_ISOLATION_VIOLATION",
            "Sandbox mount escapes disposable sandbox directory",
        )


def _check_container_flag(argv: Sequence[str], idx: int, sandbox_root: Path) -> int:
    arg = argv[idx]
    nxt = argv[idx + 1] if idx + 1 < len(argv) else None
    if arg in FORBIDDEN_CONTAINER_FLAGS or arg.startswith(_FORBIDDEN_CONTAINER_FLAG_PREFIXES):
        raise ServiceError(
            403, "SANDBOX_ISOLATION_VIOLATION", f"Forbidden container flag: {arg}"
        )
    if arg in _FORBIDDEN_CONTAINER_PAIR_VALUES and nxt is not None:
        if nxt.casefold() in _FORBIDDEN_CONTAINER_PAIR_VALUES[arg]:
            raise ServiceError(
                403, "SANDBOX_ISOLATION_VIOLATION", f"Forbidden container flag: {arg} {nxt}"
            )
    if "unconfined" in arg.casefold() or (
        arg == "--security-opt" and nxt is not None and "unconfined" in nxt.casefold()
    ):
        raise ServiceError(
            403, "SANDBOX_ISOLATION_VIOLATION", "Unconfined security-opt is forbidden"
        )
    if arg in {"--mount", "-v", "--volume"} and nxt is not None:
        _check_mount_source(nxt, sandbox_root)
        return idx + 2
    if arg.startswith(("--mount=", "-v=", "--volume=")):
        _check_mount_source(arg.split("=", 1)[1], sandbox_root)
        return idx + 1
    if arg in {"-e", "--env"} and nxt is not None:
        key = nxt.split("=", 1)[0]
        if _is_forbidden_env_key(key):
            raise ServiceError(
                403, "SANDBOX_ISOLATION_VIOLATION", f"Forbidden container env var: {key}"
            )
        return idx + 2
    if arg.startswith(("-e=", "--env=")):
        key = arg.split("=", 1)[1].split("=", 1)[0]
        if _is_forbidden_env_key(key):
            raise ServiceError(
                403, "SANDBOX_ISOLATION_VIOLATION", f"Forbidden container env var: {key}"
            )
    return idx + 1


def _validate_container_argv(argv: Sequence[str], sandbox_root: Path) -> None:
    if len(argv) < 3 or Path(argv[0]).name.casefold() not in {"docker", "podman"} or argv[1] != "run":
        raise ServiceError(
            403, "SANDBOX_ISOLATION_VIOLATION", "Disposable container must use docker/podman run"
        )
    required = {"--rm", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true"}
    if not required.issubset(argv):
        raise ServiceError(
            403,
            "SANDBOX_ISOLATION_VIOLATION",
            "Disposable container missing mandatory hardening flags",
        )
    idx = 2
    while idx < len(argv):
        idx = _check_container_flag(argv, idx, sandbox_root)


def validate_sandbox_command(
    argv: Sequence[str], *, isolation_mode: IsolationMode, sandbox_root: Path
) -> None:
    """Enforce shell=False safety, zero host wrapper bypass, and container/host isolation."""
    if not argv or any(not isinstance(arg, str) or not arg or "\0" in arg or "\n" in arg for arg in argv):
        raise ServiceError(
            422, "VALIDATION_ERROR", "Sandbox command arguments are invalid"
        )
    exe_name = Path(argv[0]).name.casefold()
    if exe_name in FORBIDDEN_HOST_WRAPPERS:
        raise ServiceError(
            403,
            "SANDBOX_ISOLATION_VIOLATION",
            "Host personal CLI dispatch wrappers are strictly forbidden",
        )
    if exe_name in FORBIDDEN_SHELL_EXECUTABLES:
        raise ServiceError(
            403,
            "SANDBOX_ISOLATION_VIOLATION",
            "Interactive or shell wrapper executables are forbidden in coding sandbox",
        )
    if isolation_mode == "disposable_container":
        _validate_container_argv(argv, sandbox_root)
        return
    for arg in argv[1:]:
        lowered = arg.casefold()
        if any(marker in lowered for marker in FORBIDDEN_HOST_PATH_MARKERS):
            raise ServiceError(
                403,
                "SANDBOX_ISOLATION_VIOLATION",
                "Sandbox command argument references a forbidden host or protected asset path",
            )


def build_container_command(
    config: CodingAgentConfig,
    *,
    sandbox_root: Path,
    repo_dir: Path,
    evidence_dir: Path,
    output_dir: Path,
) -> tuple[str, ...]:
    """Assemble a hardened disposable container command with zero host mounts or secrets."""
    if not config.container_image or not _IMAGE_RE.fullmatch(config.container_image):
        raise ServiceError(
            422, "VALIDATION_ERROR", "A valid pinned container_image is required"
        )
    inner = config.command or build_provider_invocation(config.provider)
    argv: tuple[str, ...] = (
        config.container_runtime,
        "run",
        "--rm",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--user=65534:65534",
        f"--memory={config.memory_limit_mb}m",
        f"--cpus={config.cpu_limit}",
        f"--pids-limit={config.pids_limit}",
        f"--network={config.network_mode}",
        "--tmpfs=/tmp:rw,noexec,nosuid,size=64m",
        "--tmpfs=/home/sandbox:rw,noexec,nosuid,size=16m",
        "--mount",
        f"type=bind,source={repo_dir},target=/workspace/repo",
        "--mount",
        f"type=bind,source={evidence_dir},target=/workspace/evidence,readonly",
        "--mount",
        f"type=bind,source={output_dir},target=/workspace/output",
        "-w",
        "/workspace/repo",
        "-e",
        "HOME=/home/sandbox",
        "-e",
        "USER=sandbox",
        "-e",
        "NO_COLOR=1",
        "-e",
        "AOF_SANDBOX_MODE=1",
        "-e",
        "AOF_EVIDENCE_FILE=/workspace/evidence/diagnostic.json",
        "-e",
        "AOF_OUTPUT_PATCH_FILE=/workspace/output/proposal.json",
        config.container_image,
        *inner,
    )
    validate_sandbox_command(
        argv, isolation_mode="disposable_container", sandbox_root=sandbox_root
    )
    return argv


def stage_allowlisted_sources(
    repo_dir: Path,
    source_files: Sequence[SourceFile],
    *,
    allowed_roots: tuple[str, ...],
) -> dict[str, str]:
    """Copy ONLY validated allowlisted source files into the disposable repo projection."""
    if not 1 <= len(source_files) <= MAX_PATCH_FILES:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            f"Coding sandbox requires 1 to {MAX_PATCH_FILES} allowlisted source files",
        )
    hashes: dict[str, str] = {}
    for source in source_files:
        path = validate_source_path(source.path, allowed_roots=allowed_roots)
        if path in hashes:
            raise ServiceError(422, "VALIDATION_ERROR", "Duplicate source file path")
        if b"\0" in source.content:
            raise ServiceError(422, "VALIDATION_ERROR", "Binary source file rejected")
        try:
            target = jail_path(repo_dir, path)
        except ValueError:
            raise ServiceError(
                422, "VALIDATION_ERROR", "Source path escapes disposable sandbox"
            ) from None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.content)
        hashes[path] = sha256(source.content).hexdigest()
    return hashes


def audit_workspace_mutations(
    repo_dir: Path,
    baseline_hashes: Mapping[str, str],
    *,
    allowed_paths: set[str],
    allowed_roots: tuple[str, ...],
) -> None:
    """Reject any symlink or mutation to frozen evaluation/playbook/rubric/gate assets."""
    root = repo_dir.resolve()
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        cur_path = Path(current)
        for name in dirnames:
            candidate = cur_path / name
            rel = candidate.relative_to(root).as_posix()
            if candidate.is_symlink():
                raise ServiceError(
                    422,
                    "FROZEN_ASSET_MUTATION_BLOCKED",
                    "Coding agent created a disallowed symlink",
                    details={"category": "SYMLINK_CREATED", "path": rel},
                )
            if is_protected_asset_path(rel):
                raise ServiceError(
                    422,
                    "FROZEN_ASSET_MUTATION_BLOCKED",
                    "Coding agent attempted to create a protected asset directory",
                    details={"category": "FROZEN_ASSET_MUTATION", "path": rel},
                )
        for name in filenames:
            candidate = cur_path / name
            rel = candidate.relative_to(root).as_posix()
            if candidate.is_symlink():
                raise ServiceError(
                    422,
                    "FROZEN_ASSET_MUTATION_BLOCKED",
                    "Coding agent created a disallowed symlink",
                    details={"category": "SYMLINK_CREATED", "path": rel},
                )
            if is_protected_asset_path(rel):
                raise ServiceError(
                    422,
                    "FROZEN_ASSET_MUTATION_BLOCKED",
                    "Coding agent attempted to mutate a frozen evaluation/playbook/rubric/gate asset",
                    details={"category": "FROZEN_ASSET_MUTATION", "path": rel},
                )
            if rel not in allowed_paths:
                raise ServiceError(
                    422,
                    "FROZEN_ASSET_MUTATION_BLOCKED",
                    "Coding agent attempted to write outside allowlisted source paths",
                    details={"category": "UNAUTHORIZED_WORKSPACE_WRITE", "path": rel},
                )
            validate_source_path(rel, allowed_roots=allowed_roots)
    for expected_path in baseline_hashes:
        if not (root / expected_path).is_file():
            raise ServiceError(
                422,
                "FROZEN_ASSET_MUTATION_BLOCKED",
                "Coding agent deleted an allowlisted source file",
                details={"category": "UNAUTHORIZED_FILE_DELETION", "path": expected_path},
            )


def _cleanup_sandbox(sandbox_root: Path) -> None:
    def _make_writable(func: Any, path: str, exc: BaseException) -> None:
        if isinstance(exc, PermissionError):
            os.chmod(path, stat.S_IWRITE)
            func(path)
            return
        raise exc

    shutil.rmtree(sandbox_root, onexc=_make_writable)


def _parse_agent_output(
    output_file: Path, stdout_bytes: bytes, max_output_bytes: int
) -> _SandboxPatchPayload:
    raw_bytes = output_file.read_bytes() if output_file.is_file() else stdout_bytes
    if len(raw_bytes) > max_output_bytes:
        raise ServiceError(
            422,
            "PATCH_REJECTED",
            "Coding agent output exceeded maximum byte limit",
            details={"category": "OVERSIZED_DIFF", "diff_bytes": len(raw_bytes)},
        )
    try:
        decoded = raw_bytes.decode("utf-8").strip()
        loaded = json.loads(decoded, object_pairs_hook=_unique_json_object)
        return _SandboxPatchPayload.model_validate(loaded)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ServiceError(
            422,
            "PATCH_REJECTED",
            "Coding agent returned invalid JSON patch payload",
            details={"category": "INVALID_DIFF_SYNTAX"},
        ) from exc


class SandboxedCodingAgentAdapter:
    """Opt-in outbound adapter executing Codex CLI / Claude Code in a disposable sandbox."""

    def __init__(
        self,
        config: CodingAgentConfig | None = None,
        *,
        redactor: Redactor | None = None,
        extra_env: Mapping[str, str] | None = None,
    ):
        self.config = config or CodingAgentConfig()
        self.provider = self.config.provider
        self.redactor = redactor or Redactor()
        self._extra_env = dict(extra_env) if extra_env else None

    def is_enabled(self) -> bool:
        return self.config.enabled

    def _assemble_command(
        self,
        sandbox_root: Path,
        repo_dir: Path,
        evidence_dir: Path,
        output_dir: Path,
    ) -> tuple[str, ...]:
        if self.config.isolation_mode == "disposable_container":
            return build_container_command(
                self.config,
                sandbox_root=sandbox_root,
                repo_dir=repo_dir,
                evidence_dir=evidence_dir,
                output_dir=output_dir,
            )
        if not self.config.command:
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "isolated_subprocess mode requires an explicit bounded command",
            )
        argv = tuple(self.config.command)
        validate_sandbox_command(
            argv, isolation_mode="isolated_subprocess", sandbox_root=sandbox_root
        )
        return argv

    def propose_bounded_patch(
        self,
        ctx: AccessContext,
        request: CodingAgentRequest,
        policy: EgressPolicy,
    ) -> CodingAgentResult:
        del ctx
        if not self.config.enabled:
            raise ServiceError(
                403,
                "CODING_AGENT_DISABLED",
                "Outbound external coding agent adapter is disabled by default",
            )
        if not policy.allow_external_llm:
            raise ServiceError(
                403,
                "EGRESS_DENIED",
                "Dataset policy denies external coding agent use",
            )
        allowed_roots = resolve_allowed_source_roots(
            request.allowed_source_roots
            if request.allowed_source_roots is not None
            else self.config.allowed_source_roots
        )
        timeout = (
            request.timeout_seconds
            if request.timeout_seconds is not None
            else self.config.timeout_seconds
        )
        if not 1.0 <= timeout <= 600.0:
            raise ServiceError(
                422, "VALIDATION_ERROR", "timeout_seconds must be between 1.0 and 600.0"
            )
        base_dir = str(self.config.sandbox_base_dir) if self.config.sandbox_base_dir else None
        sandbox_root = Path(tempfile.mkdtemp(prefix="aof-coding-sandbox-", dir=base_dir))
        try:
            repo_dir = sandbox_root / "repo"
            evidence_dir = sandbox_root / "evidence"
            output_dir = sandbox_root / "output"
            for directory in (repo_dir, evidence_dir, output_dir):
                directory.mkdir(parents=True, exist_ok=True)
            baseline_hashes = stage_allowlisted_sources(
                repo_dir, request.source_files, allowed_roots=allowed_roots
            )
            allowed_paths = set(baseline_hashes)
            evidence_file = evidence_dir / "diagnostic.json"
            evidence_file.write_text(
                json.dumps(
                    sanitize_diagnostic_payload(request.diagnostic, self.redactor),
                    ensure_ascii=True,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            output_file = output_dir / "proposal.json"
            env = build_sanitized_env(
                sandbox_root, evidence_file, output_file, extra_env=self._extra_env
            )
            argv = self._assemble_command(sandbox_root, repo_dir, evidence_dir, output_dir)
            try:
                completed = subprocess.run(
                    argv,
                    shell=False,
                    env=env,
                    cwd=str(repo_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise ServiceError(
                    504,
                    "CODING_AGENT_TIMEOUT",
                    "Sandboxed coding agent exceeded execution time budget",
                ) from None
            except OSError:
                raise ServiceError(
                    503,
                    "DEPENDENCY_UNAVAILABLE",
                    "Sandboxed coding agent runtime is unavailable",
                ) from None
            audit_workspace_mutations(
                repo_dir,
                baseline_hashes,
                allowed_paths=allowed_paths,
                allowed_roots=allowed_roots,
            )
            if completed.returncode != 0:
                raise ServiceError(
                    503,
                    "CODING_AGENT_FAILED",
                    f"Sandboxed coding agent exited with status {completed.returncode}",
                )
            payload = _parse_agent_output(
                output_file, completed.stdout, self.config.max_output_bytes
            )
            summary = self.redactor.redact(payload.summary).strip()
            if not summary or len(summary) > PATCH_DIFF_CONTRACT.max_summary_chars:
                raise ServiceError(
                    422,
                    "PATCH_REJECTED",
                    "Coding agent returned an invalid summary",
                    details={"category": "INVALID_DIFF_SYNTAX"},
                )
            validated = validate_unified_diff(
                payload.patch_unified_diff,
                allowed_source_paths=allowed_paths,
                redactor=self.redactor,
                allowed_roots=allowed_roots,
            )
            return CodingAgentResult(
                summary=summary,
                patch_unified_diff=validated.normalized_diff,
                patch_sha256=validated.patch_sha256,
                touched_files=validated.touched_files,
                changed_lines=validated.changed_lines,
                provider=self.config.provider,
                isolation_mode=self.config.isolation_mode,
            )
        finally:
            _cleanup_sandbox(sandbox_root)

    def propose_patch(
        self,
        ctx: AccessContext,
        proposal: PatchProposalInput,
        policy: EgressPolicy,
    ) -> PatchProposalOutput:
        """RemediationLLMProvider-compatible adapter bridge."""
        result = self.propose_bounded_patch(
            ctx,
            CodingAgentRequest(
                workspace_id=ctx.workspace_id,
                project_id="remediation",
                source_pipeline_run_id=str(
                    proposal.diagnostic.facts.get("pipeline_run_id", "unknown")
                ),
                base_commit_sha=proposal.base_commit_sha,
                diagnostic=proposal.diagnostic,
                source_files=proposal.source_files,
                allowed_source_roots=self.config.allowed_source_roots,
            ),
            policy,
        )
        return PatchProposalOutput(
            patch_unified_diff=result.patch_unified_diff,
            summary=result.summary,
        )
