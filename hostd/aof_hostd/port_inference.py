"""Bounded, read-only, zero-execution static port inference for local project discovery.

Never reads secret `.env` files (only `.env.example` / `.env.sample` / `.env.template`),
never executes repository code, and uses stdlib only.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
from collections.abc import Callable
from typing import Any

ENV_TEMPLATE_FILES = (".env.example", ".env.sample", ".env.template")
VITE_CONFIG_FILES = ("vite.config.ts", "vite.config.js", "vite.config.mjs", "vite.config.cjs")
VUE_CONFIG_FILES = ("vue.config.ts", "vue.config.js", "vue.config.mjs", "vue.config.cjs")
NUXT_CONFIG_FILES = ("nuxt.config.ts", "nuxt.config.js", "nuxt.config.mjs", "nuxt.config.cjs")
NEXT_CONFIG_FILES = ("next.config.ts", "next.config.mjs", "next.config.js", "next.config.cjs")

BACKEND_ENV_KEYS = (
    "BACKEND_PORT",
    "API_PORT",
    "SERVER_PORT",
    "APP_PORT",
    "UVICORN_PORT",
    "FLASK_RUN_PORT",
)
FRONTEND_ENV_KEYS = (
    "VITE_PORT",
    "FRONTEND_PORT",
    "WEB_PORT",
    "UI_PORT",
    "CLIENT_PORT",
)
PROXY_URL_ENV_PREFIXES = (
    "VITE_API",
    "VITE_BACKEND",
    "NEXT_PUBLIC_API",
    "NEXT_PUBLIC_BACKEND",
    "REACT_APP_API",
    "REACT_APP_BACKEND",
    "API_BASE_URL",
    "API_URL",
    "BACKEND_URL",
)
PYTHON_PORT_CONST_NAMES = frozenset(
    {"PORT", "APP_PORT", "API_PORT", "BACKEND_PORT", "SERVER_PORT", "UVICORN_PORT", "DEFAULT_PORT"}
)
SERVER_RUN_CALLEES = frozenset({"run", "serve"})

_LOCAL_URL_PORT_RE = re.compile(
    r"(?:https?|wss?)://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):(\d{2,5})(?=[/'\"`\s,)}\]]|$)",
    re.IGNORECASE,
)
_JS_CONST_PORT_RE = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:Number\([^)]*\)\s*(?:\|\||\?\?)\s*|process\.env\.[A-Za-z0-9_]+\s*(?:\|\||\?\?)\s*)?['\"]?(\d{2,5})['\"]?"
)
_JS_PORT_PROP_RE = re.compile(
    r"\bport\s*:\s*(?:(?:Number|parseInt)\([^)]*\)\s*(?:\|\||\?\?)\s*|[^,\n}{;]{0,60}?(?:\|\||\?\?)\s*)?['\"]?(\d{2,5})['\"]?"
)
_JS_PORT_VAR_PROP_RE = re.compile(r"\bport\s*:\s*([A-Za-z_]\w*)\b")
_NODE_LISTEN_PORT_RE = re.compile(
    r"\.listen\s*\(\s*(?:(?:Number|parseInt)\([^)]*\)\s*(?:\|\||\?\?)\s*|process\.env\.[A-Za-z0-9_]+\s*(?:\|\||\?\?)\s*)?['\"]?(\d{2,5})['\"]?"
)
_NODE_LISTEN_VAR_RE = re.compile(r"\.listen\s*\(\s*([A-Za-z_]\w*)\b")
_UVICORN_FALLBACK_RE = re.compile(
    r"(?:uvicorn|app|socketio)\.run\([^)]{0,300}?\bport\s*=\s*(\d{2,5})", re.S
)
_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_COMPOSE_PORT_RE = re.compile(
    r"(?:^|:)(?:\$\{[A-Za-z_]\w*:?-(\d{2,5})\}|(\d{2,5})):(\d{2,5})(?:/[a-z]+)?$",
    re.IGNORECASE,
)
_SCRIPT_ENV_PORT_RE = re.compile(r"^(?:cross-env\s+)?(?:[A-Za-z_]\w*=[^\s]+\s+)*PORT=(\d{2,5})\b")
_ASGI_TARGET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_.]*$")
_MOD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_NON_APP_MODULES = frozenset({"pip", "venv", "pytest", "ruff", "mypy", "alembic", "uvicorn", "gunicorn"})
_SERVER_VALUE_FLAGS = frozenset(
    {
        "--host",
        "--port",
        "-p",
        "--workers",
        "-w",
        "--bind",
        "-b",
        "--worker-class",
        "-k",
        "--log-level",
        "--env-file",
        "--app-dir",
        "--root-path",
        "--timeout",
        "--chdir",
        "--config",
        "-c",
    }
)


def valid_port(raw: Any) -> int | None:
    """Return a valid TCP port int (1..65535) or None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 1 <= raw <= 65535 else None
    if isinstance(raw, str):
        cleaned = raw.strip().strip("'\"")
        if cleaned.isdecimal():
            num = int(cleaned)
            return num if 1 <= num <= 65535 else None
    return None


