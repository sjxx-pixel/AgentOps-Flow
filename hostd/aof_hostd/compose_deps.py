"""Zero-dependency Compose service classifier and 3-state Docker dependency controller.

Security & reliability invariants:
- `shell=False` list argv on every subprocess call; `CREATE_NO_WINDOW` on Windows.
- Directory jailing via `jailed(...)`; never reads `.env` secrets or leaks host paths.
- Never executes `docker compose down -v`; stops only project-owned Compose services.
- Never misclassifies app/worker/gateway/one-shot containers via substring heuristics.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any

from .dep_catalog import (
    DOCKER_FORWARDER_PROCS,
    EngineSpec,
    classify_external_port_owner,
    classify_oci_image,
    expand_compose_var_defaults,
    match_port_and_volume_signature,
    resolve_hint_to_engine,
)
from .discovery import MAX_FILE_BYTES, jailed

DockerRunner = Callable[[list[str], Path, float], tuple[int, str, str]]

SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
COMPOSE_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
COMPOSE_FILENAME_CANDIDATES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
    "compose.dev.yaml",
    "compose.dev.yml",
    "docker-compose.dev.yaml",
    "docker-compose.dev.yml",
    "docker-compose.local.yaml",
    "docker-compose.local.yml",
    "docker-compose.deps.yaml",
    "docker-compose.deps.yml",
)
_ONE_SHOT_CMD_TOKENS = (
    "alembic upgrade",
    "prisma migrate",
    "typeorm migration:run",
    "flyway migrate",
    "liquibase update",
    "manage.py migrate",
    "django-admin migrate",
    "goose up",
    "dbmate up",
    "mc alias",
)
_GLOBAL_PS_PORT_RE = re.compile(r":(\d{1,5})(?:-(\d{1,5}))?->\d{1,5}(?:-\d{1,5})?/tcp")
_TRAILING_YAML_ANCHOR_RE = re.compile(r":\s+&[A-Za-z0-9_.-]+\s*$")


@dataclass
class ParsedComposeService:
    name: str
    image: str | None = None
    has_build: bool = False
    restart: str | None = None
    profiles: list[str] = field(default_factory=list)
    host_ports: list[int] = field(default_factory=list)
    target_ports: list[int] = field(default_factory=list)
    expose_ports: list[int] = field(default_factory=list)
    volume_targets: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    command_text: str = ""
    role_label: str | None = None


def _locate_docker_executable() -> str:
    found = shutil.which("docker.exe" if os.name == "nt" else "docker")
    if found:
        return found
    if os.name == "nt":
        for env_key in ("ProgramFiles", "ProgramW6432"):
            base = os.environ.get(env_key)
            if base:
                candidate = Path(base) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"
                if candidate.is_file():
                    return str(candidate)
    raise FileNotFoundError("DOCKER_NOT_INSTALLED")


def default_docker_runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str, str]:
    exe = _locate_docker_executable() if argv and argv[0] == "docker" else argv[0]
    cmd = [exe, *argv[1:]]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        completed = subprocess.run(  # noqa: S603
            cmd,
            cwd=str(cwd),
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("DOCKER_COMMAND_TIMEOUT") from exc
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def _strip_quotes(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
        return val[1:-1].strip()
    return val


def _parse_inline_list(raw: str) -> list[str]:
    cleaned = raw.strip()
    if not (cleaned.startswith("[") and cleaned.endswith("]")):
        return []
    inner = cleaned[1:-1].strip()
    if not inner:
        return []
    return [_strip_quotes(item) for item in inner.split(",") if _strip_quotes(item)]


def _parse_port_spec(raw: str) -> tuple[int | None, int | None]:
    expanded = expand_compose_var_defaults(_strip_quotes(raw))
    no_proto = expanded.split("/", 1)[0].strip()
    if not no_proto:
        return None, None
    # Strip IPv6 bracket host `[::1]:6379:6379` if present
    if no_proto.startswith("[") and "]:" in no_proto:
        no_proto = no_proto.split("]:", 1)[1]
    parts = [p.strip() for p in no_proto.split(":") if p.strip()]
    if len(parts) == 1 and parts[0].isdecimal():
        p = int(parts[0])
        return (None, p) if 1 <= p <= 65535 else (None, None)
    if len(parts) >= 2:
        pub_raw, tgt_raw = parts[-2], parts[-1]
        pub = int(pub_raw) if pub_raw.isdecimal() and 1 <= int(pub_raw) <= 65535 else None
        tgt = int(tgt_raw) if tgt_raw.isdecimal() and 1 <= int(tgt_raw) <= 65535 else None
        return pub, tgt
    return None, None


def _parse_volume_target(raw: str) -> str | None:
    cleaned = _strip_quotes(raw)
    if not cleaned or ":" not in cleaned:
        return None
    parts = cleaned.split(":")
    if len(parts) >= 2 and parts[0] and len(parts[0]) == 1 and parts[1].startswith(("\\", "/")):
        # Windows drive letter bind `D:\data:/var/lib/mysql[:ro]`
        return parts[2].strip() if len(parts) >= 3 and parts[2].strip().startswith("/") else None
    target = parts[1].strip()
    return target if target.startswith("/") else None


def _append_unique(items: list[Any], value: Any) -> None:
    if value and value not in items:
        items.append(value)


def _record_expose_port(svc: ParsedComposeService, raw_item: str) -> None:
    _, tgt = _parse_port_spec(raw_item)
    if tgt:
        _append_unique(svc.expose_ports, tgt)


def _record_volume_item(svc: ParsedComposeService, raw_item: str) -> None:
    vt = (
        _strip_quotes(raw_item.split(":", 1)[1])
        if raw_item.startswith("target:")
        else _parse_volume_target(raw_item)
    )
    if vt and vt.startswith("/"):
        _append_unique(svc.volume_targets, vt)


def _append_cmd_text(svc: ParsedComposeService, raw_val: str) -> None:
    items = _parse_inline_list(raw_val)
    text = " ".join(items) if items else _strip_quotes(raw_val)
    if text:
        svc.command_text = f"{svc.command_text} {text}".strip()


def _apply_scalar_prop(svc: ParsedComposeService, key: str, val: str) -> None:
    if not val:
        return
    if key == "image":
        svc.image = _strip_quotes(val)
    elif key == "build":
        svc.has_build = val.lower() not in {"null", "~", "false"}
    elif key == "restart":
        svc.restart = _strip_quotes(val).lower()
    elif key in {"command", "entrypoint"}:
        _append_cmd_text(svc, val)
    else:
        _apply_inline_list_prop(svc, key, val)


def _apply_inline_list_prop(svc: ParsedComposeService, key: str, val: str) -> None:
    items = _parse_inline_list(val)
    if not items:
        return
    if key == "profiles":
        for item in items:
            _append_unique(svc.profiles, item)
    elif key == "depends_on":
        for item in items:
            _append_unique(svc.depends_on, item)
    elif key == "ports":
        for item in items:
            _record_port(svc, item)
    elif key == "expose":
        for item in items:
            _record_expose_port(svc, item)
    elif key == "volumes":
        for item in items:
            _record_volume_item(svc, item)


def _record_port(svc: ParsedComposeService, raw_item: str) -> None:
    pub, tgt = _parse_port_spec(raw_item)
    if pub:
        _append_unique(svc.host_ports, pub)
    if tgt:
        _append_unique(svc.target_ports, tgt)


def _apply_list_item(svc: ParsedComposeService, prop: str, item: str) -> None:
    if prop == "profiles":
        _append_unique(svc.profiles, _strip_quotes(item))
    elif prop == "depends_on":
        _append_unique(svc.depends_on, _strip_quotes(item))
    elif prop == "ports":
        if ":" in item and item.split(":", 1)[0].strip() in {"target", "published"}:
            _apply_port_map_kv(svc, item)
        else:
            _record_port(svc, item)
    elif prop == "expose":
        _record_expose_port(svc, item)
    elif prop == "volumes":
        _record_volume_item(svc, item)
    elif prop in {"command", "entrypoint"}:
        _append_cmd_text(svc, item)
    elif prop == "labels" and "aof.dev.role" in item:
        _extract_role_label(svc, item)


def _apply_child_line(svc: ParsedComposeService, prop: str, content: str) -> None:
    if prop == "build":
        svc.has_build = True
        return
    if content.startswith("-"):
        _apply_list_item(svc, prop, content[1:].strip())
        return
    if prop == "depends_on" and content.endswith(":"):
        _append_unique(svc.depends_on, _strip_quotes(content[:-1]))
    elif prop == "ports" and ":" in content:
        _apply_port_map_kv(svc, content)
    elif prop == "volumes" and content.startswith("target:"):
        _record_volume_item(svc, content)
    elif prop == "labels" and "aof.dev.role" in content:
        _extract_role_label(svc, content)


def _apply_port_map_kv(svc: ParsedComposeService, line: str) -> None:
    k, _, raw_v = line.partition(":")
    key = k.strip()
    val = expand_compose_var_defaults(_strip_quotes(raw_v))
    if not val.isdecimal():
        return
    num = int(val)
    if not 1 <= num <= 65535:
        return
    if key == "published" and num not in svc.host_ports:
        svc.host_ports.append(num)
    elif key == "target" and num not in svc.target_ports:
        svc.target_ports.append(num)


def _extract_role_label(svc: ParsedComposeService, text: str) -> None:
    cleaned = _strip_quotes(text.lstrip("-").strip())
    for sep in ("=", ":"):
        if f"aof.dev.role{sep}" in cleaned:
            role = _strip_quotes(cleaned.split(f"aof.dev.role{sep}", 1)[1]).lower()
            if role in {"infra", "app", "skip", "dev_tool"}:
                svc.role_label = role


def _strip_yaml_comment(raw_line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(raw_line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or raw_line[idx - 1].isspace():
                return raw_line[:idx].rstrip()
    return raw_line.rstrip()


def parse_compose_services(yaml_text: str) -> list[ParsedComposeService]:
    """Deterministically parse Compose `services:` block using stdlib only."""
    services: list[ParsedComposeService] = []
    in_services = False
    svc_indent: int | None = None
    prop_indent: int | None = None
    cur_svc: ParsedComposeService | None = None
    cur_prop: str | None = None

    for raw_line in yaml_text.splitlines():
        line = _strip_yaml_comment(raw_line)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        content = _TRAILING_YAML_ANCHOR_RE.sub(":", line.strip())
        if indent == 0:
            in_services = content == "services:"
            svc_indent = prop_indent = None
            cur_svc = None
            cur_prop = None
            continue
        if not in_services:
            continue
        if svc_indent is None and content.endswith(":"):
            svc_indent = indent
        if svc_indent is not None and indent == svc_indent and content.endswith(":"):
            name = _strip_quotes(content[:-1])
            cur_svc = ParsedComposeService(name=name) if SERVICE_NAME_RE.fullmatch(name) else None
            if cur_svc is not None:
                services.append(cur_svc)
            prop_indent = None
            cur_prop = None
            continue
        if cur_svc is None or svc_indent is None or indent <= svc_indent:
            continue
        if prop_indent is None or indent == prop_indent:
            if ":" in content and not content.startswith("-"):
                prop_indent = indent
                key, _, rest = content.partition(":")
                cur_prop = key.strip()
                _apply_scalar_prop(cur_svc, cur_prop, rest.strip())
                continue
        if cur_prop is not None and prop_indent is not None and indent >= prop_indent:
            _apply_child_line(cur_svc, cur_prop, content)
    return services


def _is_one_shot(svc: ParsedComposeService) -> bool:
    if svc.restart in {"no", "never"}:
        return True
    low_cmd = svc.command_text.lower()
    return any(tok in low_cmd for tok in _ONE_SHOT_CMD_TOKENS)


def _classify_single_service(
    svc: ParsedComposeService,
    *,
    local_ports: set[int],
    app_names: set[str],
    app_downstream_deps: set[str],
) -> tuple[str, EngineSpec | None, str]:
    if svc.role_label == "infra":
        return "INFRA", resolve_hint_to_engine(svc.name), "LABEL_INFRA"
    if svc.role_label in {"app", "skip"}:
        return "APP", None, "LABEL_SKIP"
    if svc.role_label == "dev_tool":
        return "DEV_TOOL", None, "LABEL_DEV_TOOL"

    if _is_one_shot(svc):
        return "INIT_JOB", None, "ONE_SHOT_JOB"
    if svc.has_build:
        return "APP", None, "HAS_BUILD_DIRECTIVE"
    if local_ports and (set(svc.host_ports) & local_ports):
        return "APP", None, "CONFLICTS_LOCAL_SERVICE_PORT"

    img_role, img_spec = classify_oci_image(svc.image)
    if img_role == "GATEWAY":
        return "GATEWAY", None, "APP_GATEWAY_PROXY"
    if img_role == "DEV_TOOL":
        return "DEV_TOOL", None, "DEV_ADMIN_UI"
    if img_role == "INFRA":
        return "INFRA", img_spec, "KNOWN_INFRA_IMAGE"

    all_target_ports = tuple(dict.fromkeys([*svc.target_ports, *svc.expose_ports]))
    sig_spec = match_port_and_volume_signature(all_target_ports, tuple(svc.volume_targets))
    if sig_spec is not None:
        return "INFRA", sig_spec, "PORT_AND_VOLUME_SIGNATURE"

    depends_on_app = bool(set(svc.depends_on) & app_names)
    if svc.name in app_downstream_deps and not depends_on_app:
        return "INFRA", resolve_hint_to_engine(svc.name), "APP_DEPENDS_ON_TARGET"

    # Exact clean service-name fallback only when there is no image mismatch (e.g. `${CUSTOM_REDIS_IMG}`)
    if (not svc.image or "${" in svc.image) and not depends_on_app:
        alias_spec = resolve_hint_to_engine(svc.name)
        if alias_spec is not None:
            return "INFRA", alias_spec, "SERVICE_ENGINE_ALIAS"

    return "CUSTOM", None, "UNCLASSIFIED_SERVICE"


def classify_compose_services(
    yaml_text: str,
    *,
    local_service_ports: list[int] | tuple[int, ...] = (),
    selected_services: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Classify all services in a Compose YAML document via 4-layer structural evidence."""
    parsed = parse_compose_services(yaml_text)
    local_ports = {p for p in local_service_ports if isinstance(p, int) and 1 <= p <= 65535}
    app_names = {
        s.name
        for s in parsed
        if s.has_build
        or s.role_label in {"app", "skip"}
        or bool(set(s.host_ports) & local_ports)
    }
    app_downstream_deps: set[str] = set()
    by_name = {s.name: s for s in parsed}
    queue = [dep for app in app_names for dep in by_name[app].depends_on if dep in by_name]
    while queue:
        cur = queue.pop(0)
        if cur in app_downstream_deps or cur in app_names:
            continue
        app_downstream_deps.add(cur)
        for nxt in by_name[cur].depends_on:
            if nxt in by_name and nxt not in app_downstream_deps:
                queue.append(nxt)

    explicit_sel = set(selected_services) if selected_services is not None else None
    results: list[dict[str, Any]] = []
    for svc in parsed:
        role, spec, reason_code = _classify_single_service(
            svc,
            local_ports=local_ports,
            app_names=app_names,
            app_downstream_deps=app_downstream_deps,
        )
        default_selected = role == "INFRA" and len(svc.profiles) == 0
        is_selected = (svc.name in explicit_sel) if explicit_sel is not None else default_selected
        results.append(
            {
                "name": svc.name,
                "role": role,
                "engine_kind": spec.kind if spec else None,
                "engine_label": spec.label if spec else None,
                "image": svc.image,
                "has_build": svc.has_build,
                "profiles": list(svc.profiles),
                "host_ports": list(svc.host_ports),
                "target_ports": list(dict.fromkeys([*svc.target_ports, *svc.expose_ports])),
                "default_selected": default_selected,
                "selected": is_selected,
                "reason_code": reason_code,
            }
        )
    return results


