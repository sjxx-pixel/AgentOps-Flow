"""Static AST Python/FastAPI and Node/JS service & manifest inspectors."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from ..compose_deps import extract_compose_infra_hints
from ..dep_catalog import (
    JS_INFRA_PACKAGES,
)
from ..discovery import NODE, PYTHON, SKIP, jailed
from ..env_matcher import (
    collect_entry_core_requirements,
    collect_project_python_requirements,
    match_python_environment,
)
from ..port_inference import (
    extract_compose_app_ports,
    extract_compose_python_targets,
    extract_js_config_ports,
    extract_node_entry_port,
    extract_python_entry_port,
    extract_script_soft_port,
    scan_dir_port_hints,
)

from .constants_and_env import (
    AUXILIARY_DIR_TOKENS,
    DEV_SCRIPT_ORDER,
    FRONTEND_DEPS,
    INFRA_SERVICES,
    INTERNAL_CODE_DIRS,
    JS_FRAMEWORKS,
    JS_LOCKS,
    NODE_BACKEND_DEPS,
    PER_PROJECT_MAX_FILES,
    PYTHON_FRAMEWORKS,
    PYTHON_INFRA_PACKAGES,
    REQ_NAME_RE,
    SERVER_SCRIPT_HINTS,
    _contains_absolute_path,
    _is_under,
    _read_bounded,
    _scan_dir_markers,
)

def _is_zero_arg_callable(fn: ast.FunctionDef) -> bool:
    args = fn.args
    if len(args.posonlyargs) + len(args.args) > len(args.defaults):
        return False
    return all(default is not None for default in args.kw_defaults)


def _node_imports_subdir(node: ast.stmt, subdir: str | None) -> bool:
    if not subdir:
        return False
    dotted = subdir.replace("/", ".")
    top = subdir.split("/", 1)[0]
    prefixes = {dotted, top}
    if isinstance(node, ast.ImportFrom):
        if node.level > 0:
            return True
        return bool(
            node.module
            and any(node.module == p or node.module.startswith(p + ".") for p in prefixes)
        )
    if isinstance(node, ast.Import):
        return any(
            alias.name == p or alias.name.startswith(p + ".")
            for alias in node.names
            for p in prefixes
        )
    return False


def _entry_imports_top_pkg(raw: bytes, top_pkg: str) -> bool:
    try:
        tree = ast.parse(raw.decode("utf-8-sig", errors="replace"))
    except (SyntaxError, RecursionError, ValueError):
        return False
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == top_pkg or node.module.startswith(top_pkg + "."):
                return True
        elif isinstance(node, ast.Import):
            if any(
                alias.name == top_pkg or alias.name.startswith(top_pkg + ".")
                for alias in node.names
            ):
                return True
    return False


def _parse_python_entry(raw: bytes, subdir: str | None) -> dict[str, Any]:
    """Statically inspect a Python entrypoint with stdlib AST (zero execution)."""
    text = raw.decode("utf-8-sig", errors="replace")
    has_health_route = '"/health"' in text or "'/health'" in text
    try:
        tree = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        return {
            "kind": "script",
            "app_var": None,
            "imports_subdir": False,
            "port": extract_python_entry_port(text, None),
            "has_health_route": has_health_route,
        }
    fastapi_vars: list[str] = []
    factory_funcs: set[str] = set()
    zero_arg_factories: list[str] = []
    imports_subdir = False
    for node in tree.body:
        if _node_imports_subdir(node, subdir):
            imports_subdir = True
        elif isinstance(node, ast.FunctionDef) and _func_creates_fastapi(node):
            factory_funcs.add(node.name)
            if _is_zero_arg_callable(node):
                zero_arg_factories.append(node.name)
        elif isinstance(node, ast.Assign):
            var = _assigned_fastapi_var(node, factory_funcs)
            if var:
                fastapi_vars.append(var)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            if _is_fastapi_call(node.value) or (
                isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id in factory_funcs
            ):
                fastapi_vars.append(node.target.id)
    port = extract_python_entry_port(text, tree)
    if fastapi_vars:
        return {
            "kind": "uvicorn",
            "app_var": fastapi_vars[-1],
            "imports_subdir": imports_subdir,
            "port": port,
            "has_health_route": has_health_route,
        }
    if zero_arg_factories:
        return {
            "kind": "uvicorn_factory",
            "app_var": zero_arg_factories[-1],
            "imports_subdir": imports_subdir,
            "port": port,
            "has_health_route": has_health_route,
        }
    return {
        "kind": "script",
        "app_var": None,
        "imports_subdir": imports_subdir,
        "port": port,
        "has_health_route": has_health_route,
    }


def _is_fastapi_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name) and func.id == "FastAPI":
        return True
    return isinstance(func, ast.Attribute) and func.attr == "FastAPI"


def _func_creates_fastapi(fn: ast.FunctionDef) -> bool:
    for child in ast.walk(fn):
        if _is_fastapi_call(child):
            return True
    return False


def _assigned_fastapi_var(node: ast.Assign, factories: set[str]) -> str | None:
    if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
        return None
    if _is_fastapi_call(node.value):
        return node.targets[0].id
    if isinstance(node.value, ast.Call):
        func = node.value.func
        if isinstance(func, ast.Name) and func.id in factories:
            return node.targets[0].id
    return None


def _parse_compose_services(text: str) -> list[dict[str, Any]]:
    """Classify Compose services using 4-layer structural evidence (zero substring false positives)."""
    return extract_compose_infra_hints(text)


def _extract_pyproject_deps(text: str) -> tuple[set[str], set[str]]:
    pkg_names: set[str] = set()
    managers: set[str] = set()
    try:
        doc = tomllib.loads(text)
    except ValueError:
        return pkg_names, managers
    tool = doc.get("tool") if isinstance(doc.get("tool"), dict) else {}
    if "uv" in tool:
        managers.add("uv")
    if "poetry" in tool:
        managers.add("poetry")
    proj = doc.get("project") if isinstance(doc.get("project"), dict) else {}
    dep_lists: list[Any] = []
    if isinstance(proj.get("dependencies"), list):
        dep_lists.append(proj["dependencies"])
    opt = proj.get("optional-dependencies")
    if isinstance(opt, dict):
        dep_lists.extend(val for val in opt.values() if isinstance(val, list))
    for items in dep_lists:
        for item in items:
            if isinstance(item, str) and (m := REQ_NAME_RE.match(item.strip())):
                pkg_names.add(re.sub(r"[-_.]+", "-", m.group(0)).lower())
    if proj and not managers:
        managers.add("pip")
    return pkg_names, managers


def _extract_python_deps(filename: str, raw: bytes) -> tuple[set[str], set[str], set[str]]:
    """Return (frameworks, infra_deps, package_managers) from pyproject/requirements."""
    frameworks: set[str] = set()
    infra: set[str] = set()
    text = raw.decode("utf-8-sig", errors="replace")
    if filename == "pyproject.toml":
        pkg_names, managers = _extract_pyproject_deps(text)
    else:
        managers = {"pip"}
        pkg_names = {
            re.sub(r"[-_.]+", "-", m.group(0)).lower()
            for line in text.splitlines()
            if (clean := line.split("#", 1)[0].strip())
            if (m := REQ_NAME_RE.match(clean))
        }
    for pkg in pkg_names:
        if pkg in PYTHON_FRAMEWORKS:
            frameworks.add(PYTHON_FRAMEWORKS[pkg])
        if pkg in PYTHON_INFRA_PACKAGES:
            infra.add(PYTHON_INFRA_PACKAGES[pkg])
    return frameworks, infra, managers


def _detect_js_package_manager(files: set[str], doc: dict[str, Any]) -> str:
    for lock_name, pm in JS_LOCKS:
        if lock_name in files:
            return pm
    raw_pm = doc.get("packageManager")
    if isinstance(raw_pm, str):
        prefix = raw_pm.partition("@")[0].strip().lower()
        if prefix in {"npm", "pnpm", "yarn"}:
            return prefix
    return "npm"


def _select_dev_script(scripts: dict[str, Any], deps: set[str]) -> tuple[str, str] | None:
    for key in DEV_SCRIPT_ORDER:
        val = scripts.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        cmd = val.strip()
        if key in ("dev", "serve"):
            return key, cmd
        low = cmd.lower()
        if any(h in low for h in SERVER_SCRIPT_HINTS) or bool(deps & (FRONTEND_DEPS | NODE_BACKEND_DEPS)):
            return key, cmd
    return None


def _explicit_vite_port(script_cmd: str) -> int | None:
    if re.search(r"[&|;<>`]", script_cmd):
        return None
    tokens = script_cmd.strip().split()
    if not tokens:
        return None
    if tokens[0] == "vite":
        start = 1
    elif len(tokens) >= 2 and (
        (tokens[0] == "vue-cli-service" and tokens[1] == "serve")
        or (tokens[0] == "next" and tokens[1] == "dev")
    ):
        start = 2
    else:
        return None
    for idx, tok in enumerate(tokens[start:], start=start):
        val: str | None = None
        if tok in ("--port", "-p") and idx + 1 < len(tokens):
            val = tokens[idx + 1]
        elif tok.startswith("--port="):
            val = tok.split("=", 1)[1]
        elif tok.startswith("-p="):
            val = tok.split("=", 1)[1]
        if val is not None:
            cleaned = val.strip("'\"")
            if cleaned.isdecimal():
                num = int(cleaned)
                if 1 <= num <= 65535:
                    return num
    return None


def _infer_js_port(script_cmd: str, deps: set[str], config_port: int | None) -> tuple[int, bool]:
    explicit = _explicit_vite_port(script_cmd)
    if explicit is not None:
        return explicit, True
    soft = extract_script_soft_port(script_cmd)
    if soft is not None:
        return soft, True
    if config_port is not None:
        return config_port, True
    low = script_cmd.lower()
    if "vite" in low or "vite" in deps:
        return 5173, False
    if "vue-cli-service" in low or "@vue/cli-service" in deps:
        return 8080, False
    if "astro" in low:
        return 4321, False
    return 3000, False


def _inspect_js_dir(
    root: Path,
    project_rel: str,
    sub_rel: str,
    markers: dict[str, Any],
    hashes: dict[str, str],
) -> dict[str, Any]:
    dir_rel = project_rel if sub_rel == "." else (sub_rel if project_rel == "." else f"{project_rel}/{sub_rel}")
    pkg_rel = "package.json" if dir_rel == "." else f"{dir_rel}/package.json"
    raw = _read_bounded(root, pkg_rel)
    if not raw:
        return {"services": [], "languages": set(), "frameworks": set(), "package_managers": set(), "proxy_ports": [], "pkg_name": None, "has_workspaces": False}
    hashes[pkg_rel] = hashlib.sha256(raw).hexdigest()
    try:
        doc = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except ValueError:
        return {"services": [], "languages": set(), "frameworks": set(), "package_managers": set(), "proxy_ports": [], "pkg_name": None, "has_workspaces": False}
    if not isinstance(doc, dict):
        return {"services": [], "languages": set(), "frameworks": set(), "package_managers": set(), "proxy_ports": [], "pkg_name": None, "has_workspaces": False}
    deps = set()
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        sec = doc.get(section)
        if isinstance(sec, dict):
            deps.update(str(k) for k in sec)
    langs = {"TypeScript"} if "typescript" in deps else {"JavaScript"}
    fws = {JS_FRAMEWORKS[d] for d in deps if d in JS_FRAMEWORKS}
    js_infra = {
        JS_INFRA_PACKAGES[d.lower()]
        for d in deps
        if d.lower() in JS_INFRA_PACKAGES
    }
    pm = _detect_js_package_manager(markers["files"], doc)
    scripts = doc.get("scripts") if isinstance(doc.get("scripts"), dict) else {}
    chosen = _select_dev_script(scripts, deps)
    config_port, proxy_ports = extract_js_config_ports(
        lambda rel: _read_bounded(root, rel), dir_rel, markers["files"], doc
    )
    services: list[dict[str, Any]] = []
    extra_signals: list[str] = []
    if chosen:
        script_name, script_cmd = chosen
        if _contains_absolute_path(script_cmd):
            extra_signals.append("SCRIPT_CONTAINS_HOST_PATH")
        else:
            is_fe = bool(deps & FRONTEND_DEPS) or any(
                k in script_cmd.lower() for k in ("vite", "vue-cli-service", "next", "nuxt", "react-scripts", "astro")
            )
            is_be = bool(deps & NODE_BACKEND_DEPS)
            kind = "FULLSTACK" if (is_fe and is_be) else ("FRONTEND" if is_fe else "BACKEND")
            port, port_explicit = _infer_js_port(script_cmd, deps, config_port)
            base = sub_rel.replace("/", "-")
            role = kind.lower()
            svc_name = (
                ("frontend" if kind == "FRONTEND" else "web")
                if sub_rel == "."
                else (base if base.casefold() == role or base.casefold().endswith("-" + role) else f"{base}-{role}")
            )
            services.append(
                {
                    "name": svc_name,
                    "service_kind": kind,
                    "relative_root": sub_rel,
                    "launch_profile_json": {
                        "kind": "package_script",
                        "executable": pm,
                        "script_name": script_name,
                        "script_command": script_cmd,
                        "script_sha256": hashlib.sha256(script_cmd.strip().encode("utf-8")).hexdigest(),
                        "port": port,
                        "shell": False,
                    },
                    "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
                    "has_node_modules": "node_modules" in markers["dirs"],
                    "_port_explicit": port_explicit,
                    "_source_dir": sub_rel,
                }
            )
    else:
        entry = next((n for n in NODE if n in markers["files"]), None)
        if entry:
            entry_rel = entry if dir_rel == "." else f"{dir_rel}/{entry}"
            entry_raw = _read_bounded(root, entry_rel)
            entry_port = (
                extract_node_entry_port(entry_raw.decode("utf-8-sig", errors="replace"))
                if entry_raw
                else None
            )
            is_node_be = bool(deps & NODE_BACKEND_DEPS) and not bool(deps & FRONTEND_DEPS)
            services.append(
                {
                    "name": f"{sub_rel.replace('/', '-')}-node" if sub_rel != "." else "node",
                    "service_kind": "BACKEND" if is_node_be else "FRONTEND",
                    "relative_root": sub_rel,
                    "launch_profile_json": {
                        "executable": "node",
                        "args": [entry],
                        "port": entry_port or 3000,
                        "shell": False,
                    },
                    "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
                    "_port_explicit": entry_port is not None,
                    "_source_dir": sub_rel,
                }
            )
    return {
        "services": services,
        "languages": langs,
        "frameworks": fws,
        "infra": js_infra,
        "source_label": "package.json" if sub_rel == "." else f"{sub_rel}/package.json",
        "package_managers": {pm},
        "proxy_ports": proxy_ports,
        "pkg_name": doc.get("name") if isinstance(doc.get("name"), str) else None,
        "has_workspaces": bool(doc.get("workspaces")) or "pnpm-workspace.yaml" in markers["files"],
        "extra_signals": extra_signals,
    }


def _peek_module_main_port(
    root: Path, dir_rel: str, files: set[str], hashes: dict[str, str]
) -> tuple[int | None, bool]:
    """Read sibling `__main__.py` (bounded) to extract CLI port default and server hint."""
    if "__main__.py" not in files:
        return None, False
    mrel = "__main__.py" if dir_rel == "." else f"{dir_rel}/__main__.py"
    raw = _read_bounded(root, mrel)
    if raw is None:
        return None, False
    hashes[mrel] = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8-sig", errors="replace")
    try:
        tree: ast.AST | None = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        tree = None
    port = extract_python_entry_port(text, tree)
    low = text.lower()
    is_server = any(
        tok in low for tok in ("uvicorn", "fastapi", "flask", "starlette", "aiohttp", "tornado", "serve(", ".run(")
    )
    return port, is_server


def _build_python_launch(
    parsed: dict[str, Any],
    script: str,
    sub_rel: str,
    effective_root: str,
) -> tuple[list[str], dict[str, Any]]:
    tcp_probe = {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2}
    http_probe = {"kind": "HTTP", "path": "/health", "interval_seconds": 5, "timeout_seconds": 2}
    if effective_root == ".":
        rel_from_cwd = sub_rel
    elif sub_rel == effective_root:
        rel_from_cwd = "."
    elif sub_rel.startswith(effective_root + "/"):
        rel_from_cwd = sub_rel[len(effective_root) + 1 :]
    else:
        rel_from_cwd = "."
    if parsed["kind"] in ("uvicorn", "uvicorn_factory") and parsed["app_var"]:
        mod_base = (
            f"{rel_from_cwd.replace('/', '.')}.{script[:-3]}"
            if rel_from_cwd != "."
            else script[:-3]
        )
        args = ["-m", "uvicorn", f"{mod_base}:{parsed['app_var']}"]
        if parsed["kind"] == "uvicorn_factory":
            args.append("--factory")
        return args, (http_probe if parsed.get("has_health_route") else tcp_probe)
    if parsed["kind"] == "module":
        mod_target = rel_from_cwd.replace("/", ".") if rel_from_cwd != "." else sub_rel.replace("/", ".")
        return ["-m", mod_target], tcp_probe
    script_arg = f"{rel_from_cwd}/{script}" if rel_from_cwd != "." else script
    return [script_arg], tcp_probe


def _is_python_backend_service(svc: dict[str, Any]) -> bool:
    return svc.get("service_kind") == "BACKEND" and (svc.get("launch_profile_json") or {}).get(
        "executable"
    ) in ("python", "python3")


def _service_matches_declared_target(svc: dict[str, Any], target_spec: dict[str, Any]) -> bool:
    args = (svc.get("launch_profile_json") or {}).get("args") or []
    kind = target_spec.get("kind")
    target = target_spec.get("target")
    if not isinstance(target, str) or not target:
        return False
    if kind == "uvicorn":
        return len(args) >= 3 and args[0] == "-m" and args[1] == "uvicorn" and args[2] == target
    if kind == "module":
        return args == ["-m", target]
    if kind == "script":
        return len(args) == 1 and str(args[0]).replace("\\", "/").lstrip("./") == target
    return False


def _collect_declared_python_targets(
    launch_hints: dict[str, Any], state: dict[str, Any]
) -> list[dict[str, Any]]:
    declared: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(item: dict[str, Any]) -> None:
        kind = str(item.get("kind") or "")
        target = str(item.get("target") or "")
        if not kind or not target or (kind, target) in seen:
            return
        seen.add((kind, target))
        declared.append(item)

    if launch_hints:
        if isinstance(launch_hints.get("uvicorn_target"), str) and launch_hints["uvicorn_target"]:
            _add(
                {
                    "kind": "uvicorn",
                    "target": launch_hints["uvicorn_target"],
                    "factory": bool(launch_hints.get("uvicorn_factory")),
                    "port": launch_hints.get("port"),
                }
            )
        elif isinstance(launch_hints.get("module"), str) and launch_hints["module"]:
            _add(
                {
                    "kind": "module",
                    "target": launch_hints["module"],
                    "factory": False,
                    "port": launch_hints.get("port"),
                }
            )
    root_df_targets = (state.get("dir_port_hints") or {}).get(".", {}).get("dockerfile_targets") or []
    for item in root_df_targets:
        _add(item)
    for item in state.get("compose_python_targets") or []:
        _add(item)
    return declared


def _match_service_to_declared(
    svc: dict[str, Any], declared: list[dict[str, Any]]
) -> tuple[int, dict[str, Any]] | None:
    for idx, spec in enumerate(declared):
        if _service_matches_declared_target(svc, spec):
            return idx, spec
    return None


def _apply_declared_python_targets(
    services: list[dict[str, Any]], hints: dict[str, Any], state: dict[str, Any]
) -> None:
    declared = _collect_declared_python_targets(hints, state)
    py_services = [svc for svc in services if _is_python_backend_service(svc)]
    if not py_services:
        return

    matched_by_id: dict[int, tuple[int, dict[str, Any]]] = {}
    matched_roots: set[str] = set()
    for svc in py_services:
        hit = _match_service_to_declared(svc, declared)
        if hit is None:
            continue
        matched_by_id[id(svc)] = hit
        matched_roots.add(str(svc.get("relative_root") or "."))
        spec = hit[1]
        if spec.get("port") is not None and not svc.get("_port_explicit"):
            svc["launch_profile_json"]["port"] = int(spec["port"])
            svc["_port_inferred"] = True

    # Prune unreferenced same-root sibling/legacy entrypoints when authoritative manifests
    # explicitly declare active Python entrypoint(s) for that root.
    if matched_roots:
        kept: list[dict[str, Any]] = []
        for svc in services:
            if (
                _is_python_backend_service(svc)
                and str(svc.get("relative_root") or ".") in matched_roots
                and id(svc) not in matched_by_id
                and not svc.get("_has_own_manifest")
            ):
                continue
            kept.append(svc)
        services[:] = kept

    # Promote matched services to the front in declared priority order.
    if matched_by_id:
        matched_svcs = [svc for svc in services if id(svc) in matched_by_id]
        matched_svcs.sort(key=lambda s: matched_by_id[id(s)][0])
        others = [svc for svc in services if id(svc) not in matched_by_id]
        services[:] = [*matched_svcs, *others]

    # Single-Python-service launch-script port fallback when script omitted explicit target.
    hint_port = hints.get("port") if hints else None
    remaining_py = [svc for svc in services if _is_python_backend_service(svc)]
    if hint_port is not None and len(remaining_py) == 1:
        sole = remaining_py[0]
        if not sole.get("_port_explicit") and not sole.get("_port_inferred"):
            sole["launch_profile_json"]["port"] = hint_port
            sole["_port_inferred"] = True


def _resolve_python_effective_root(
    sub_rel: str,
    parsed: dict[str, Any],
    root_markers: dict[str, Any],
    sub_markers: dict[str, Any],
    *,
    entry_raw: bytes | None = None,
    parent_rel: str | None = None,
    parent_markers: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], str]:
    """Return (effective_root, env_sub_markers, env_sub_rel) for depth-1 or depth-2 Python services."""
    sub_has_own_manifest = bool({"pyproject.toml", "requirements.txt"} & sub_markers["files"]) or sub_markers["has_venv"]
    root_has_manifest = bool({"pyproject.toml", "requirements.txt"} & root_markers["files"]) or root_markers["has_venv"]
    if parent_rel and parent_markers is not None:
        parent_has_manifest = (
            bool({"pyproject.toml", "requirements.txt"} & parent_markers["files"])
            or parent_markers["has_venv"]
        )
        imports_parent = bool(entry_raw and _entry_imports_top_pkg(entry_raw, parent_rel))
        if parent_has_manifest and not imports_parent:
            return parent_rel, parent_markers, parent_rel
        return ".", (parent_markers if parent_markers["has_venv"] else sub_markers), (
            parent_rel if parent_markers["has_venv"] else sub_rel
        )
    run_from_root = sub_rel != "." and (
        parsed["imports_subdir"]
        or parsed["kind"] == "module"
        or (root_has_manifest and not sub_has_own_manifest)
    )
    return ("." if run_from_root else sub_rel), sub_markers, sub_rel


def _inspect_python_dir(
    root: Path,
    project_rel: str,
    sub_rel: str,
    root_markers: dict[str, Any],
    sub_markers: dict[str, Any],
    managers: set[str],
    has_python_deps: bool,
    hashes: dict[str, str],
    *,
    external_venv_paths: list[Path] | tuple[Path, ...] = (),
    parent_rel: str | None = None,
    parent_markers: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    dir_rel = project_rel if sub_rel == "." else (sub_rel if project_rel == "." else f"{project_rel}/{sub_rel}")
    script = next((n for n in PYTHON if n in sub_markers["files"]), None)
    main_port, main_is_server = _peek_module_main_port(root, dir_rel, sub_markers["files"], hashes)
    entry_raw: bytes | None = None
    is_valid_pkg = (
        sub_rel != "."
        and "__init__.py" in sub_markers["files"]
        and all(part.isidentifier() for part in sub_rel.split("/"))
    )
    if script:
        file_rel = script if dir_rel == "." else f"{dir_rel}/{script}"
        entry_raw = _read_bounded(root, file_rel)
        if entry_raw is None:
            return []
        hashes[file_rel] = hashlib.sha256(entry_raw).hexdigest()
        parsed = _parse_python_entry(entry_raw, sub_rel if sub_rel != "." else None)
        if parsed["port"] is None and main_port is not None:
            parsed["port"] = main_port
        # A package entrypoint with relative imports and a server __main__.py cannot run as a bare script.
        if parsed["kind"] == "script" and parsed["imports_subdir"] and is_valid_pkg and main_is_server:
            parsed["kind"] = "module"
    elif is_valid_pkg and main_is_server:
        script = "__main__.py"
        entry_raw = _read_bounded(root, f"{dir_rel}/__main__.py")
        parsed = {"kind": "module", "app_var": None, "imports_subdir": True, "port": main_port}
    else:
        return []
    effective_root, env_sub_markers, env_sub_rel = _resolve_python_effective_root(
        sub_rel,
        parsed,
        root_markers,
        sub_markers,
        entry_raw=entry_raw,
        parent_rel=parent_rel,
        parent_markers=parent_markers,
    )
    req_sub_rel = parent_rel if (parent_rel and parent_markers is not None) else sub_rel
    req_sub_files = parent_markers["files"] if (parent_rel and parent_markers is not None) else sub_markers["files"]
    reqs = collect_project_python_requirements(
        lambda rel: _read_bounded(root, rel),
        project_rel,
        root_markers["files"],
        root_markers["dirs"],
        req_sub_rel,
        req_sub_files,
        entry_raw,
    )
    core_reqs = collect_entry_core_requirements(
        root_markers["files"],
        root_markers["dirs"],
        sub_rel,
        entry_raw,
    )
    project_folder = jailed(root, project_rel)
    py_env, env_conf, env_match = match_python_environment(
        project_folder,
        root_markers,
        env_sub_markers,
        env_sub_rel,
        managers,
        has_python_deps,
        reqs,
        external_venv_paths=external_venv_paths,
        core_requirements=core_reqs,
    )
    args, probe_spec = _build_python_launch(parsed, script, sub_rel, effective_root)
    profile: dict[str, Any] = {
        "executable": "python",
        "args": args,
        "port": parsed["port"] or 8000,
        "shell": False,
    }
    if py_env["kind"] != "host_default":
        profile["python_env"] = py_env
    leaf = sub_rel.rsplit("/", 1)[-1]
    svc_name = "backend" if leaf in (".", "api", "backend", "server", "app") else f"{sub_rel.replace('/', '-')}-python"
    detected_fws = ["FastAPI"] if parsed["kind"] in ("uvicorn", "uvicorn_factory") else []
    own_markers = parent_markers if (parent_rel and parent_markers is not None) else sub_markers
    has_own_manifest = sub_rel != "." and (
        bool({"pyproject.toml", "requirements.txt"} & own_markers["files"]) or own_markers["has_venv"]
    )
    return [
        {
            "name": svc_name,
            "service_kind": "BACKEND",
            "relative_root": effective_root,
            "launch_profile_json": profile,
            "health_probe_json": probe_spec,
            "env_confidence": env_conf,
            "env_match": env_match,
            "_port_explicit": parsed["port"] is not None,
            "_source_dir": sub_rel,
            "_detected_frameworks": detected_fws,
            "_has_own_manifest": has_own_manifest,
        }
    ]


def _add_infra(
    deps: list[dict[str, Any]], seen: set[str], name: str, kind: str, source: str
) -> None:
    key = name.lower()
    if key not in seen:
        seen.add(key)
        deps.append({"name": name, "kind": kind, "source": source})


def _scan_manifests_into(
    root: Path,
    dir_rel: str,
    prefix: str,
    files: set[str],
    state: dict[str, Any],
    *,
    include_compose: bool,
) -> None:
    hashes = state["hashes"]
    for fname in sorted(files):
        if len(hashes) >= PER_PROJECT_MAX_FILES:
            break
        frel = fname if dir_rel == "." else f"{dir_rel}/{fname}"
        source_label = f"{prefix}{fname}"
        if fname == "pyproject.toml" or (fname.startswith("requirements") and fname.endswith(".txt")):
            raw = _read_bounded(root, frel)
            if raw is None:
                continue
            hashes[frel] = hashlib.sha256(raw).hexdigest()
            state["languages"].add("Python")
            fws, infras, pms = _extract_python_deps(fname, raw)
            state["frameworks"].update(fws)
            state["package_managers"].update(pms)
            for inf in sorted(infras):
                _add_infra(state["external_deps"], state["seen_infra"], inf, "PYTHON_DEPENDENCY", source_label)
        elif include_compose and any(
            fnmatchcase(fname.lower(), pat) for pat in ("docker-compose*.y*ml", "compose*.y*ml")
        ):
            raw = _read_bounded(root, frel)
            if raw is None:
                continue
            hashes[frel] = hashlib.sha256(raw).hexdigest()
            compose_text = raw.decode("utf-8-sig", errors="replace")
            for item in _parse_compose_services(compose_text):
                _add_infra(state["external_deps"], state["seen_infra"], item["name"], item["kind"], source_label)
            for app_svc, app_port in extract_compose_app_ports(compose_text, INFRA_SERVICES):
                state["compose_app_ports"].append((app_svc, app_port))
            state["compose_python_targets"].extend(
                extract_compose_python_targets(compose_text, INFRA_SERVICES)
            )
    dir_key = prefix.rstrip("/") if prefix else "."
    state["dir_port_hints"][dir_key] = scan_dir_port_hints(
        lambda rel: _read_bounded(root, rel), dir_rel, files, hashes, PER_PROJECT_MAX_FILES
    )


def _merge_js_into(js_info: dict[str, Any], state: dict[str, Any]) -> None:
    state["services"].extend(js_info["services"])
    state["languages"].update(js_info["languages"])
    state["frameworks"].update(js_info["frameworks"])
    state["package_managers"].update(js_info["package_managers"])
    src_label = str(js_info.get("source_label") or "package.json")
    for inf in sorted(js_info.get("infra") or ()):
        _add_infra(state["external_deps"], state["seen_infra"], inf, "NODE_DEPENDENCY", src_label)
    for port in js_info.get("proxy_ports") or []:
        if port not in state["proxy_ports"]:
            state["proxy_ports"].append(port)
    if js_info.get("has_workspaces"):
        state["has_workspaces"] = True
    for sig in js_info.get("extra_signals") or []:
        if sig not in state["extra_signals"]:
            state["extra_signals"].append(sig)


def _inspect_depth2_python_subdirs(
    root: Path,
    project_rel: str,
    dname: str,
    root_markers: dict[str, Any],
    sub_markers: dict[str, Any],
    excluded: set[str],
    sub_has_py: bool,
    state: dict[str, Any],
    external_venv_paths: list[Path] | tuple[Path, ...],
) -> None:
    """Structurally inspect depth-2 workspace packages (<dir>/<pkg>/...)."""
    if "package.json" in sub_markers["files"] and not sub_has_py:
        return
    # Do not split internal submodules of a single Python package (e.g. litellm/<subpkg>/main.py).
    if "__init__.py" in sub_markers["files"] and dname.casefold() != "src":
        return
    is_ws_group = dname.casefold() in {"apps", "packages", "services", "agents", "servers", "python"}
    scanned = 0
    for child_name in sorted(sub_markers["dirs"], key=str.casefold):
        if scanned >= 16 or len(state["hashes"]) >= PER_PROJECT_MAX_FILES:
            break
        low = child_name.casefold()
        if (
            child_name.startswith(".")
            or low in SKIP
            or low in INTERNAL_CODE_DIRS
            or low in AUXILIARY_DIR_TOKENS
        ):
            continue
        nested_sub = f"{dname}/{child_name}"
        full_rel = nested_sub if project_rel == "." else f"{project_rel}/{nested_sub}"
        if any(_is_under(full_rel, ex) for ex in excluded):
            continue
        try:
            nested_path = jailed(root, full_rel)
        except ValueError:
            continue
        scanned += 1
        nested_markers = _scan_dir_markers(nested_path)
        if nested_markers["has_git"]:
            continue
        if is_ws_group:
            _scan_manifests_into(
                root, full_rel, f"{nested_sub}/", nested_markers["files"], state, include_compose=False
            )
            if "package.json" in nested_markers["files"]:
                _merge_js_into(
                    _inspect_js_dir(root, project_rel, nested_sub, nested_markers, state["hashes"]),
                    state,
                )
        nested_has_py = sub_has_py or bool(
            {"pyproject.toml", "requirements.txt"} & nested_markers["files"]
        )
        nested_py = _inspect_python_dir(
            root,
            project_rel,
            nested_sub,
            root_markers,
            nested_markers,
            state["package_managers"],
            nested_has_py,
            state["hashes"],
            external_venv_paths=external_venv_paths,
            parent_rel=dname if not bool({"pyproject.toml", "requirements.txt"} & nested_markers["files"]) else None,
            parent_markers=sub_markers if not bool({"pyproject.toml", "requirements.txt"} & nested_markers["files"]) else None,
        )
        if nested_py:
            state["languages"].add("Python")
            state["services"].extend(nested_py)


def _inspect_service_subdir(
    root: Path,
    project_rel: str,
    dname: str,
    root_markers: dict[str, Any],
    excluded: set[str],
    has_root_py_deps: bool,
    state: dict[str, Any],
    external_venv_paths: list[Path] | tuple[Path, ...] = (),
) -> None:
    sub_rel = dname if project_rel == "." else f"{project_rel}/{dname}"
    if any(_is_under(sub_rel, ex) for ex in excluded):
        return
    try:
        sub_path = jailed(root, sub_rel)
    except ValueError:
        return
    sub_markers = _scan_dir_markers(sub_path)
    if sub_markers["has_git"]:
        return
    for vdir in sub_markers["venv_dirs"]:
        state["subdir_venvs"].append(f"{dname}/{vdir}")
    _scan_manifests_into(
        root,
        sub_rel,
        f"{dname}/",
        sub_markers["files"],
        state,
        include_compose=(dname.casefold() in {"docker", "containers"}),
    )
    if "package.json" in sub_markers["files"]:
        _merge_js_into(_inspect_js_dir(root, project_rel, dname, sub_markers, state["hashes"]), state)
    sub_has_py = has_root_py_deps or bool({"pyproject.toml", "requirements.txt"} & sub_markers["files"])
    sub_py = _inspect_python_dir(
        root,
        project_rel,
        dname,
        root_markers,
        sub_markers,
        state["package_managers"],
        sub_has_py,
        state["hashes"],
        external_venv_paths=external_venv_paths,
    )
    if sub_py:
        state["languages"].add("Python")
        state["services"].extend(sub_py)
    else:
        _inspect_depth2_python_subdirs(
            root,
            project_rel,
            dname,
            root_markers,
            sub_markers,
            excluded,
            sub_has_py,
            state,
            external_venv_paths,
        )