def _is_env_get_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in ("getenv", "get"):
        return True
    return isinstance(func, ast.Name) and func.id == "getenv"


def _eval_ast_port(node: ast.AST | None, constants: dict[str, int]) -> int | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant):
        return valid_port(node.value)
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        for val in reversed(node.values):
            found = _eval_ast_port(val, constants)
            if found is not None:
                return found
        return None
    if isinstance(node, ast.Call):
        return _eval_ast_call_port(node, constants)
    return None


def _eval_ast_call_port(node: ast.Call, constants: dict[str, int]) -> int | None:
    func = node.func
    if isinstance(func, ast.Name) and func.id == "int" and node.args:
        return _eval_ast_port(node.args[0], constants)
    if _is_env_get_call(node):
        if len(node.args) >= 2:
            return _eval_ast_port(node.args[1], constants)
        for kw in node.keywords:
            if kw.arg == "default":
                return _eval_ast_port(kw.value, constants)
    return None


def _collect_python_port_constants(nodes: list[ast.stmt]) -> dict[str, int]:
    constants: dict[str, int] = {}
    for stmt in nodes:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            val = _eval_ast_port(stmt.value, constants)
            if val is not None:
                constants[stmt.targets[0].id] = val
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            val = _eval_ast_port(stmt.value, constants)
            if val is not None:
                constants[stmt.target.id] = val
    return constants


def _is_run_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in SERVER_RUN_CALLEES:
        return True
    return isinstance(func, ast.Name) and func.id in SERVER_RUN_CALLEES


def _extract_argparse_port_default(tree: ast.AST, constants: dict[str, int]) -> int | None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "add_argument"):
            continue
        flags = [
            arg.value
            for arg in node.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        ]
        if "--port" in flags or "-p" in flags:
            for kw in node.keywords:
                if kw.arg == "default":
                    found = _eval_ast_port(kw.value, constants)
                    if found is not None:
                        return found
    return None


def extract_python_entry_port(text: str, tree: ast.AST | None) -> int | None:
    """Statically extract an explicit or env-default backend port from a Python entrypoint."""
    if isinstance(tree, ast.Module):
        constants = _collect_python_port_constants(tree.body)
        for stmt in tree.body:
            if isinstance(stmt, ast.If):
                constants.update(_collect_python_port_constants(stmt.body))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _is_run_call(node):
                for kw in node.keywords:
                    if kw.arg == "port":
                        found = _eval_ast_port(kw.value, constants)
                        if found is not None:
                            return found
        arg_port = _extract_argparse_port_default(tree, constants)
        if arg_port is not None:
            return arg_port
        for name in ("UVICORN_PORT", "BACKEND_PORT", "API_PORT", "SERVER_PORT", "APP_PORT", "PORT", "DEFAULT_PORT"):
            if name in constants:
                return constants[name]
    match = _UVICORN_FALLBACK_RE.search(text)
    return valid_port(match.group(1)) if match else None


def extract_node_entry_port(text: str) -> int | None:
    """Statically extract a listen/env-default port from a Node entrypoint file."""
    constants: dict[str, int] = {}
    for m in _JS_CONST_PORT_RE.finditer(text):
        p = valid_port(m.group(2))
        if p is not None:
            constants[m.group(1)] = p
    m_listen = _NODE_LISTEN_PORT_RE.search(text)
    if m_listen:
        return valid_port(m_listen.group(1))
    m_var = _NODE_LISTEN_VAR_RE.search(text)
    if m_var and m_var.group(1) in constants:
        return constants[m_var.group(1)]
    for name in ("PORT", "SERVER_PORT", "API_PORT", "BACKEND_PORT", "APP_PORT"):
        if name in constants:
            return constants[name]
    return None