def extract_compose_infra_hints(yaml_text: str) -> list[dict[str, str]]:
    """Return `[{"name": ..., "kind": "COMPOSE_SERVICE"}]` for true INFRA services only."""
    return [
        {"name": item["name"], "kind": "COMPOSE_SERVICE"}
        for item in classify_compose_services(yaml_text)
        if item["role"] == "INFRA"
    ]


def discover_project_compose_files(project_dir: Path) -> list[str]:
    found: list[str] = []
    for name in COMPOSE_FILENAME_CANDIDATES:
        try:
            target = jailed(project_dir, name, False)
            if os.lstat(target).st_size <= MAX_FILE_BYTES:
                found.append(name)
        except (FileNotFoundError, ValueError, OSError):
            continue
    try:
        entries = sorted(os.listdir(project_dir), key=str.casefold)
    except OSError:
        return found
    for name in entries:
        low = name.lower()
        if name in found or not low.endswith((".yml", ".yaml")):
            continue
        if not (low.startswith("docker-compose") or low.startswith("compose")):
            continue
        try:
            target = jailed(project_dir, name, False)
            if os.lstat(target).st_size <= MAX_FILE_BYTES:
                found.append(name)
        except (FileNotFoundError, ValueError, OSError):
            continue
    return found


def _select_compose_file(project_dir: Path, requested: str | None) -> tuple[str | None, list[str]]:
    available = discover_project_compose_files(project_dir)
    if requested:
        cleaned = requested.strip()
        if (
            not cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or ".." in cleaned
            or cleaned.startswith("-")
        ):
            raise ValueError("INVALID_COMPOSE_FILE")
        if cleaned not in available:
            try:
                target = jailed(project_dir, cleaned, False)
                if not cleaned.lower().endswith((".yml", ".yaml")) or os.lstat(target).st_size > MAX_FILE_BYTES:
                    raise ValueError("COMPOSE_FILE_NOT_FOUND")
                available = [cleaned, *available]
            except (FileNotFoundError, OSError) as exc:
                raise ValueError("COMPOSE_FILE_NOT_FOUND") from exc
        return cleaned, available
    return (available[0] if available else None), available


