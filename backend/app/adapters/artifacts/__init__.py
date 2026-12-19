import hashlib
import os
import re
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO
from uuid import UUID
from app.core.context import AccessContext
from app.core.security_guards import jail_path
from app.adapters.protocols import ArtifactRef

ContentToken = tuple[int, int, int]


class LocalFsArtifactStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._put_seq: dict[tuple[str, str], int] = {}
        self._in_flight: dict[tuple[str, str], int] = {}
        self._tls = threading.local()

    def _path(self, ctx: AccessContext, digest: str) -> Path:
        if str(UUID(ctx.workspace_id)) != ctx.workspace_id or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid artifact reference")
        directory = jail_path(self.root, ctx.workspace_id)
        target = jail_path(directory, digest)
        if target != self.root / ctx.workspace_id / digest:
            raise ValueError("Invalid artifact path")
        return target

    def _token_unlocked(self, ctx: AccessContext, sha256: str, path: Path) -> ContentToken | None:
        if not path.exists():
            return None
        st = path.stat()
        seq = self._put_seq.get((ctx.workspace_id, sha256), 0)
        return (seq, st.st_ino, st.st_mtime_ns)

    def content_token(self, ctx: AccessContext, sha256: str) -> ContentToken | None:
        path = self._path(ctx, sha256)
        with self._lock:
            return self._token_unlocked(ctx, sha256, path)

    @contextmanager
    def publishing_scope(self, ctx: AccessContext) -> Iterator[None]:
        """Protect blobs written via put() from concurrent deletion until DB commit finishes."""
        del ctx
        held: set[tuple[str, str]] = set()
        prev = getattr(self._tls, "active_scope", None)
        self._tls.active_scope = held
        try:
            yield
        finally:
            self._tls.active_scope = prev
            if held:
                with self._lock:
                    for key in held:
                        rem = self._in_flight.get(key, 0) - 1
                        if rem <= 0:
                            self._in_flight.pop(key, None)
                        else:
                            self._in_flight[key] = rem

    def put(self, ctx: AccessContext, content: BinaryIO, sha256: str) -> ArtifactRef:
        path = self._path(ctx, sha256)
        key = (ctx.workspace_id, sha256)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                try:
                    while chunk := content.read(65536):
                        digest.update(chunk)
                        tmp.write(chunk)
                    size = tmp.tell()
                    tmp.close()
                    if digest.hexdigest() != sha256:
                        raise ValueError("Artifact digest mismatch")
                    os.replace(tmp.name, path)
                finally:
                    tmp.close()
                    Path(tmp.name).unlink(missing_ok=True)
            self._put_seq[key] = self._put_seq.get(key, 0) + 1
            active_scope: set[tuple[str, str]] | None = getattr(self._tls, "active_scope", None)
            if active_scope is not None and key not in active_scope:
                active_scope.add(key)
                self._in_flight[key] = self._in_flight.get(key, 0) + 1
        return ArtifactRef(ctx.workspace_id, sha256, size, sha256)

    def delete(self, ctx: AccessContext, sha256: str) -> str:
        path = self._path(ctx, sha256)
        with self._lock:
            if not path.exists():
                return "ALREADY_MISSING"
            path.unlink()
            return "CLEANED"

    def delete_if_unreferenced(
        self,
        ctx: AccessContext,
        sha256: str,
        is_referenced: Callable[[], bool],
        *,
        expected_token: ContentToken | None = None,
    ) -> str:
        """Coordinate unlink with concurrent puts and in-flight publications under store lock."""
        path = self._path(ctx, sha256)
        key = (ctx.workspace_id, sha256)
        with self._lock:
            if self._in_flight.get(key, 0) > 0:
                return "DEFERRED"
            if is_referenced():
                return "SHARED_PRESERVED"
            if not path.exists():
                return "ALREADY_MISSING"
            if expected_token is not None:
                if self._token_unlocked(ctx, sha256, path) != expected_token:
                    return "DEFERRED"
            path.unlink()
            return "CLEANED"

    def delete_journal(self, ctx: AccessContext, run_id: str) -> str:
        if str(UUID(ctx.workspace_id)) != ctx.workspace_id or str(UUID(run_id)) != run_id:
            raise ValueError("Invalid journal reference")
        path = jail_path(self.root, f"{ctx.workspace_id}/journals/{run_id}.jsonl")
        with self._lock:
            if not path.exists():
                return "ALREADY_MISSING"
            path.unlink()
            return "CLEANED"

    def read(self, ctx: AccessContext, ref: ArtifactRef) -> BinaryIO:
        if ref.workspace_id != ctx.workspace_id or ref.storage_key != ref.sha256:
            raise FileNotFoundError("Artifact unavailable")
        stream = self._path(ctx, ref.sha256).open("rb")
        try:
            if hashlib.file_digest(stream, "sha256").hexdigest() != ref.sha256 or stream.seek(0, 2) != ref.size_bytes:
                raise ValueError("Artifact integrity failure")
            stream.seek(0)
            return stream
        except BaseException:
            stream.close()
            raise