def _extract_js_object_block(text: str, key: str) -> str | None:
    """Return the brace-balanced body of `key: { ... }` (excluding outer braces)."""
    m = re.search(rf"\b{re.escape(key)}\s*:\s*\{{", text)
    if not m:
        return None
    start = m.end()
    depth = 1
    idx = start
    quote: str | None = None
    limit = min(len(text), start + 16384)
    while idx < limit and depth > 0:
        ch = text[idx]
        if quote:
            if ch == "\\" and idx + 1 < limit:
                idx += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:idx]
        idx += 1
    return None


def _strip_nested_braces(block: str) -> str:
    """Remove inner `{...}` blocks so top-level properties like `port:` are matched accurately."""
    out: list[str] = []
    depth = 0
    for ch in block:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _extract_block_port(full_text: str, block_key: str) -> int | None:
    block = _extract_js_object_block(full_text, block_key)
    if not block:
        return None
    flat = _strip_nested_braces(block)
    m_num = _JS_PORT_PROP_RE.search(flat)
    if m_num:
        return valid_port(m_num.group(1))
    m_var = _JS_PORT_VAR_PROP_RE.search(flat)
    if m_var:
        constants = {
            m.group(1): p
            for m in _JS_CONST_PORT_RE.finditer(full_text)
            if (p := valid_port(m.group(2))) is not None
        }
        return constants.get(m_var.group(1))
    return None


def _extract_local_proxy_ports(text: str, exclude_port: int | None = None) -> list[int]:
    ports: list[int] = []
    for m in _LOCAL_URL_PORT_RE.finditer(text):
        p = valid_port(m.group(1))
        if p is not None and p != exclude_port and p not in ports:
            ports.append(p)
    return ports


def extract_js_config_ports(
    read_file: Callable[[str], bytes | None],
    dir_rel: str,
    files: set[str],
    pkg_doc: dict[str, Any],
) -> tuple[int | None, list[int]]:
    """Return `(frontend_port, proxy_target_ports)` from bounded JS framework configs."""
    frontend_port: int | None = None
    proxy_ports: list[int] = []

    def _add_proxies(candidates: list[int]) -> None:
        for p in candidates:
            if p != frontend_port and p not in proxy_ports:
                proxy_ports.append(p)

    config_specs = (
        (VITE_CONFIG_FILES, "server", "proxy"),
        (VUE_CONFIG_FILES, "devServer", "proxy"),
        (NUXT_CONFIG_FILES, "devServer", None),
        (NEXT_CONFIG_FILES, None, None),
    )
    for cfg_names, server_key, proxy_key in config_specs:
        for cfg in cfg_names:
            if cfg not in files:
                continue
            rel = cfg if dir_rel == "." else f"{dir_rel}/{cfg}"
            raw = read_file(rel)
            if not raw:
                continue
            text = raw.decode("utf-8-sig", errors="replace")
            if server_key and frontend_port is None:
                frontend_port = _extract_block_port(text, server_key)
            proxy_scope = _extract_js_object_block(text, proxy_key) if proxy_key else None
            found_proxies = _extract_local_proxy_ports(proxy_scope, frontend_port) if proxy_scope else []
            if not found_proxies:
                found_proxies = _extract_local_proxy_ports(text, frontend_port)
            _add_proxies(found_proxies)
            break

    raw_proxy = pkg_doc.get("proxy")
    if isinstance(raw_proxy, str):
        _add_proxies(_extract_local_proxy_ports(raw_proxy, frontend_port))
    return frontend_port, proxy_ports


def extract_script_soft_port(script_cmd: str) -> int | None:
    """Extract non-F04 script ports (e.g. `PORT=5175 vite`, `nuxt dev -p 3005`, `astro dev --port 4322`)."""
    if re.search(r"[&|;<>`]", script_cmd):
        return None
    m_env = _SCRIPT_ENV_PORT_RE.match(script_cmd.strip())
    if m_env:
        return valid_port(m_env.group(1))
    tokens = script_cmd.strip().split()
    if len(tokens) < 3:
        return None
    head = (tokens[0].lower(), tokens[1].lower())
    if head not in {("nuxt", "dev"), ("astro", "dev"), ("svelte-kit", "dev"), ("webpack", "serve")}:
        return None
    for idx, tok in enumerate(tokens[2:], start=2):
        val: str | None = None
        if tok in ("--port", "-p") and idx + 1 < len(tokens):
            val = tokens[idx + 1]
        elif tok.startswith(("--port=", "-p=")):
            val = tok.split("=", 1)[1]
        if val is not None:
            p = valid_port(val)
            if p is not None:
                return p
    return None


