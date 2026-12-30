"""Model profile inspectors and starter Dockerfile/Compose template synthesis."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re
import tomllib
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.deploy.compose_guard import (
    SERVICE_NAME_RE,
)
from app.compose_dependencies import (
    DetectedDependencyOption,
    StarterDependencySelection,
    render_starter_compose_bundle,
)
from app.core.context import AccessContext
from app.core.db import scoped
from app.core.eval_policy import normalize_stage_engines, promptfoo_requires_llm
from app.domains.workspaces.governance import MODEL_CREDENTIAL_KINDS
from app.models import (
    Credential,
    DevelopmentService,
    LocalProjectBinding,
)
from .models_and_scan import (
    StarterTemplate,
    _DEV_REQ_HINT_RE,
    _LOCAL_SERVICE_KIND_ORDER,
    _PY_REQ_EXTRA_RE,
    _RUNTIME_EXTRAS,
    _SAFE_MODULE_TARGET_RE,
    _SAFE_REL_SCRIPT_RE,
)

def _has_active_model_profile(
    db: Session,
    workspace_id: str,
    settings: dict[str, Any],
    *,
    required_profile_ids: set[str] | None = None,
) -> tuple[bool, bool]:
    """Return (has_profile, has_valid_llm_credential) accepting canonical MODEL_CREDENTIAL_KINDS."""
    has_prof, has_cred, _ = _inspect_model_profiles(
        db, workspace_id, settings, required_profile_ids=required_profile_ids
    )
    return has_prof, has_cred


def _select_model_profiles(
    settings: dict[str, Any], required_profile_ids: set[str] | None
) -> list[dict[str, Any]] | None:
    profiles = settings.get("profiles")
    if isinstance(profiles, list) and profiles:
        profile_map = {
            p["id"]: p
            for p in profiles
            if isinstance(p, dict)
            and p.get("endpoint")
            and p.get("model")
            and isinstance(p.get("id"), str)
            and p["id"]
        }
        if required_profile_ids:
            selected = [profile_map[pid] for pid in required_profile_ids if pid in profile_map]
            return selected if len(selected) == len(required_profile_ids) else None
        return list(profile_map.values())
    if not required_profile_ids and settings.get("endpoint") and settings.get("model"):
        return [settings]
    return []


def _inspect_model_profiles(
    db: Session,
    workspace_id: str,
    settings: dict[str, Any],
    *,
    required_profile_ids: set[str] | None = None,
) -> tuple[bool, bool, bool]:
    """Return (has_profile, has_valid_credential, has_local_profile)."""
    selected = _select_model_profiles(settings, required_profile_ids)
    if not selected:
        return False, False, False
    has_local = any(bool(p.get("is_local")) for p in selected)
    if required_profile_ids and any(
        not p.get("is_local") and not (isinstance(p.get("credential_id"), str) and p.get("credential_id"))
        for p in selected
    ):
        return True, False, has_local
    cred_ids = [
        cid
        for p in selected
        if not p.get("is_local")
        and isinstance((cid := p.get("credential_id")), str)
        and cid
    ]
    if not cred_ids:
        return True, has_local, has_local
    valid_ids = set(
        db.scalars(
            select(Credential.id).where(
                Credential.workspace_id == workspace_id,
                Credential.id.in_(cred_ids),
                Credential.kind.in_(MODEL_CREDENTIAL_KINDS),
            )
        ).all()
    )
    has_cred = (
        all(cid in valid_ids for cid in cred_ids)
        if required_profile_ids
        else (bool(valid_ids) or has_local)
    )
    return True, has_cred, has_local


def _inspect_eval_stage_engines(
    eval_stage_params: Mapping[str, Any] | None,
) -> tuple[list[str], dict[str, str | None], bool, bool, set[str]]:
    """Return (enabled_providers, versions, uses_script, requires_llm, required_profile_ids)."""
    if not isinstance(eval_stage_params, Mapping):
        return [], {}, False, False, set()
    try:
        normalized = normalize_stage_engines(eval_stage_params)
    except ValueError:
        normalized = []
    uses_script = not normalized and bool(eval_stage_params.get("script"))
    providers: list[str] = []
    versions: dict[str, str | None] = {}
    requires_llm = False
    profile_ids: set[str] = set()
    for eng in normalized:
        if not eng.get("enabled", True):
            continue
        provider = str(eng["provider"])
        providers.append(provider)
        versions[provider] = eng.get("version")
        raw_cfg = eng.get("config")
        cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
        for key in ("judge_profile_id", "target_profile_id", "profile_id"):
            val = cfg.get(key)
            if isinstance(val, str) and val.strip():
                profile_ids.add(val.strip())
        if provider == "deepeval":
            requires_llm = True
        elif provider == "promptfoo" and promptfoo_requires_llm(cfg):
            requires_llm = True
    legacy_models = eval_stage_params.get("model_config_json")
    if isinstance(legacy_models, Mapping) and legacy_models.get("mode") == "live":
        requires_llm = True
        for key in ("judge_profile_id", "target_profile_id", "profile_id"):
            val = legacy_models.get(key)
            if isinstance(val, str) and val.strip():
                profile_ids.add(val.strip())
    return providers, versions, uses_script, requires_llm, profile_ids


def _load_local_services(
    db: Session, ctx: AccessContext, project_id: str
) -> list[DevelopmentService]:
    binding_ids = list(
        db.scalars(
            scoped(ctx, LocalProjectBinding)
            .where(LocalProjectBinding.project_id == project_id)
            .with_only_columns(LocalProjectBinding.id)
        ).all()
    )
    if not binding_ids:
        return []
    services = list(
        db.scalars(
            scoped(ctx, DevelopmentService).where(
                DevelopmentService.binding_id.in_(binding_ids)
            )
        ).all()
    )
    services.sort(
        key=lambda svc: (
            0 if svc.confirmed_by else 1,
            _LOCAL_SERVICE_KIND_ORDER.get(svc.service_kind, 9),
            svc.name.lower(),
        )
    )
    return services


def _load_local_stack_evidence(
    db: Session, ctx: AccessContext, project_id: str
) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            scoped(ctx, LocalProjectBinding)
            .where(LocalProjectBinding.project_id == project_id)
            .order_by(LocalProjectBinding.created_at.asc())
        ).all()
    )
    return [
        row.local_stack_evidence_json
        for row in rows
        if isinstance(row.local_stack_evidence_json, dict)
    ]


def _extract_local_service_port(svc: DevelopmentService | None) -> int | None:
    if svc is None or not isinstance(svc.launch_profile_json, dict):
        return None
    raw_port = svc.launch_profile_json.get("port")
    if isinstance(raw_port, int) and not isinstance(raw_port, bool) and 1 <= raw_port <= 65535:
        return raw_port
    return None


def _compose_safe_service_name(svc: DevelopmentService | None) -> str | None:
    if svc is None:
        return None
    slug = re.sub(r"[^a-z0-9_-]+", "-", svc.name.lower()).strip("-_")
    if slug and SERVICE_NAME_RE.fullmatch(slug):
        return slug
    return None


def _extract_python_cmd_from_service(
    svc: DevelopmentService | None, port: int
) -> list[str] | None:
    if svc is None or not isinstance(svc.launch_profile_json, dict):
        return None
    profile = svc.launch_profile_json
    exe = str(profile.get("executable") or "").strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
    raw_args = profile.get("args")
    args = [str(a).strip() for a in raw_args if isinstance(a, str) and a.strip()] if isinstance(raw_args, list) else []
    if not exe:
        return None
    if exe.startswith("uvicorn") or ("-m" in args and "uvicorn" in args):
        start = args.index("uvicorn") + 1 if "uvicorn" in args else 0
        target = next((a for a in args[start:] if not a.startswith("-")), "")
        if _SAFE_MODULE_TARGET_RE.fullmatch(target):
            cmd = ["uvicorn", target]
            if "--factory" in args[start:]:
                cmd.append("--factory")
            return [*cmd, "--host", "0.0.0.0", "--port", str(port)]
    if exe.startswith("gunicorn") or ("-m" in args and "gunicorn" in args):
        start = args.index("gunicorn") + 1 if "gunicorn" in args else 0
        target = next((a for a in args[start:] if not a.startswith("-")), "")
        if _SAFE_MODULE_TARGET_RE.fullmatch(target):
            return ["gunicorn", target, "--bind", f"0.0.0.0:{port}"]
    if exe.startswith("python") and len(args) >= 2 and args[0] == "-m":
        mod = args[1]
        if _SAFE_MODULE_TARGET_RE.fullmatch(mod):
            return ["python", "-m", mod]
    if exe.startswith("python") and args and _SAFE_REL_SCRIPT_RE.fullmatch(args[0]) and ".." not in args[0].split("/"):
        return ["python", args[0]]
    return None


def _infer_python_cmd_from_files(files: Mapping[str, str], port: int) -> list[str]:
    candidates: list[tuple[int, str, str]] = []
    for path, content in sorted(files.items()):
        if not path.endswith(".py"):
            continue
        parts = path.split("/")
        if any(p.startswith("test") or p == "tests" for p in parts):
            continue
        if len(parts) > 3:
            continue
        if "FastAPI(" not in content and "Starlette(" not in content:
            continue
        mod = path[:-3].replace("/", ".")
        if not _SAFE_MODULE_TARGET_RE.fullmatch(mod):
            continue
        priority = 0 if parts[-1] in ("main.py", "app.py", "server.py") else 1
        candidates.append((priority, mod, content))
    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]))
        _, mod, content = candidates[0]
        has_top_app = bool(re.search(r"^\s*app\s*=\s*(?:FastAPI|Starlette|create_app)\s*\(", content, re.MULTILINE))
        has_factory = bool(re.search(r"^\s*def\s+create_app\s*\(", content, re.MULTILINE))
        if has_factory and not has_top_app:
            return ["uvicorn", f"{mod}:create_app", "--factory", "--host", "0.0.0.0", "--port", str(port)]
        return ["uvicorn", f"{mod}:app", "--host", "0.0.0.0", "--port", str(port)]
    return ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", str(port)]


def _pyproject_runtime_extras(pyproject_text: str) -> list[str]:
    try:
        parsed = tomllib.loads(pyproject_text)
    except tomllib.TOMLDecodeError:
        return []
    project_tbl = parsed.get("project")
    if not isinstance(project_tbl, dict):
        return []
    opt = project_tbl.get("optional-dependencies")
    if not isinstance(opt, dict):
        return []
    return [extra for extra in _RUNTIME_EXTRAS if extra in opt]


def _python_dockerfile_install_lines(files: Mapping[str, str]) -> list[str]:
    root_files = {p for p in files if "/" not in p}
    has_req_txt = "requirements.txt" in root_files
    extra_reqs = sorted(
        p
        for p in root_files
        if _PY_REQ_EXTRA_RE.fullmatch(p) and not _DEV_REQ_HINT_RE.search(p)
    )
    has_pyproject = "pyproject.toml" in root_files

    if has_req_txt:
        req_files = ["requirements.txt", *extra_reqs]
        req_flags = " ".join(f"-r {f}" for f in req_files)
        return [
            f"COPY {' '.join(req_files)} ./",
            f"RUN pip install --no-cache-dir {req_flags}",
            "COPY . .",
        ]
    if has_pyproject:
        extras = _pyproject_runtime_extras(files.get("pyproject.toml") or "")
        pkg_spec = f".[{','.join(extras)}]" if extras else "."
        install_parts = [pkg_spec, *(f"-r {f}" for f in extra_reqs)]
        return [
            "COPY . .",
            f"RUN pip install --no-cache-dir {' '.join(install_parts)}",
        ]
    if extra_reqs:
        req_flags = " ".join(f"-r {f}" for f in extra_reqs)
        return [
            f"COPY {' '.join(extra_reqs)} ./",
            f"RUN pip install --no-cache-dir {req_flags}",
            "COPY . .",
        ]
    return [
        "COPY requirements.txt ./",
        "RUN pip install --no-cache-dir -r requirements.txt",
        "COPY . .",
    ]


def _render_node_dockerfile(files: Mapping[str, str], port: int) -> str:
    pkg_dir = ""
    if "package.json" not in files:
        for candidate in ("web/package.json", "frontend/package.json", "client/package.json"):
            if candidate in files:
                pkg_dir = candidate.rsplit("/", 1)[0]
                break
    prefix = f"{pkg_dir}/" if pkg_dir else ""
    has_pnpm = f"{prefix}pnpm-lock.yaml" in files or "pnpm-lock.yaml" in files
    has_yarn = f"{prefix}yarn.lock" in files or "yarn.lock" in files
    pkg_text = files.get(f"{prefix}package.json") or ""
    start_cmd = '["npm", "start"]'
    try:
        pkg_data = json.loads(pkg_text) if pkg_text else {}
    except ValueError:
        pkg_data = {}
    scripts = pkg_data.get("scripts") if isinstance(pkg_data, dict) else None
    if has_pnpm:
        install = (
            f"COPY {prefix}package.json {prefix}pnpm-lock.yaml* ./\n"
            "RUN corepack enable && pnpm install --frozen-lockfile --prod\n"
        )
        start_cmd = '["pnpm", "start"]'
    elif has_yarn:
        install = (
            f"COPY {prefix}package.json {prefix}yarn.lock* ./\n"
            "RUN corepack enable && yarn install --frozen-lockfile --production\n"
        )
        start_cmd = '["yarn", "start"]'
    else:
        install = (
            f"COPY {prefix}package*.json ./\n"
            "RUN npm ci --omit=dev\n"
        )
    if isinstance(scripts, dict) and "start" not in scripts and "preview" in scripts:
        runner = "pnpm" if has_pnpm else ("yarn" if has_yarn else "npm")
        start_cmd = json.dumps([runner, "run", "preview", "--", "--host", "0.0.0.0", "--port", str(port)])
    copy_src = f"COPY {prefix} .\n" if pkg_dir else "COPY . .\n"
    return (
        "FROM node:22-alpine\n"
        "WORKDIR /app\n"
        f"{install}"
        f"{copy_src}"
        "USER node\n"
        f"EXPOSE {port}\n"
        f"CMD {start_cmd}\n"
    )


def _render_starter_templates(
    *,
    stack_languages: list[str],
    stack_frameworks: list[str],
    entry_service: str,
    port: int,
    missing_dockerfile: bool,
    missing_dockerignore: bool,
    missing_compose: bool,
    missing_dotenv_example: bool,
    repo_files: Mapping[str, str] | None = None,
    primary_local_service: DevelopmentService | None = None,
    detected_dependencies: Sequence[DetectedDependencyOption] = (),
) -> list[StarterTemplate]:
    templates: list[StarterTemplate] = []
    files = repo_files or {}
    has_python_manifest = (
        "pyproject.toml" in files
        or "requirements.txt" in files
        or any(_PY_REQ_EXTRA_RE.fullmatch(p) for p in files if "/" not in p)
    )
    is_python = (
        "Python" in stack_languages
        or "FastAPI" in stack_frameworks
        or has_python_manifest
    )
    is_node = (
        "TypeScript" in stack_languages
        or "JavaScript" in stack_languages
        or "Node.js" in stack_frameworks
        or "Vue" in stack_frameworks
        or "React" in stack_frameworks
        or "package.json" in files
    )

    if missing_dockerfile:
        if is_python:
            install_lines = _python_dockerfile_install_lines(files)
            cmd = _extract_python_cmd_from_service(primary_local_service, port) or _infer_python_cmd_from_files(files, port)
            df = "\n".join(
                [
                    "FROM python:3.12-slim",
                    "WORKDIR /app",
                    "ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1",
                    *install_lines,
                    "RUN useradd --create-home appuser && chown -R appuser:appuser /app",
                    "USER appuser",
                    f"EXPOSE {port}",
                    f"CMD {json.dumps(cmd)}",
                    "",
                ]
            )
        elif is_node:
            df = _render_node_dockerfile(files, port)
        else:
            df = (
                "FROM alpine:3.20\n"
                "WORKDIR /app\n"
                "COPY . .\n"
                f"EXPOSE {port}\n"
                'CMD ["./start.sh"]\n'
            )
        templates.append(
            StarterTemplate(
                path="Dockerfile",
                reason="Container build definition required for first-time deployment.",
                content=df,
            )
        )

    if missing_dockerignore:
        templates.append(
            StarterTemplate(
                path=".dockerignore",
                reason="Exclude local virtualenvs, secrets, and git history from container builds.",
                content=(
                    ".git\n.venv\n__pycache__\n*.pyc\nnode_modules\n"
                    ".env\n.env.*\n!.env.example\ndist\nbuild\n"
                ),
            )
        )

    if missing_compose or missing_dotenv_example:
        auto_selections = [
            StarterDependencySelection(
                kind=dep.kind,
                mode="COMPOSE",
                service_name=(
                    f"{dep.default_service_name}-svc"
                    if dep.default_service_name == entry_service
                    else dep.default_service_name
                ),
                image=dep.default_image,
            )
            for dep in detected_dependencies
            if dep.detected
        ]
        starter_bundle = render_starter_compose_bundle(
            entry_service=entry_service,
            port=port,
            protection_level="STANDARD",
            dependencies=auto_selections,
        )
        if missing_compose:
            templates.append(
                StarterTemplate(
                    path="docker-compose.yml",
                    reason="compose_guard-compliant REPO_COMPOSE deployment manifest with persistent named volume.",
                    content=starter_bundle.compose_yaml,
                )
            )
        if missing_dotenv_example:
            templates.append(
                StarterTemplate(
                    path=".env.example",
                    reason="Document non-secret environment variable keys; keep real values only in AgentOpsFlow encrypted env_bundle.",
                    content=starter_bundle.dotenv_example,
                )
            )

    return templates