def _parse_json_lines_or_array(stdout: str) -> list[dict[str, Any]]:
    text = stdout.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            return [x for x in parsed if isinstance(x, dict)] if isinstance(parsed, list) else []
        except ValueError:
            return []
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            continue
    return rows


def _probe_docker_runtime(
    project_dir: Path, compose_file: str | None, runner: DockerRunner
) -> tuple[str, dict[str, dict[str, Any]], dict[int, tuple[str, str]]]:
    try:
        rc, _, _ = runner(["docker", "info", "--format", "{{json .ServerVersion}}"], project_dir, 4.0)
    except FileNotFoundError:
        return "NOT_INSTALLED", {}, {}
    except ValueError:
        return "DAEMON_STOPPED", {}, {}
    if rc != 0:
        return "DAEMON_STOPPED", {}, {}

    compose_states: dict[str, dict[str, Any]] = {}
    if compose_file:
        c_rc, c_out, _ = runner(
            ["docker", "compose", "-f", compose_file, "ps", "-a", "--format", "json"],
            project_dir,
            6.0,
        )
        if c_rc == 0:
            for row in _parse_json_lines_or_array(c_out):
                svc_name = str(row.get("Service") or "").strip()
                if svc_name:
                    compose_states[svc_name] = row

    global_ports: dict[int, tuple[str, str]] = {}
    g_rc, g_out, _ = runner(["docker", "ps", "--format", "{{json .}}"], project_dir, 5.0)
    if g_rc == 0:
        for row in _parse_json_lines_or_array(g_out):
            c_name = str(row.get("Names") or "").strip()
            c_img = str(row.get("Image") or "").strip()
            ports_str = str(row.get("Ports") or "")
            for m in _GLOBAL_PS_PORT_RE.finditer(ports_str):
                start_p = int(m.group(1))
                end_p = int(m.group(2)) if m.group(2) else start_p
                if end_p < start_p or (end_p - start_p) > 32:
                    end_p = start_p
                for pub in range(start_p, end_p + 1):
                    if 1 <= pub <= 65535 and pub not in global_ports:
                        global_ports[pub] = (c_name, c_img)
    return "READY", compose_states, global_ports


