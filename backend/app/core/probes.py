from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import BoundedSemaphore
from pathlib import Path
import httpx
from sqlalchemy import text
from sqlalchemy.engine import Engine
from app.core.security_guards import resolve_endpoint
from app.models.base import utcnow

_pool = ThreadPoolExecutor(max_workers=2)
_slots = BoundedSemaphore(2)


def _jenkins(url: str) -> str:
    try:
        address = resolve_endpoint(url, allow_operator_local=True)
        endpoint = httpx.URL(url)
        with httpx.Client(timeout=1, trust_env=False, follow_redirects=False) as client:
            response = client.request(
                "HEAD",
                endpoint.copy_with(host=address),
                headers={"Host": endpoint.netloc.decode("ascii")},
                extensions={"sni_hostname": endpoint.raw_host.decode("ascii")},
            )
            return "UP" if response.status_code < 500 else "DOWN"
    except (ValueError, OSError, httpx.HTTPError):
        return "DOWN"
    finally:
        _slots.release()


def dependencies(engine: Engine, root: Path, url: str | None) -> dict:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        database = "UP"
    except Exception:
        database = "DOWN"
    try:
        next(root.iterdir(), None)
        storage = "UP"
    except OSError:
        storage = "DOWN"
    jenkins = "UNCONFIGURED"
    if url:
        jenkins = "DOWN"
        if _slots.acquire(blocking=False):
            try:
                jenkins = _pool.submit(_jenkins, url).result(timeout=2)
            except TimeoutError:
                pass
    return {
        "items": [
            {"name": name, "status": status, "checked_at": utcnow()}
            for name, status in (
                ("database", database),
                ("artifacts", storage),
                ("jenkins", jenkins),
            )
        ]
    }
