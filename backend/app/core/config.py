from dataclasses import dataclass
import os
import tempfile
from pathlib import Path
from collections.abc import Callable
from time import monotonic, sleep

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


@dataclass(frozen=True)
class SnapshotLimits:
    max_compressed_bytes: int = 50 * 1024 * 1024
    max_uncompressed_bytes: int = 200 * 1024 * 1024
    max_files: int = 10_000
    max_file_bytes: int = 16 * 1024 * 1024
    max_path_length: int = 512
    max_depth: int = 32
    chunk_size_bytes: int = 4 * 1024 * 1024


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    bind_host: str = "127.0.0.1"
    host_offline_timeout: int = Field(default=60, ge=1)
    reconcile_interval_seconds: float = 2.0
    enable_background_reconciler: bool = True
    frontend_port: int = 15173
    backend_port: int = 18000
    jenkins_port: int = 18080
    staging_port: int = 19000
    worker_fetch_port: int = Field(default=18099, ge=1024, le=65535)
    database_url: str = "sqlite:///./data/agentopsflow.db"
    artifacts_dir: Path = Path("./data/artifacts")
    remediation_repos_dir: Path = Path("./data/remediation-repos")
    git_mirrors_dir: Path = Path("./data/git-mirrors")
    git_ca_bundles_dir: Path = Path("./data/ca-bundles")
    allow_benchmark_fakeip_git_hosts: bool = True
    git_allow_private_networks: bool = True
    aof_extra_ca_bundle_path: Path | None = None
    snapshot_max_compressed_bytes: int = Field(
        default=50 * 1024 * 1024, ge=1024, le=512 * 1024 * 1024
    )
    snapshot_max_uncompressed_bytes: int = Field(
        default=200 * 1024 * 1024, ge=1024, le=2 * 1024 * 1024 * 1024
    )
    snapshot_max_files: int = Field(default=10_000, ge=1, le=200_000)
    snapshot_max_file_bytes: int = Field(
        default=16 * 1024 * 1024, ge=1024, le=256 * 1024 * 1024
    )
    snapshot_max_path_length: int = Field(default=512, ge=32, le=4096)
    snapshot_max_depth: int = Field(default=32, ge=4, le=128)
    snapshot_chunk_size_bytes: int = Field(
        default=4 * 1024 * 1024, ge=64 * 1024, le=8 * 1024 * 1024
    )
    local_git_roots: tuple[Path, ...] = (
        Path("./.local/demo-repos"),
        Path("/mnt/demo-repos"),
    )
    local_knowledge_roots: tuple[Path, ...] = (
        Path("./.local/knowledge-roots"),
    )
    shared_local_knowledge_roots: tuple[Path, ...] = ()
    secret_key_file: Path = Path("./data/master.key")
    agentopsflow_master_key: SecretStr | None = None
    jwt_secret_key: SecretStr | None = None
    session_ttl_minutes: int = Field(default=30, ge=5, le=10080)
    bootstrap_admin_subject: str = "admin"
    bootstrap_admin_password: SecretStr | None = None
    llm_connect_timeout_seconds: float = Field(default=15.0, gt=0.0, le=120.0)
    llm_diagnose_timeout_seconds: float = Field(default=60.0, gt=0.0, le=600.0)
    llm_remediation_timeout_seconds: float = Field(default=120.0, gt=0.0, le=600.0)
    llm_diagnose_max_tokens: int = Field(default=4096, ge=256, le=16384)

    def snapshot_limits(self) -> SnapshotLimits:
        return SnapshotLimits(
            max_compressed_bytes=self.snapshot_max_compressed_bytes,
            max_uncompressed_bytes=self.snapshot_max_uncompressed_bytes,
            max_files=self.snapshot_max_files,
            max_file_bytes=self.snapshot_max_file_bytes,
            max_path_length=self.snapshot_max_path_length,
            max_depth=self.snapshot_max_depth,
            chunk_size_bytes=self.snapshot_chunk_size_bytes,
        )


def installation_secret(
    path: Path, generate: Callable[[], bytes], *, replace: bool = False
) -> bytes:
    """Publish a complete secret before exposing its final pathname."""
    if not replace:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(generate())
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            lock = path.with_name(path.name + ".lock")
            deadline = monotonic() + 2
            while True:
                try:
                    descriptor = os.open(
                        lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                    )
                except FileExistsError:
                    if monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out waiting for installation secret lock: {lock}"
                        ) from None
                    sleep(0.01)
                else:
                    break
            try:
                os.close(descriptor)
                if replace or not path.exists():
                    os.replace(temporary, path)
                return path.read_bytes()
            finally:
                lock.unlink()
        finally:
            tmp.close()
            temporary.unlink(missing_ok=True)