def _extract_live_published_ports(row: dict[str, Any]) -> list[int]:
    pubs = row.get("Publishers")
    if not isinstance(pubs, list):
        return []
    out: list[int] = []
    for item in pubs:
        if isinstance(item, dict):
            p = item.get("PublishedPort")
            if isinstance(p, int) and 1 <= p <= 65535 and p not in out:
                out.append(p)
    return out


def _reconcile_service_runtime(
    item: dict[str, Any],
    *,
    docker_status: str,
    compose_states: dict[str, dict[str, Any]],
    global_ports: dict[int, tuple[str, str]],
    managed_pids: set[int],
    check_port_available: Callable[[str, int], bool] | None,
    inspect_port_owner: Callable[[str, int], tuple[int | None, str | None]] | None,
) -> None:
    svc_name = item["name"]
    c_row = compose_states.get(svc_name)
    state_str = str(c_row.get("State") or "").strip().lower() if c_row else ""
    health_str = str(c_row.get("Health") or "").strip().lower() if c_row else ""
    live_ports = _extract_live_published_ports(c_row) if c_row else []
    host_ports: list[int] = list(dict.fromkeys([*item["host_ports"], *live_ports]))
    item["host_ports"] = host_ports
    item["health"] = health_str if health_str in {"healthy", "starting", "unhealthy"} else "none"
    item["warning_code"] = (
        "NO_HOST_PORT_PUBLISHED"
        if item["role"] in {"INFRA", "DEV_TOOL"} and not host_ports
        else None
    )
    item["runtime_detail"] = None

    if state_str == "running":
        item["runtime_status"] = "RUNNING_COMPOSE"
        return

    engine = resolve_hint_to_engine(item["engine_kind"] or "") if item["engine_kind"] else None
    probe_ports = host_ports or ([engine.default_port] if engine else [])
    for port in probe_ports:
        if check_port_available is None or check_port_available("127.0.0.1", port):
            continue
        pid, proc_name = inspect_port_owner("127.0.0.1", port) if inspect_port_owner else (None, None)
        if pid is not None and pid in managed_pids:
            item["runtime_status"] = "PORT_CONFLICT"
            item["runtime_detail"] = f"port :{port} occupied by managed service"
            return
        ext_container = global_ports.get(port)
        c_name, c_img = ext_container if ext_container else (None, None)
        verdict = classify_external_port_owner(
            engine, port, proc_name, c_img, expected_image=item.get("image")
        )
        item["runtime_status"] = verdict
        if c_name:
            item["runtime_detail"] = f"container '{c_name}' ({c_img}) on :{port}"
        elif proc_name:
            proc_base = proc_name.strip()
            if proc_base.lower().removesuffix(".exe") not in DOCKER_FORWARDER_PROCS:
                item["runtime_detail"] = f"process '{proc_base}' on :{port}"
            else:
                item["runtime_detail"] = f"active listener on :{port}"
        else:
            item["runtime_detail"] = f"active service on :{port}"
        return

    item["runtime_status"] = "STOPPED" if docker_status == "READY" else "DOCKER_UNAVAILABLE"


