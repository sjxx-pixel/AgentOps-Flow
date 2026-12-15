#!/usr/bin/env python3
"""Platform-owned immutable helper for artifact-backed input-only dataset fetching (A19)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit
import urllib.request

MAX_FETCH_BYTES = 32 * 1024 * 1024


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbid HTTP redirects so X-AOF-Execution-Token can never leak to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(f"Redirects are forbidden for dataset input fetches (HTTP {code})")


def _jail_output_path(output_path: Path, root: Path | None = None) -> Path:
    base = (root or Path.cwd()).resolve()
    resolved = (base / output_path).resolve() if not output_path.is_absolute() else output_path.resolve()
    if resolved != base and base not in resolved.parents:
        raise ValueError("Output path escapes working directory")
    return resolved


def fetch_projected_inputs(
    control_plane_url: str,
    workspace_id: str,
    execution_id: str,
    fetch_token: str,
    expected_sha256: str,
    output_path: Path,
    *,
    root: Path | None = None,
) -> Path:
    parsed = urlsplit(control_plane_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
        raise ValueError("Invalid control plane URL")
    target = _jail_output_path(output_path, root=root)
    url = f"{control_plane_url.rstrip('/')}/api/v1/eval-executions/{execution_id}/dataset-inputs"
    req = urllib.request.Request(
        url,
        headers={
            "X-Workspace-Id": workspace_id,
            "X-AOF-Execution-Token": fetch_token,
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(req, timeout=30) as resp:
        raw = resp.read(MAX_FETCH_BYTES + 1)
    if len(raw) > MAX_FETCH_BYTES:
        raise RuntimeError("Fetched dataset inputs exceed 32 MiB limit")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha256:
        raise RuntimeError(
            f"Projected dataset input digest mismatch: expected {expected_sha256}, got {actual_sha}"
        )
    target.write_bytes(raw)
    return target


def main() -> int:
    mode = os.environ.get("AOF_DATASET_DELIVERY_MODE", "INLINE").upper()
    if mode != "ARTIFACT":
        return 0
    execution_id = os.environ["AOF_EXECUTION_ID"]
    expected_sha256 = os.environ["AOF_DATASET_INPUT_SHA256"]
    out = Path(os.environ.get("AOF_DATASET_INPUTS_PATH", ".aof_dataset_inputs.jsonl"))
    staged_dir = os.environ.get("AOF_DATASET_INPUTS_DIR")
    if staged_dir:
        staged_file = (Path(staged_dir) / f"{execution_id}.jsonl").resolve()
        if not staged_file.is_file():
            raise RuntimeError("Staged dataset input file not found")
        raw = staged_file.read_bytes()
        if len(raw) > MAX_FETCH_BYTES or hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise RuntimeError("Staged dataset input digest verification failed")
        _jail_output_path(out).write_bytes(raw)
        return 0
    control_plane_url = os.environ.get("AOF_CONTROL_PLANE_URL", "http://backend:8000")
    workspace_id = os.environ["AOF_WORKSPACE_ID"]
    fetch_token = os.environ["AOF_EXECUTION_FETCH_TOKEN"]
    fetch_projected_inputs(
        control_plane_url,
        workspace_id,
        execution_id,
        fetch_token,
        expected_sha256,
        out,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
