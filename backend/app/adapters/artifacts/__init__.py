import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import BinaryIO
from uuid import UUID
from app.core.context import AccessContext
from app.core.security_guards import jail_path
from app.adapters.protocols import ArtifactRef

class LocalFsArtifactStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, ctx: AccessContext, digest: str) -> Path:
        if str(UUID(ctx.workspace_id)) != ctx.workspace_id or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid artifact reference")
        directory = jail_path(self.root, ctx.workspace_id)
        target = jail_path(directory, digest)
        if target != self.root / ctx.workspace_id / digest:
            raise ValueError("Invalid artifact path")
        return target

    def put(self, ctx: AccessContext, content: BinaryIO, sha256: str) -> ArtifactRef:
        path = self._path(ctx, sha256)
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
        return ArtifactRef(ctx.workspace_id, sha256, size, sha256)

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