def _probe_code_dependencies(
    external_hints: list[dict[str, Any]],
    *,
    global_ports: dict[int, tuple[str, str]],
    managed_pids: set[int],
    check_port_available: Callable[[str, int], bool] | None,
    inspect_port_owner: Callable[[str, int], tuple[int | None, str | None]] | None,
) -> list[dict[str, Any]]:
    seen_kinds: set[str] = set()
    items: list[dict[str, Any]] = []
    for hint in external_hints:
        if not isinstance(hint, dict) or hint.get("kind") == "COMPOSE_SERVICE":
            continue
        raw_name = str(hint.get("name") or "").strip()
        if not raw_name:
            continue
        spec = resolve_hint_to_engine(raw_name)
        dedup_key = spec.kind if spec else raw_name.lower()
        if dedup_key in seen_kinds:
            continue
        seen_kinds.add(dedup_key)
        port = spec.default_port if spec else None
        status = "NOT_RUNNING"
        detail: str | None = None
        if port and check_port_available is not None and not check_port_available("127.0.0.1", port):
            pid, proc_name = inspect_port_owner("127.0.0.1", port) if inspect_port_owner else (None, None)
            if pid is None or pid not in managed_pids:
                c_name, c_img = global_ports.get(port, (None, None))
                verdict = classify_external_port_owner(spec, port, proc_name, c_img)
                if verdict == "SATISFIED_EXTERNAL":
                    status = "SATISFIED_EXTERNAL"
                    detail = (
                        f"container '{c_name}' on :{port}"
                        if c_name
                        else (f"process '{proc_name}' on :{port}" if proc_name else f"active on :{port}")
                    )
        items.append(
            {
                "name": raw_name,
                "engine_kind": spec.kind if spec else raw_name.lower(),
                "engine_label": spec.label if spec else raw_name,
                "source": str(hint.get("source") or "manifest"),
                "default_port": port,
                "runtime_status": status,
                "runtime_detail": detail,
            }
        )
    return items