def extract_env_template_ports(text: str) -> dict[str, Any]:
    """Extract strictly numeric port hints from safe `.env.example`/`.sample`/`.template` files."""
    backend_port: int | None = None
    frontend_port: int | None = None
    generic_port: int | None = None
    proxy_ports: list[int] = []
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        clean = raw_line.strip()
        if not clean or clean.startswith("#"):
            continue
        m = _ENV_LINE_RE.match(clean)
        if not m:
            continue
        key = m.group(1).upper()
        val = m.group(2).split(" #", 1)[0].strip().strip("'\"")
        values[key] = val
    for key in BACKEND_ENV_KEYS:
        if key in values and (p := valid_port(values[key])) is not None:
            backend_port = p
            break
    for key in FRONTEND_ENV_KEYS:
        if key in values and (p := valid_port(values[key])) is not None:
            frontend_port = p
            break
    if "PORT" in values:
        generic_port = valid_port(values["PORT"])
    for key, val in values.items():
        if any(key.startswith(pref) for pref in PROXY_URL_ENV_PREFIXES):
            for p in _extract_local_proxy_ports(val):
                if p not in proxy_ports:
                    proxy_ports.append(p)
    return {
        "backend_port": backend_port,
        "frontend_port": frontend_port,
        "generic_port": generic_port,
        "proxy_ports": proxy_ports,
    }


def extract_dockerfile_expose_port(text: str) -> int | None:
    """Return the first valid EXPOSE port in a Dockerfile."""
    joined = re.sub(r"\\\r?\n", " ", text)
    for raw_line in joined.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line.upper().startswith("EXPOSE "):
            continue
        for tok in line[7:].split():
            port = valid_port(tok.split("/", 1)[0])
            if port is not None:
                return port
    return None


def _split_command_tokens(raw: str) -> list[str]:
    cleaned = raw.strip()
    if not cleaned:
        return []
    if cleaned.startswith("[") and cleaned.endswith("]"):
        try:
            loaded = json.loads(cleaned)
            if isinstance(loaded, list):
                return [str(item).strip() for item in loaded if isinstance(item, (str, int, float)) and str(item).strip()]
        except ValueError:
            pass
        inner = cleaned[1:-1].strip()
        if not inner:
            return []
        return [part.strip().strip("'\"") for part in inner.split(",") if part.strip().strip("'\"")]
    try:
        return shlex.split(cleaned, comments=False, posix=True)
    except ValueError:
        return cleaned.split()


def _extract_port_from_tokens(tokens: list[str]) -> int | None:
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        if low in ("--port", "-p") and idx + 1 < len(tokens):
            if (p := valid_port(tokens[idx + 1])) is not None:
                return p
        elif low.startswith(("--port=", "-p=")):
            if (p := valid_port(tok.split("=", 1)[1])) is not None:
                return p
        elif low in ("--bind", "-b") and idx + 1 < len(tokens):
            bind_val = tokens[idx + 1].rsplit(":", 1)[-1]
            if (p := valid_port(bind_val)) is not None:
                return p
        elif low.startswith(("--bind=", "-b=")):
            bind_val = tok.split("=", 1)[1].rsplit(":", 1)[-1]
            if (p := valid_port(bind_val)) is not None:
                return p
    return None


def _is_python_exec_token(tok: str) -> bool:
    base = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base in ("python", "python3", "python.exe", "python3.exe") or bool(
        re.fullmatch(r"python3?\.\d+(?:\.exe)?", base)
    )


