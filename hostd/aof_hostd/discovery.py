"""Bounded static evidence. No imports from, or execution of, the working tree."""

import hashlib
import hmac
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from time import monotonic

MAX_FILES = 64
MAX_FILE_BYTES = 256 * 1024
MAX_DEPTH = 4
MAX_ENTRIES = 2000
DEADLINE_SECONDS = 10.0
SKIP = set(
    ".git node_modules .venv venv __pycache__ dist build .next .nuxt .pytest_cache .mypy_cache .ruff_cache target".split()
)
PYTHON = ("main.py", "app.py", "server.py")
NODE = ("server.js", "index.mjs", "index.js")
PY_MANIFESTS = frozenset({"pyproject.toml", "requirements.txt"})
ALL_MANIFESTS = frozenset({*PY_MANIFESTS, "package.json"})
FILES = {*ALL_MANIFESTS, *PYTHON, *NODE}
_FASTAPI_APP_RE = re.compile(rb"(?m)^([A-Za-z_]\w*)\s*=\s*(?:fastapi\.)?FastAPI\s*\(")


def _check(path: Path, directory: bool):
    info = os.lstat(path)
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x0400
        or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
    ):
        raise ValueError("UNSAFE_PATH")
    return info


def authorized(root: Path) -> Path:
    root = Path(root)
    if (
        not root.is_absolute()
        or root.parent == root
        or ".." in root.parts
        or root.drive.startswith("\\\\")
    ):
        raise ValueError("UNSAFE_ROOT")
    for ancestor in reversed(root.parents):
        _check(ancestor, True)
    _check(root, True)
    return root


def jailed(root: Path, relative: str, directory: bool = True) -> Path:
    current = authorized(root)
    base = Path(os.path.realpath(current, strict=True))
    if (
        not relative
        or relative.startswith("/")
        or any(c in relative for c in "\\:\x00")
        or any(ord(c) < 32 for c in relative)
        or any(p != "." and p.endswith((" ", ".")) for p in relative.split("/"))
    ):
        raise ValueError("UNSAFE_PATH")
    parts = PurePosixPath(relative).parts
    for i, part in enumerate(parts):
        current = current / part
        _check(current, directory or i < len(parts) - 1)
        if not Path(os.path.realpath(current, strict=True)).is_relative_to(base):
            raise ValueError("UNSAFE_PATH")
    if not parts and not directory:
        raise ValueError("INVALID_ENTRYPOINT")
    return current


def _canonical_physical_path(path: Path) -> Path:
    resolved = Path(os.path.realpath(path, strict=True))
    return Path(os.path.normcase(str(resolved)))


def _hmac_path_token(secret: bytes, workspace_id: str, canonical_path: Path) -> str:
    payload = f"aof-dir-v1:{workspace_id}:{os.path.normcase(str(canonical_path))}".encode(
        "utf-8"
    )
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def directory_identity(
    root: Path,
    relative: str,
    *,
    workspace_id: str,
    key_id: str,
    secret: bytes,
) -> dict:
    """Compute an opaque HMAC directory + ancestor identity without leaking host paths."""
    target = jailed(root, relative, directory=True)
    canonical = _canonical_physical_path(target)
    self_token = _hmac_path_token(secret, workspace_id, canonical)
    ancestors = [
        _hmac_path_token(secret, workspace_id, parent)
        for parent in canonical.parents
        if parent != canonical
    ]
    return {
        "version": 1,
        "key_id": key_id,
        "self": self_token,
        "ancestors": ancestors,
    }


def _owning_python_root(
    relative: str, groups: dict[str, dict[str, bytes]], py_roots: set[str]
) -> str | None:
    if relative == "." or ALL_MANIFESTS.intersection(groups.get(relative, ())):
        return None
    cur = PurePosixPath(relative)
    for _ in range(2):
        parent = "." if cur.parent == PurePosixPath(".") else cur.parent.as_posix()
        if parent in py_roots:
            return parent
        if parent == ".":
            break
        cur = cur.parent
    return None


def _package_uvicorn_target(
    root_rel: str, child_rel: str, child_files: dict[str, bytes]
) -> tuple[int, dict, str] | None:
    sub = (
        PurePosixPath(child_rel).parts
        if root_rel == "."
        else PurePosixPath(child_rel).relative_to(root_rel).parts
    )
    if len(sub) == 1 and sub[0].isidentifier():
        pkg, rel_root, ev_prefix, prio = sub[0], ".", sub[0], (0 if sub[0] == "app" else 1)
    elif len(sub) == 2 and sub[0] == "src" and sub[1].isidentifier():
        pkg, rel_root, ev_prefix, prio = sub[1], "src", f"src/{sub[1]}", 2
    else:
        return None
    for script in PYTHON:
        raw = child_files.get(script)
        if raw is None:
            continue
        match = _FASTAPI_APP_RE.search(raw)
        if match:
            module_target = f"{pkg}.{script[:-3]}:{match[1].decode('ascii')}"
            svc = dict(
                name="python",
                service_kind="BACKEND",
                relative_root=rel_root,
                launch_profile_json=dict(
                    executable="python",
                    args=["-m", "uvicorn", module_target],
                    shell=False,
                    port=8000,
                ),
            )
            return prio, svc, f"{ev_prefix}/{script}"
    return None