def inspect_project_dependencies(
    root_path: Path,
    relative_path: str = ".",
    *,
    compose_file: str | None = None,
    selected_services: list[str] | None = None,
    local_service_ports: list[int] | None = None,
    external_hints: list[dict[str, Any]] | None = None,
    managed_pids: set[int] | None = None,
    check_port_available: Callable[[str, int], bool] | None = None,
    inspect_port_owner: Callable[[str, int], tuple[int | None, str | None]] | None = None,
    runner: DockerRunner | None = None,
) -> dict[str, Any]:
    """Inspect Compose services + host port / Docker state without mutating containers."""
    project_dir = jailed(root_path, relative_path)
    chosen_file, available_files = _select_compose_file(project_dir, compose_file)
    active_runner = runner or default_docker_runner
    pids = managed_pids or set()
    docker_status, compose_states, global_ports = _probe_docker_runtime(
        project_dir, chosen_file, active_runner
    )

    services: list[dict[str, Any]] = []
    if chosen_file:
        raw_bytes = jailed(project_dir, chosen_file, False).read_bytes()
        yaml_text = raw_bytes.decode("utf-8-sig", errors="replace")
        services = classify_compose_services(
            yaml_text,
            local_service_ports=local_service_ports or (),
            selected_services=selected_services,
        )
        for item in services:
            _reconcile_service_runtime(
                item,
                docker_status=docker_status,
                compose_states=compose_states,
                global_ports=global_ports,
                managed_pids=pids,
                check_port_available=check_port_available,
                inspect_port_owner=inspect_port_owner,
            )

    compose_engines = {s["engine_kind"] for s in services if s.get("engine_kind")}
    filtered_hints = [
        h
        for h in (external_hints or [])
        if not (
            isinstance(h, dict)
            and (spec := resolve_hint_to_engine(str(h.get("name") or "")))
            and spec.kind in compose_engines
        )
    ]
    code_deps = _probe_code_dependencies(
        filtered_hints,
        global_ports=global_ports,
        managed_pids=pids,
        check_port_available=check_port_available,
        inspect_port_owner=inspect_port_owner,
    )

    selected_items = [s for s in services if s["selected"]]
    ready_items = [
        s
        for s in selected_items
        if s["runtime_status"] in {"RUNNING_COMPOSE", "SATISFIED_EXTERNAL"}
    ]
    conflict_items = [s for s in selected_items if s["runtime_status"] == "PORT_CONFLICT"]
    to_start_items = [
        s
        for s in selected_items
        if s["runtime_status"] in {"STOPPED", "DOCKER_UNAVAILABLE"}
    ]

    return {
        "mode": "compose_deps_inspect",
        "has_compose": chosen_file is not None,
        "compose_file": chosen_file,
        "available_compose_files": available_files,
        "docker_status": docker_status,
        "services": services,
        "code_dependencies": code_deps,
        "summary": {
            "selected_count": len(selected_items),
            "ready_count": len(ready_items),
            "to_start_count": len(to_start_items),
            "conflict_count": len(conflict_items),
            "all_selected_ready": len(selected_items) == len(ready_items) and not conflict_items,
        },
    }


