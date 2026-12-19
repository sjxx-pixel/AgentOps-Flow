import os
import tempfile
from pathlib import Path
from collections.abc import Callable
from time import monotonic, sleep

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    database_url: str = "sqlite:///./data/agentopsflow.db"
    artifacts_dir: Path = Path("./data/artifacts")
    remediation_repos_dir: Path = Path("./data/remediation-repos")
    allow_benchmark_fakeip_git_hosts: bool = True
    local_git_roots: tuple[Path, ...] = (
        Path("./.local/demo-repos"),
        Path("/mnt/demo-repos"),
    )
    secret_key_file: Path = Path("./data/master.key")
    agentopsflow_master_key: SecretStr | None = None
    jwt_secret_key: SecretStr | None = None
    bootstrap_admin_subject: str = "admin"
    bootstrap_admin_password: SecretStr | None = None
    llm_connect_timeout_seconds: float = Field(default=15.0, gt=0.0, le=120.0)
    llm_diagnose_timeout_seconds: float = Field(default=60.0, gt=0.0, le=600.0)
    llm_remediation_timeout_seconds: float = Field(default=120.0, gt=0.0, le=600.0)
    llm_diagnose_max_tokens: int = Field(default=4096, ge=256, le=16384)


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