def _strip_command_wrappers(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        low = tok.lower()
        if low in ("exec", "env") or ("=" in tok and not tok.startswith("-")):
            idx += 1
            continue
        if low in ("uv", "poetry", "pdm", "pipenv") and idx + 1 < len(tokens) and tokens[idx + 1].lower() == "run":
            idx += 2
            continue
        break
    return tokens[idx:]


def _find_asgi_target_token(tokens: list[str]) -> str | None:
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        low = tok.lower()
        if low in _SERVER_VALUE_FLAGS:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        if _ASGI_TARGET_RE.fullmatch(tok):
            return tok
    return None


def _parse_python_command_tokens(tokens: list[str]) -> dict[str, Any] | None:
    cleaned = _strip_command_wrappers(tokens)
    if not cleaned:
        return None
    port = _extract_port_from_tokens(cleaned)
    first_base = cleaned[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if first_base in ("uvicorn", "uvicorn.exe", "gunicorn", "gunicorn.exe"):
        target = _find_asgi_target_token(cleaned[1:])
        if target:
            return {"kind": "uvicorn", "target": target, "factory": "--factory" in cleaned[1:], "port": port}
        return None
    if not _is_python_exec_token(cleaned[0]) or len(cleaned) < 2:
        return None
    rest = cleaned[1:]
    if rest[0] == "-m" and len(rest) >= 2:
        mod = rest[1]
        if mod.lower() in ("uvicorn", "gunicorn"):
            target = _find_asgi_target_token(rest[2:])
            if target:
                return {"kind": "uvicorn", "target": target, "factory": "--factory" in rest[2:], "port": port}
            return None
        if mod.lower() not in _NON_APP_MODULES and _MOD_NAME_RE.fullmatch(mod):
            return {"kind": "module", "target": mod, "factory": False, "port": port}
        return None
    script_tok = next((t for t in rest if not t.startswith("-")), None)
    if script_tok and script_tok.lower().endswith(".py"):
        norm = script_tok.replace("\\", "/").lstrip("./")
        return {"kind": "script", "target": norm, "factory": False, "port": port}
    return None


def extract_dockerfile_python_targets(text: str) -> list[dict[str, Any]]:
    """Extract Python/ASGI entrypoint target and port from the final stage of a Dockerfile."""
    joined = re.sub(r"\\\r?\n", " ", text)
    entrypoint_tokens: list[str] = []
    cmd_tokens: list[str] = []
    for raw_line in joined.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        upper = line.upper()
        if upper.startswith("FROM "):
            entrypoint_tokens, cmd_tokens = [], []
        elif upper.startswith("ENTRYPOINT ") or upper.startswith("ENTRYPOINT\t"):
            entrypoint_tokens = _split_command_tokens(line[10:])
            cmd_tokens = []
        elif upper.startswith("CMD ") or upper.startswith("CMD\t"):
            cmd_tokens = _split_command_tokens(line[3:])
    combined = [*entrypoint_tokens, *cmd_tokens]
    parsed = _parse_python_command_tokens(combined) if combined else None
    return [parsed] if parsed else []


def _record_python_target(
    results: list[dict[str, Any]], seen: set[tuple[str, str]], tokens: list[str]
) -> None:
    parsed = _parse_python_command_tokens(tokens)
    if not parsed:
        return
    key = (parsed["kind"], parsed["target"])
    if key not in seen:
        seen.add(key)
        results.append(parsed)


def _iter_compose_service_blocks(
    text: str, infra_services: frozenset[str]
) -> list[list[tuple[int, str]]]:
    """Yield `(indent, stripped_content)` lines per non-infrastructure Compose service."""
    blocks: list[list[tuple[int, str]]] = []
    in_services = False
    service_indent: int | None = None
    current_lines: list[tuple[int, str]] | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.split("#", 1)[0].rstrip()
        content = stripped.strip()
        if not content:
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        if indent == 0:
            in_services = content == "services:"
            service_indent, current_lines = None, None
            continue
        if not in_services:
            continue
        if service_indent is None and content.endswith(":"):
            service_indent = indent
        if indent == service_indent and content.endswith(":"):
            name = content[:-1].strip().strip("'\"")
            if any(tok in name.lower() for tok in infra_services):
                current_lines = None
            else:
                current_lines = []
                blocks.append(current_lines)
        elif current_lines is not None:
            current_lines.append((indent, content))
    return blocks


def _extract_service_block_commands(lines: list[tuple[int, str]]) -> list[list[str]]:
    commands: list[list[str]] = []
    cmd_indent: int | None = None
    cmd_items: list[str] = []
    for indent, content in lines:
        if content.startswith("command:"):
            if cmd_items:
                commands.append(cmd_items)
                cmd_items = []
            rest = content[8:].strip()
            if rest:
                commands.append(_split_command_tokens(rest))
                cmd_indent = None
            else:
                cmd_indent = indent
        elif cmd_indent is not None:
            if content.startswith("-") and indent >= cmd_indent:
                if item := content[1:].strip().strip("'\""):
                    cmd_items.append(item)
            elif indent <= cmd_indent:
                if cmd_items:
                    commands.append(cmd_items)
                    cmd_items = []
                cmd_indent = None
    if cmd_items:
        commands.append(cmd_items)
    return commands


def extract_compose_python_targets(text: str, infra_services: frozenset[str]) -> list[dict[str, Any]]:
    """Extract declared Python/ASGI command targets for non-infrastructure Compose services."""
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for block in _iter_compose_service_blocks(text, infra_services):
        for tokens in _extract_service_block_commands(block):
            _record_python_target(results, seen, tokens)
    return results


def _parse_compose_port_mapping(raw_item: str) -> int | None:
    cleaned = raw_item.strip().strip("'\"")
    if not cleaned:
        return None
    m = _COMPOSE_PORT_RE.search(cleaned)
    if m:
        return valid_port(m.group(1) or m.group(2))
    return valid_port(cleaned.split("/", 1)[0])


def _record_compose_port(
    results: list[tuple[str, int]], service_name: str, raw_item: str
) -> None:
    port = _parse_compose_port_mapping(raw_item)
    if port is not None and not any(s == service_name for s, _ in results):
        results.append((service_name, port))


def extract_compose_app_ports(text: str, infra_services: frozenset[str]) -> list[tuple[str, int]]:
    """Extract `(service_name, host_port)` for non-infrastructure services in docker-compose."""
    results: list[tuple[str, int]] = []
    in_services = False
    service_indent: int | None = None
    current_service: str | None = None
    in_ports = False
    ports_indent: int | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.split("#", 1)[0].rstrip()
        content = stripped.strip()
        if not content:
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        if indent == 0:
            in_services = content == "services:"
            service_indent, current_service, in_ports = None, None, False
            continue
        if not in_services:
            continue
        if service_indent is None and content.endswith(":"):
            service_indent = indent
        if indent == service_indent and content.endswith(":"):
            name = content[:-1].strip().strip("'\"")
            current_service = None if any(tok in name.lower() for tok in infra_services) else name
            in_ports, ports_indent = False, None
            continue
        if not current_service:
            continue
        if content.startswith("ports:"):
            rest = content[6:].strip()
            if rest.startswith("[") and rest.endswith("]"):
                for item in rest[1:-1].split(","):
                    _record_compose_port(results, current_service, item)
                in_ports = False
            else:
                in_ports, ports_indent = True, indent
            continue
        if in_ports and content.startswith("-"):
            _record_compose_port(results, current_service, content[1:].strip())
        elif in_ports and ports_indent is not None and indent <= ports_indent:
            in_ports = False
    return results


def scan_dir_port_hints(
    read_file: Callable[[str], bytes | None],
    dir_rel: str,
    files: set[str],
    hashes: dict[str, str],
    max_files: int,
) -> dict[str, Any]:
    """Inspect safe template `.env.example`/`.sample`/`.template` and `Dockerfile` in one dir."""
    hints: dict[str, Any] = {
        "backend_port": None,
        "frontend_port": None,
        "generic_port": None,
        "dockerfile_port": None,
        "dockerfile_targets": [],
        "proxy_ports": [],
    }
    lower_map = {f.lower(): f for f in files}
    for tmpl in ENV_TEMPLATE_FILES:
        actual = lower_map.get(tmpl)
        if not actual or len(hashes) >= max_files:
            continue
        frel = actual if dir_rel == "." else f"{dir_rel}/{actual}"
        raw = read_file(frel)
        if raw is None:
            continue
        hashes[frel] = hashlib.sha256(raw).hexdigest()
        parsed = extract_env_template_ports(raw.decode("utf-8-sig", errors="replace"))
        for k in ("backend_port", "frontend_port", "generic_port"):
            if hints[k] is None and parsed[k] is not None:
                hints[k] = parsed[k]
        for p in parsed["proxy_ports"]:
            if p not in hints["proxy_ports"]:
                hints["proxy_ports"].append(p)
        break
    for df_name in ("dockerfile", "dockerfile.dev"):
        actual = lower_map.get(df_name)
        if not actual or len(hashes) >= max_files:
            continue
        frel = actual if dir_rel == "." else f"{dir_rel}/{actual}"
        raw = read_file(frel)
        if raw is None:
            continue
        hashes[frel] = hashlib.sha256(raw).hexdigest()
        df_text = raw.decode("utf-8-sig", errors="replace")
        hints["dockerfile_port"] = extract_dockerfile_expose_port(df_text)
        hints["dockerfile_targets"] = extract_dockerfile_python_targets(df_text)
        break
    return hints


def _pick_non_conflicting(candidates: list[int | None], reserved: set[int]) -> int | None:
    for cand in candidates:
        if cand is not None and cand not in reserved:
            return cand
    return None


def _compose_port_for_backend(
    svc: dict[str, Any], compose_ports: list[tuple[str, int]], reserved: set[int]
) -> int | None:
    if not compose_ports:
        return None
    svc_tokens = {svc["name"].lower(), str(svc.get("relative_root") or "").lower()}
    for cname, port in compose_ports:
        low = cname.lower()
        if port not in reserved and (
            low in svc_tokens or any(tok in low for tok in ("backend", "api", "server", "app"))
        ):
            return port
    if len(compose_ports) == 1 and compose_ports[0][1] not in reserved:
        return compose_ports[0][1]
    return None


def apply_project_port_inference(services: list[dict[str, Any]], state: dict[str, Any]) -> None:
    """Backfill unspecified service ports from safe config hints and frontend proxy targets."""
    dir_hints: dict[str, dict[str, Any]] = state.get("dir_port_hints") or {}
    root_hints = dir_hints.get(".", {})
    proxy_ports: list[int] = list(state.get("proxy_ports") or [])
    for h in dir_hints.values():
        for p in h.get("proxy_ports") or []:
            if p not in proxy_ports:
                proxy_ports.append(p)
    state["proxy_ports"] = proxy_ports

    # Step 1: Backfill unspecified FRONTEND services from their own dir or root frontend env hints.
    for svc in services:
        if svc.get("service_kind") != "FRONTEND" or svc.get("_port_explicit"):
            continue
        src_dir = svc.get("_source_dir", ".")
        sub_hints = dir_hints.get(src_dir, {})
        allow_generic = src_dir != "." or len(services) == 1
        cand = _pick_non_conflicting(
            [
                sub_hints.get("frontend_port"),
                sub_hints.get("generic_port") if allow_generic else None,
                root_hints.get("frontend_port"),
                sub_hints.get("dockerfile_port") if allow_generic else None,
            ],
            set(),
        )
        if cand is not None:
            svc["launch_profile_json"]["port"] = cand
            svc["_port_inferred"] = True

    reserved_non_backend = {
        int(s["launch_profile_json"]["port"])
        for s in services
        if s.get("service_kind") == "FRONTEND" or s.get("_port_explicit")
    }
    unspecified_backends = [
        s for s in services if s.get("service_kind") == "BACKEND" and not s.get("_port_explicit")
    ]
    allow_project_wide_backfill = len(unspecified_backends) == 1
    compose_ports: list[tuple[str, int]] = state.get("compose_app_ports") or []

    # Step 2: Backfill unspecified BACKEND services in strict priority order.
    for svc in unspecified_backends:
        src_dir = svc.get("_source_dir", ".")
        sub_hints = dir_hints.get(src_dir, {}) if src_dir != "." else {}
        candidates: list[int | None] = [
            sub_hints.get("backend_port"),
            sub_hints.get("generic_port"),
            sub_hints.get("dockerfile_port"),
        ]
        if allow_project_wide_backfill:
            candidates.extend(proxy_ports)
            candidates.append(root_hints.get("backend_port"))
            if len(services) == 1 or any(s.get("service_kind") == "FRONTEND" for s in services):
                candidates.append(root_hints.get("generic_port"))
            candidates.append(root_hints.get("dockerfile_port"))
            candidates.append(_compose_port_for_backend(svc, compose_ports, reserved_non_backend))
        chosen = _pick_non_conflicting(candidates, reserved_non_backend)
        if chosen is not None:
            svc["launch_profile_json"]["port"] = chosen
            svc["_port_inferred"] = True
            reserved_non_backend.add(chosen)


def strip_internal_service_keys(services: list[dict[str, Any]]) -> None:
    """Remove private inference bookkeeping fields before returning public discovery payloads."""
    for svc in services:
        for key in list(svc):
            if key.startswith("_"):
                del svc[key]