def _build_loopback_port_override_yaml(
    to_start_items: list[dict[str, Any]],
    check_port_available: Callable[[str, int], bool] | None,
) -> str | None:
    """Render minimal `127.0.0.1:<port>:<port>` Compose override for INFRA services lacking host `ports:`."""
    lines: list[str] = []
    used_ports: set[int] = set()
    for item in to_start_items:
        if item.get("host_ports") or item.get("role") != "INFRA":
            continue
        engine = resolve_hint_to_engine(item.get("engine_kind") or "")
        tgt_ports = item.get("target_ports") or []
        target_port = tgt_ports[0] if tgt_ports else (engine.default_port if engine else None)
        if not target_port or target_port in used_ports:
            continue
        if check_port_available is not None and not check_port_available("127.0.0.1", target_port):
            continue
        used_ports.add(target_port)
        lines.extend(
            [
                f"  {item['name']}:",
                "    ports:",
                f'      - "127.0.0.1:{target_port}:{target_port}"',
            ]
        )
    if not lines:
        return None
    return "services:\n" + "\n".join(lines) + "\n"


def _run_compose_up_with_optional_loopback_override(
    project_dir: Path,
    chosen_file: str,
    profile_flags: list[str],
    to_start_items: list[dict[str, Any]],
    check_port_available: Callable[[str, int], bool] | None,
    runner: DockerRunner,
) -> tuple[int, str, str]:
    override_yaml = _build_loopback_port_override_yaml(to_start_items, check_port_available)
    if not override_yaml:
        to_start_names = [s["name"] for s in to_start_items]
        argv = ["docker", "compose", "-f", chosen_file, *profile_flags, "up", "-d", *to_start_names]
        return runner(argv, project_dir, 90.0)

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix="-aof-dev-ports.yml", encoding="utf-8", delete=False
        ) as fp:
            fp.write(override_yaml)
            tmp_path = fp.name
        to_start_names = [s["name"] for s in to_start_items]
        argv = [
            "docker",
            "compose",
            "-f",
            chosen_file,
            "-f",
            tmp_path,
            *profile_flags,
            "up",
            "-d",
            *to_start_names,
        ]
        return runner(argv, project_dir, 90.0)
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
def _collect_profile_flags(target_items: list[dict[str, Any]]) -> list[str]:
    profiles: list[str] = []
    for item in target_items:
        profs = [p for p in item.get("profiles") or [] if COMPOSE_PROFILE_RE.fullmatch(p)]
        if profs and not any(p in profiles for p in profs):
            profiles.append(profs[0])
    flags: list[str] = []
    for prof in profiles:
        flags.extend(["--profile", prof])
    return flags


