"""Import and verify pinned OCI image manifests archived by eligible builds."""

import hashlib
import json
import re
from io import BytesIO
from typing import Any

from app.adapters.ci import CIUnavailable, bounded
from app.adapters.protocols import ArtifactRef
from app.core.errors import ServiceError

OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
_OCI_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def canonical_compose_options(raw: object) -> dict[str, Any] | None:
    """Return canonical normalized compose_options dict for provenance & config digests."""
    if raw is None:
        return None
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump(mode="json")  # type: ignore[union-attr]
    if not isinstance(raw, dict):
        return None
    selected: list[str] = []
    for item in raw.get("selected_services") or []:
        val = str(item).strip()
        if val and val not in selected:
            selected.append(val)
    profiles: list[str] = []
    for item in raw.get("compose_profiles") or []:
        val = str(item).strip()
        if val and val not in profiles:
            profiles.append(val)
    overrides_raw = raw.get("image_overrides") or {}
    overrides = (
        {
            str(k).strip(): str(v).strip()
            for k, v in sorted(overrides_raw.items(), key=lambda kv: str(kv[0]).strip())
            if str(k).strip() and str(v).strip()
        }
        if isinstance(overrides_raw, dict)
        else {}
    )
    if not selected and not profiles and not overrides:
        return None
    return {
        "selected_services": selected,
        "compose_profiles": profiles,
        "image_overrides": overrides,
    }


def _valid_descriptor(descriptor: object) -> bool:
    if not isinstance(descriptor, dict):
        return False
    media_type = descriptor.get("mediaType")
    digest = descriptor.get("digest")
    size = descriptor.get("size")
    return (
        isinstance(media_type, str)
        and bool(media_type.strip())
        and isinstance(digest, str)
        and bool(_OCI_DIGEST_RE.fullmatch(digest))
        and type(size) is int
        and size >= 0
    )


def verify_oci_manifest_bytes(raw: bytes, commit: str, tag: str, digest: str) -> bool:
    """Enforce exact SHA-256 byte equality and minimal OCI image manifest structure."""
    content_digest = hashlib.sha256(raw).hexdigest()
    if content_digest != digest:
        return False
    try:
        doc = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(doc, dict):
        return False
    if doc.get("schemaVersion") != 2 or doc.get("mediaType") != OCI_MANIFEST:
        return False
    if not _valid_descriptor(doc.get("config")):
        return False
    layers = doc.get("layers")
    if not isinstance(layers, list) or not layers or not all(_valid_descriptor(item) for item in layers):
        return False
    annotations = doc.get("annotations")
    if not isinstance(annotations, dict):
        return False
    declared = annotations.get("org.opencontainers.image.digest")
    if declared is not None and declared != f"sha256:{content_digest}":
        return False
    return (
        annotations.get("org.opencontainers.image.revision") == commit
        and annotations.get("org.opencontainers.image.ref.name") == tag
    )


class BuildManifests:
    def __init__(self, ci, artifacts):
        self.ci = ci
        self.artifacts = artifacts

    def fetch(self, ctx, token, number, commit, tag, digest, *, expected_controller: str | None = None):
        job, _ = self.ci._binding(ctx, token)
        ctrl = expected_controller or self.ci._expected_controller(ctx, token)
        try:
            with self.ci._client(ctx, expected_controller=ctrl, require_controller=True) as client:
                path = f"job/{job}/{int(number)}/artifact/aof-image-manifest.json"
                with client.stream("GET", path) as response:
                    if response.status_code == 404:
                        return None
                    raw = bounded(response, 256 * 1024)
        except CIUnavailable as exc:
            raise ServiceError(
                503, "DEPENDENCY_UNAVAILABLE", "Build manifest unavailable"
            ) from exc
        if not verify_oci_manifest_bytes(raw, commit, tag, digest):
            return None
        return self.artifacts.put(ctx, BytesIO(raw), digest)

    def verify_stored(self, ctx, ref: ArtifactRef, commit: str, tag: str, digest: str) -> bool:
        """Read immutable bytes from ArtifactStore (outside DB tx) and verify OCI manifest."""
        if ref.sha256 != digest or ref.storage_key != digest:
            return False
        try:
            with self.artifacts.read(ctx, ref) as stream:
                raw = stream.read(256 * 1024 + 1)
        except (FileNotFoundError, ValueError, OSError):
            return False
        if len(raw) > 256 * 1024:
            return False
        return verify_oci_manifest_bytes(raw, commit, tag, digest)