def _rolled_up_python_service(
    root_rel: str, groups: dict[str, dict[str, bytes]], py_roots: set[str]
) -> tuple[dict, str] | None:
    best: tuple[int, str, dict, str] | None = None
    for child_rel, child_files in sorted(groups.items()):
        if _owning_python_root(child_rel, groups, py_roots) != root_rel:
            continue
        hit = _package_uvicorn_target(root_rel, child_rel, child_files)
        if hit is not None:
            cand = (hit[0], child_rel, hit[1], hit[2])
            if best is None or cand[:2] < best[:2]:
                best = cand
    return (best[2], best[3]) if best is not None else None


def _candidates(groups: dict) -> list:
    py_roots = {
        rel for rel, files in groups.items() if PY_MANIFESTS.intersection(files)
    }
    candidates = []
    for relative, files in sorted(groups.items()):
        if _owning_python_root(relative, groups, py_roots) is not None:
            continue
        services = []
        evidence = set(files)
        for program, names, port, kind in (
            ("python", PYTHON, 8000, "BACKEND"),
            ("node", NODE, 3000, "FRONTEND"),
        ):
            script = next((name for name in names if name in files), None)
            if not script:
                if program == "python" and relative in py_roots:
                    rolled = _rolled_up_python_service(relative, groups, py_roots)
                    if rolled is not None:
                        services.append(rolled[0])
                        evidence.add(rolled[1])
                continue
            args = [script]
            if program == "python":
                match = _FASTAPI_APP_RE.search(files[script])
                if match:
                    args = [
                        "-m",
                        "uvicorn",
                        script[:-3] + ":" + match[1].decode("ascii"),
                    ]
            profile = dict(executable=program, args=args, shell=False, port=port)
            services.append(
                dict(
                    name=program,
                    service_kind=kind,
                    relative_root=".",
                    launch_profile_json=profile,
                )
            )
        candidates.append(
            dict(
                relative_path=relative,
                services=services,
                evidence_paths=sorted(evidence),
            )
        )
    return candidates


def discover(root: Path, max_depth: int = MAX_DEPTH, relative_path: str = ".") -> dict:
    if type(max_depth) is not int or not 1 <= max_depth <= MAX_DEPTH:
        raise ValueError("INVALID_DEPTH")
    deadline = monotonic() + DEADLINE_SECONDS
    if any(p.casefold() in SKIP for p in PurePosixPath(relative_path).parts):
        raise ValueError("UNSAFE_PATH")
    initial = jailed(root, relative_path)
    queue = [(initial, 0)]
    groups = {}
    hashes = {}
    count = 0
    truncated = False
    while queue:
        folder, depth = queue.pop(0)
        if monotonic() >= deadline or len(hashes) >= MAX_FILES or count >= MAX_ENTRIES:
            truncated = True
            break
        try:
            folder = jailed(root, folder.relative_to(root).as_posix())
            with os.scandir(folder) as entries:
                for entry in entries:
                    if (
                        count >= MAX_ENTRIES
                        or monotonic() >= deadline
                        or len(hashes) >= MAX_FILES
                    ):
                        truncated = True
                        break
                    count += 1
                    if entry.name.casefold() in SKIP:
                        continue
                    path = Path(entry.path)
                    relative = path.relative_to(root).as_posix()
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < max_depth:
                                queue.append((jailed(root, relative), depth + 1))
                            else:
                                truncated = True
                        elif entry.name in FILES:
                            file = jailed(root, relative, False)
                            if os.lstat(file).st_size > MAX_FILE_BYTES:
                                truncated = True
                                continue
                            with file.open("rb") as stream:
                                raw = stream.read(MAX_FILE_BYTES)
                            hashes[relative] = hashlib.sha256(raw).hexdigest()
                            groups.setdefault(
                                folder.relative_to(root).as_posix(), {}
                            )[entry.name] = raw
                    except (ValueError, OSError):
                        continue
        except (ValueError, OSError):
            truncated = True
    digest = hashlib.sha256(
        json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return dict(
        discovery_digest=digest, truncated=truncated, candidates=_candidates(groups)
    )