def _wait_briefly_for_health(
    project_dir: Path,
    compose_file: str,
    started_names: list[str],
    runner: DockerRunner,
    *,
    timeout_seconds: float = 12.0,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    target_set = set(started_names)
    while time.monotonic() < deadline:
        rc, out, _ = runner(
            ["docker", "compose", "-f", compose_file, "ps", "-a", "--format", "json"],
            project_dir,
            5.0,
        )
        if rc != 0:
            return
        rows = {
            str(r.get("Service") or ""): r
            for r in _parse_json_lines_or_array(out)
            if str(r.get("Service") or "") in target_set
        }
        if not rows:
            return
        still_starting = any(
            str(r.get("Health") or "").strip().lower() == "starting"
            for r in rows.values()
        )
        if not still_starting:
            return
        time.sleep(0.6)


def start_project_dependencies(
    root_path: Path,
    relative_path: str = ".",
    *,
    compose_file: str | None = None,
    services: list[str] | None = None,
    local_service_ports: list[int] | None = None,
    external_hints: list[dict[str, Any]] | None = None,
    managed_pids: set[int] | None = None,
    check_port_available: Callable[[str, int], bool] | None = None,
    inspect_port_owner: Callable[[str, int], tuple[int | None, str | None]] | None = None,
    runner: DockerRunner | None = None,
) -> dict[str, Any]:
    """Start missing Compose dependency containers after 3-state live port/container check."""
    active_runner = runner or default_docker_runner
    before = inspect_project_dependencies(
        root_path,
        relative_path,
        compose_file=compose_file,
        selected_services=services,
        local_service_ports=local_service_ports,
        external_hints=external_hints,
        managed_pids=managed_pids,
        check_port_available=check_port_available,
        inspect_port_owner=inspect_port_owner,
        runner=active_runner,
    )
    chosen_file = before["compose_file"]
    if not chosen_file:
        raise ValueError("COMPOSE_FILE_NOT_FOUND")

    by_name = {s["name"]: s for s in before["services"]}
    if services is not None:
        for req_name in services:
            if not SERVICE_NAME_RE.fullmatch(req_name) or req_name not in by_name:
                raise ValueError("UNKNOWN_COMPOSE_SERVICE")
        targets = [by_name[name] for name in services]
    else:
        targets = [s for s in before["services"] if s["selected"]]

    conflicts = [s for s in targets if s["runtime_status"] == "PORT_CONFLICT"]
    if conflicts:
        raise ValueError("DEPENDENCY_PORT_CONFLICT")

    already_running = [s["name"] for s in targets if s["runtime_status"] == "RUNNING_COMPOSE"]
    skipped_external = [s["name"] for s in targets if s["runtime_status"] == "SATISFIED_EXTERNAL"]
    to_start_items = [
        s
        for s in targets
        if s["runtime_status"] not in {"RUNNING_COMPOSE", "SATISFIED_EXTERNAL"}
    ]

    if not to_start_items:
        return {
            "action": "START",
            "started_services": [],
            "already_running_services": already_running,
            "skipped_external_services": skipped_external,
            "inspection": before,
        }

    if before["docker_status"] == "NOT_INSTALLED":
        raise ValueError("DOCKER_NOT_INSTALLED")
    if before["docker_status"] != "READY":
        raise ValueError("DOCKER_DAEMON_UNAVAILABLE")

    project_dir = jailed(root_path, relative_path)
    to_start_names = [s["name"] for s in to_start_items]
    profile_flags = _collect_profile_flags(to_start_items)
    rc, _, stderr = _run_compose_up_with_optional_loopback_override(
        project_dir,
        chosen_file,
        profile_flags,
        to_start_items,
        check_port_available,
        active_runner,
    )
    if rc != 0:
        low_err = stderr.lower()
        if "port is already allocated" in low_err or "address already in use" in low_err:
            raise ValueError("DEPENDENCY_PORT_CONFLICT")
        raise ValueError("COMPOSE_UP_FAILED")

    _wait_briefly_for_health(project_dir, chosen_file, to_start_names, active_runner)
    after = inspect_project_dependencies(
        root_path,
        relative_path,
        compose_file=chosen_file,
        selected_services=services,
        local_service_ports=local_service_ports,
        external_hints=external_hints,
        managed_pids=managed_pids,
        check_port_available=check_port_available,
        inspect_port_owner=inspect_port_owner,
        runner=active_runner,
    )
    return {
        "action": "START",
        "started_services": to_start_names,
        "already_running_services": already_running,
        "skipped_external_services": skipped_external,
        "inspection": after,
    }


def stop_project_dependencies(
    root_path: Path,
    relative_path: str = ".",
    *,
    compose_file: str | None = None,
    services: list[str] | None = None,
    local_service_ports: list[int] | None = None,
    external_hints: list[dict[str, Any]] | None = None,
    managed_pids: set[int] | None = None,
    check_port_available: Callable[[str, int], bool] | None = None,
    inspect_port_owner: Callable[[str, int], tuple[int | None, str | None]] | None = None,
    runner: DockerRunner | None = None,
) -> dict[str, Any]:
    """Stop running project-owned Compose dependency containers (`stop`, never `down -v`)."""
    active_runner = runner or default_docker_runner
    before = inspect_project_dependencies(
        root_path,
        relative_path,
        compose_file=compose_file,
        selected_services=services,
        local_service_ports=local_service_ports,
        external_hints=external_hints,
        managed_pids=managed_pids,
        check_port_available=check_port_available,
        inspect_port_owner=inspect_port_owner,
        runner=active_runner,
    )
    chosen_file = before["compose_file"]
    if not chosen_file:
        raise ValueError("COMPOSE_FILE_NOT_FOUND")

    by_name = {s["name"]: s for s in before["services"]}
    if services is not None:
        for req_name in services:
            if not SERVICE_NAME_RE.fullmatch(req_name) or req_name not in by_name:
                raise ValueError("UNKNOWN_COMPOSE_SERVICE")
        targets = [by_name[name] for name in services]
    else:
        targets = [s for s in before["services"] if s["selected"]]

    running_items = [s for s in targets if s["runtime_status"] == "RUNNING_COMPOSE"]
    if not running_items:
        return {
            "action": "STOP",
            "stopped_services": [],
            "inspection": before,
        }

    if before["docker_status"] != "READY":
        raise ValueError("DOCKER_DAEMON_UNAVAILABLE")

    project_dir = jailed(root_path, relative_path)
    running_names = [s["name"] for s in running_items]
    profile_flags = _collect_profile_flags(running_items)
    argv = ["docker", "compose", "-f", chosen_file, *profile_flags, "stop", *running_names]
    rc, _, _ = active_runner(argv, project_dir, 45.0)
    if rc != 0:
        raise ValueError("COMPOSE_STOP_FAILED")

    after = inspect_project_dependencies(
        root_path,
        relative_path,
        compose_file=chosen_file,
        selected_services=services,
        local_service_ports=local_service_ports,
        external_hints=external_hints,
        managed_pids=managed_pids,
        check_port_available=check_port_available,
        inspect_port_owner=inspect_port_owner,
        runner=active_runner,
    )
    return {
        "action": "STOP",
        "stopped_services": running_names,
        "inspection": after,
    }
