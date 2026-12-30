from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import re
from pathlib import Path, PurePosixPath
import shlex
import sys
from uuid import UUID

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import ValidationError

from app.adapters.protocols import BlueprintSpec, JsonObject, RenderedBlueprint
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.eval_policy import (
    evaluation_options,
    normalize_stage_engines,
    validate_attested_stage_policy,
)
from app.domains.evaluations.metric_registry import validate_metric_ownership
from app.schemas.blueprints import EvalStageConfig

TEMPLATE_VERSION = "declarative-v1"
TEMPLATE_NAME = "declarative_Jenkinsfile.j2"
CI_STAGES = (
    "checkout",
    "dependency_setup",
    "lint",
    "unit_tests",
    "integration_tests",
    "eval",
    "build_image",
)
CD_STAGES = (
    "gate",
    "deploy_test",
    "smoke",
    "manual_approval",
    "deploy",
    "health_check",
    "rollback",
)
STAGE_KEYS = frozenset((*CI_STAGES, *CD_STAGES))
SCRIPT_OVERRIDES = {
    "dependency_setup",
    "lint",
    "unit_tests",
    "integration_tests",
    "eval",
    "build_image",
}
DEPENDENCIES = {
    **{stage: {"checkout"} for stage in CI_STAGES if stage != "checkout"},
    **{stage: {"gate"} for stage in CD_STAGES if stage != "gate"},
    "smoke": {"gate", "deploy_test"},
    "health_check": {"gate", "deploy"},
}
_EVAL_ALLOWED_EXTRA = (
    "dataset_version_id",
    "engines",
    "model_config_json",
    "evaluator_type",
    "eval_config_hash",
    "trial_index",
    "execution_mode",
    "sut_artifact_sha256",
    "reference_knowledge_snapshot_id",
    "runtime_knowledge_snapshot_id",
    "retrieval_config_sha256",
)


@dataclass(frozen=True)
class JenkinsBlueprintSpec(BlueprintSpec):
    repository_url: str
    stack: dict[str, list[str]]
    commit_sha: str
    existing_jenkinsfile: bytes | None = field(repr=False)
    local_verification: bool = False
    source_snapshot_id: str | None = None
    detected_paths: tuple[str, ...] = ()
    stack_detected: bool = False


def invalid_blueprint(message: str) -> ServiceError:
    return ServiceError(422, "VALIDATION_ERROR", message)


def validate_eval_options(parameters: dict, *, existing: bool) -> dict:
    if "model_config_json" in parameters and not isinstance(parameters["model_config_json"], dict):
        raise invalid_blueprint("Invalid evaluator model configuration")
    try:
        options = evaluation_options(parameters)
    except ValueError as exc:
        raise invalid_blueprint(str(exc)) from None
    if existing and (
        options["total_trials"] > 1 or options["allow_cache"] or "eval_concurrency" in parameters
    ):
        raise invalid_blueprint("Statistical evaluation and caching require a generated Jenkinsfile")
    return options


def _validate_eval_engines_param(parameters: dict, *, existing: bool) -> None:
    if existing:
        raise invalid_blueprint("Composable eval engines require a generated Jenkinsfile")
    try:
        EvalStageConfig.model_validate(parameters)
        normalized = normalize_stage_engines(parameters)
    except (ValidationError, ValueError) as exc:
        raise invalid_blueprint(str(exc)) from None
    ownership = {
        e["provider"]: e["metrics"]
        for e in normalized
        if e["enabled"] and e["metrics"]
    }
    if ownership:
        try:
            validate_metric_ownership(ownership)
        except ValueError as exc:
            raise invalid_blueprint(str(exc)) from None


def _validate_eval_digests_and_uuids(parameters: dict) -> None:
    for digest_key in ("sut_artifact_sha256", "retrieval_config_sha256"):
        if digest_key in parameters:
            val = parameters[digest_key]
            if not isinstance(val, str) or not re.fullmatch("[0-9a-f]{64}", val):
                raise invalid_blueprint(f"Invalid {digest_key}")
    for uuid_key, err_label in (
        ("dataset_version_id", "Invalid dataset version ID"),
        ("reference_knowledge_snapshot_id", "Invalid reference knowledge snapshot ID"),
        ("runtime_knowledge_snapshot_id", "Invalid runtime knowledge snapshot ID"),
    ):
        if uuid_key in parameters:
            try:
                if str(UUID(str(parameters[uuid_key]))) != parameters[uuid_key]:
                    raise ValueError
            except ValueError:
                raise invalid_blueprint(err_label) from None


def _validate_eval_stage(parameters: dict, *, existing: bool, stage_enabled: bool) -> set[str]:
    allowed = set(_EVAL_ALLOWED_EXTRA)
    allowed.update(validate_eval_options(parameters, existing=existing))
    if "engines" in parameters:
        _validate_eval_engines_param(parameters, existing=existing)
    if "execution_mode" in parameters:
        try:
            validate_attested_stage_policy(
                parameters, existing_jenkinsfile=existing, enabled=stage_enabled
            )
        except ValueError as exc:
            raise invalid_blueprint(str(exc)) from None
    if "trial_index" in parameters and (
        type(parameters["trial_index"]) is not int
        or not 1 <= parameters["trial_index"] <= 2147483647
    ):
        raise invalid_blueprint("Invalid trial index")
    if "evaluator_type" in parameters and (
        not isinstance(parameters["evaluator_type"], str)
        or not 1 <= len(parameters["evaluator_type"]) <= 80
    ):
        raise invalid_blueprint("Invalid evaluator type")
    if "eval_config_hash" in parameters and not re.fullmatch(
        "[0-9a-f]{64}", str(parameters["eval_config_hash"])
    ):
        raise invalid_blueprint("Invalid evaluator configuration hash")
    _validate_eval_digests_and_uuids(parameters)
    return allowed


def _validate_stages(stages: tuple[JsonObject, ...], *, existing: bool) -> dict[str, JsonObject]:
    seen: set[str] = set()
    enabled: dict[str, JsonObject] = {}
    for stage in stages:
        key = stage.get("key")
        parameters = stage.get("parameters")
        if not isinstance(key, str) or key not in STAGE_KEYS or key in seen:
            raise invalid_blueprint("Stages must use distinct canonical keys")
        seen.add(key)
        if not isinstance(parameters, dict) or not isinstance(stage.get("enabled"), bool):
            raise invalid_blueprint("Invalid stage configuration")
        allowed = (
            {"timeout_minutes", "script"} if key in SCRIPT_OVERRIDES else {"timeout_minutes"}
        )
        if key == "eval":
            allowed.update(
                _validate_eval_stage(
                    parameters, existing=existing, stage_enabled=bool(stage["enabled"])
                )
            )
        if parameters.keys() - allowed:
            raise invalid_blueprint("Unsupported stage parameter")
        timeout = parameters.get("timeout_minutes", 10)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 1440:
            raise invalid_blueprint("Invalid stage timeout")
        if "script" in parameters:
            script = parameters["script"]
            if (
                not isinstance(script, str)
                or not script.strip()
                or "\0" in script
                or len(script) > 8192
            ):
                raise invalid_blueprint("Invalid stage script")
        if stage["enabled"]:
            enabled[key] = parameters
    preceding: set[str] = set()
    for key in enabled:
        if not DEPENDENCIES.get(key, set()).issubset(preceding):
            raise invalid_blueprint(
                f"Stage {key} requires its dependencies to be enabled earlier"
            )
        preceding.add(key)
    return enabled


def _default_eval_script(*, bound_dataset: bool) -> str:
    dataset_arg = (
        ".aof_dataset.jsonl"
        if bound_dataset
        else "${AOF_EVAL_DATASET:?Set the Eval Dataset path}"
    )
    return (
        'python3 /opt/aof/aof_eval_runner.py '
        f'--dataset "{dataset_arg}" '
        '--output eval_report.json '
        '--pipeline-run-id "${AOF_PIPELINE_RUN_ID:?Set the Pipeline Run ID}" '
        '--dataset-version-id "${AOF_DATASET_VERSION_ID:?Set the Dataset Version ID}" '
        '--commit-sha "$GIT_COMMIT_SHA"'
    )


_SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_SKIPPED_DISCOVERY_DIRS = frozenset(
    {"node_modules", "dist", "build", ".venv", "venv", ".git", "__pycache__"}
)


def _safe_rel_path(raw: str) -> str | None:
    cleaned = raw.strip().lstrip("./")
    if not cleaned:
        return "."
    parts = PurePosixPath(cleaned).parts
    if any(p in {"", ".", ".."} or p in _SKIPPED_DISCOVERY_DIRS for p in parts):
        return None
    if any(p.startswith(".") for p in parts[:-1]):
        return None
    normalized = "/".join(parts)
    return normalized if _SAFE_REL_PATH_RE.fullmatch(normalized) else None


def _extract_detected_node_dirs(detected_paths: tuple[str, ...]) -> list[str]:
    dirs: list[str] = []
    seen: set[str] = set()
    for raw in detected_paths:
        safe = _safe_rel_path(raw)
        if not safe or safe == ".":
            continue
        p = PurePosixPath(safe)
        if p.name != "package.json":
            continue
        parent = "." if p.parent == PurePosixPath(".") else p.parent.as_posix()
        if parent not in seen:
            seen.add(parent)
            dirs.append(parent)
    dirs.sort(key=lambda d: (0 if d == "." else 1, d.count("/"), d))
    return dirs


def _extract_detected_dockerfiles(detected_paths: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for raw in detected_paths:
        safe = _safe_rel_path(raw)
        if not safe or safe == ".":
            continue
        p = PurePosixPath(safe)
        if not (fnmatchcase(p.name, "Dockerfile*") or fnmatchcase(p.name.lower(), "*.dockerfile")):
            continue
        if safe not in seen:
            seen.add(safe)
            found.append(safe)
    found.sort(key=lambda f: (0 if f == "Dockerfile" else 1, f.count("/"), f))
    return found


def _extract_detected_python_dirs(detected_paths: tuple[str, ...]) -> list[str]:
    dirs: list[str] = []
    seen: set[str] = set()
    for raw in detected_paths:
        safe = _safe_rel_path(raw)
        if not safe or safe == ".":
            continue
        p = PurePosixPath(safe)
        if p.name not in {"pyproject.toml", "Pipfile", "setup.py", "setup.cfg"} and not fnmatchcase(
            p.name, "requirements*.txt"
        ):
            continue
        parent = "." if p.parent == PurePosixPath(".") else p.parent.as_posix()
        if parent not in seen:
            seen.add(parent)
            dirs.append(parent)
    dirs.sort(key=lambda d: (0 if d == "." else 1, d.count("/"), d))
    return dirs


def _extract_detected_req_files(detected_paths: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for raw in detected_paths:
        safe = _safe_rel_path(raw)
        if not safe or safe == ".":
            continue
        p = PurePosixPath(safe)
        if not fnmatchcase(p.name, "requirements*.txt"):
            continue
        if safe not in seen:
            seen.add(safe)
            found.append(safe)
    found.sort(key=lambda f: (0 if f == "requirements.txt" else 1, f.count("/"), f))
    return found


def _python_locate_snippet(detected_py_dirs: list[str]) -> str:
    if not detected_py_dirs or detected_py_dirs[0] == ".":
        return ""
    lines = ['PY_DIR="."', 'if [ ! -f pyproject.toml ] && [ ! -f setup.py ] && [ ! -f requirements.txt ]; then']
    for d in detected_py_dirs:
        if d == ".":
            continue
        q = shlex.quote(d)
        lines.append(
            f'  if [ "$PY_DIR" = "." ] && ( [ -f {q}/pyproject.toml ] || [ -f {q}/setup.py ] || [ -f {q}/requirements.txt ] ); then PY_DIR={q}; fi'
        )
    lines.append("fi")
    return "\n".join(lines)


def _python_dependency_setup(
    managers: list[str], detected_req_files: list[str], detected_py_dirs: list[str] = ()
) -> list[str]:
    locate = _python_locate_snippet(detected_py_dirs)
    cd_open = f'{locate}\n(cd "$PY_DIR"\n' if locate else ""
    cd_close = "\n)" if locate else ""
    if "uv" in managers:
        uv_sync = (
            f"{cd_open}"
            'UV_FLAGS=""\n'
            "if [ -f pyproject.toml ]; then\n"
            '  UV_FLAGS="$(python3 -c '
            "'import pathlib, tomllib; "
            'doc=tomllib.loads(pathlib.Path("pyproject.toml").read_text(encoding="utf-8")); '
            'want={"dev","test","tests","testing","ci"}; '
            'extras=[f"--extra {k}" for k in doc.get("project",{}).get("optional-dependencies",{}) if k.lower() in want]; '
            'groups=[f"--group {k}" for k in doc.get("dependency-groups",{}) if k.lower() in want]; '
            'print(" ".join([*extras, *groups]))'
            "' 2>/dev/null || true)\"\n"
            "fi\n"
            "# shellcheck disable=SC2086\n"
            "if [ -f uv.lock ]; then uv sync --locked $UV_FLAGS; else uv sync $UV_FLAGS; fi"
            f"{cd_close}"
        )
        return [uv_sync]
    if "poetry" in managers:
        return [f"{cd_open}POETRY_VIRTUALENVS_IN_PROJECT=true poetry install --no-interaction{cd_close}"]
    if "pdm" in managers:
        return [f"{cd_open}pdm install --no-self{cd_close}"]
    extra_req_files = [
        f
        for f in detected_req_files
        if "/" in f and not f.startswith(".")
    ]
    req_candidates = "requirements.txt requirements-*.txt requirements_*.txt"
    if extra_req_files:
        req_candidates += " " + " ".join(shlex.quote(f) for f in extra_req_files)
    pyproject_install = (
        "if [ -f pyproject.toml ]; then\n"
        '  EXTRAS="$(.venv/bin/python -c '
        "'import pathlib, tomllib; "
        'd=tomllib.loads(pathlib.Path("pyproject.toml").read_text(encoding="utf-8"))'
        '.get("project",{}).get("optional-dependencies",{}); '
        'want={"dev","test","tests","testing","web","api","server","app","ci"}; '
        'print(",".join(k for k in d if k.lower() in want))'
        "' 2>/dev/null || true)\"\n"
        '  if [ -n "$EXTRAS" ]; then .venv/bin/python -m pip install ".[$EXTRAS]"; '
        "else .venv/bin/python -m pip install .; fi\n"
        "fi"
    )
    req_install = (
        f"for _req in {req_candidates}; do\n"
        '  if [ -f "$_req" ]; then .venv/bin/python -m pip install -r "$_req"; fi\n'
        "done"
    )
    return [
        "if [ -f .python-version ]; then uv venv --seed .venv; "
        "else /opt/aof-pybase/bin/python -m venv --system-site-packages .venv; fi",
        pyproject_install,
        req_install,
    ]


def _python_integration_command(interpreter: str) -> list[str]:
    return [
        interpreter,
        (
            "rc=0\n"
            "if [ -d tests/integration ]; then\n"
            '  "$PY" -m pytest tests/integration --junitxml=junit-integration.xml || rc=$?\n'
            "elif [ -d integration_tests ]; then\n"
            '  "$PY" -m pytest integration_tests --junitxml=junit-integration.xml || rc=$?\n'
            "else\n"
            '  "$PY" -m pytest -m integration --junitxml=junit-integration.xml || rc=$?\n'
            "fi\n"
            'if [ "$rc" -eq 5 ]; then echo "No integration tests collected (pytest exit 5); skipping."; rc=0; fi\n'
            'if [ "$rc" -ne 0 ]; then exit "$rc"; fi'
        ),
    ]


def _node_locate_snippet(detected_node_dirs: list[str], fallback_manager: str) -> str:
    lines = ['NODE_DIR=""']
    for d in detected_node_dirs:
        if d == ".":
            lines.append('if [ -z "$NODE_DIR" ] && [ -f package.json ]; then NODE_DIR="."; fi')
        else:
            q = shlex.quote(d)
            lines.append(
                f'if [ -z "$NODE_DIR" ] && [ -f {q}/package.json ]; then NODE_DIR={q}; fi'
            )
    if "." not in detected_node_dirs:
        lines.append('if [ -z "$NODE_DIR" ] && [ -f package.json ]; then NODE_DIR="."; fi')
    lines.extend(
        (
            'if [ -z "$NODE_DIR" ]; then',
            "  for _pkg in */package.json */*/package.json; do",
            '    case "$_pkg" in',
            "      node_modules/*|*/node_modules/*|.*/*|dist/*|build/*|.venv/*|venv/*) continue ;;",
            "    esac",
            '    if [ -f "$_pkg" ]; then NODE_DIR="${_pkg%/package.json}"; break; fi',
            "  done",
            "fi",
            f'PM="{fallback_manager}"',
            'if [ -n "$NODE_DIR" ]; then',
            '  if [ -f "$NODE_DIR/bun.lockb" ] || [ -f "$NODE_DIR/bun.lock" ]; then PM="bun";',
            '  elif [ -f "$NODE_DIR/pnpm-lock.yaml" ]; then PM="pnpm";',
            '  elif [ -f "$NODE_DIR/yarn.lock" ]; then PM="yarn";',
            '  elif [ -f "$NODE_DIR/package-lock.json" ]; then PM="npm"; fi',
            "fi",
        )
    )
    return "\n".join(lines)


def _node_stage_commands(
    managers: list[str],
    test_runners: list[str],
    detected_node_dirs: list[str],
) -> tuple[str, str, str, str]:
    fallback = next(
        (name for name in ("bun", "pnpm", "yarn") if name in managers), "npm"
    )
    locate = _node_locate_snippet(detected_node_dirs, fallback)
    install = (
        f"{locate}\n"
        'if [ -n "$NODE_DIR" ]; then (\n'
        '  cd "$NODE_DIR"\n'
        '  case "$PM" in\n'
        "    bun) if [ -f bun.lockb ] || [ -f bun.lock ]; then bun install --frozen-lockfile; else bun install; fi ;;\n"
        "    pnpm) if [ -f pnpm-lock.yaml ]; then pnpm install --frozen-lockfile; else pnpm install; fi ;;\n"
        "    yarn) if [ -f yarn.lock ]; then yarn install --frozen-lockfile; else yarn install; fi ;;\n"
        "    *) if [ -f package-lock.json ]; then npm ci; else npm install; fi ;;\n"
        "  esac\n"
        "); fi"
    )
    lint = (
        f"{locate}\n"
        'if [ -n "$NODE_DIR" ] && grep -q \'"lint"\' "$NODE_DIR/package.json"; then\n'
        '  (cd "$NODE_DIR" && "$PM" run lint)\n'
        "fi"
    )
    if "Vitest" in test_runners:
        vitest_run = (
            '  case "$PM" in\n'
            '    bun) bunx vitest run {target}--reporter=junit --outputFile="$OUT_FILE" ;;\n'
            '    pnpm) pnpm exec vitest run {target}--reporter=junit --outputFile="$OUT_FILE" ;;\n'
            '    yarn) yarn vitest run {target}--reporter=junit --outputFile="$OUT_FILE" ;;\n'
            '    *) npm exec -- vitest run {target}--reporter=junit --outputFile="$OUT_FILE" ;;\n'
            "  esac\n"
        )
        unit = (
            f"{locate}\n"
            'if [ -n "$NODE_DIR" ]; then\n'
            '  ROOT_DIR="$(pwd)"\n'
            '  if [ "$NODE_DIR" = "." ]; then OUT_FILE="$ROOT_DIR/junit-unit.xml"; else OUT_FILE="$ROOT_DIR/junit-frontend.xml"; fi\n'
            '  (cd "$NODE_DIR"\n'
            + vitest_run.format(target="")
            + "  )\n"
            "fi"
        )
        integration = (
            f"{locate}\n"
            'if [ -n "$NODE_DIR" ] && [ -d "$NODE_DIR/tests/integration" ]; then\n'
            '  ROOT_DIR="$(pwd)"\n'
            '  if [ "$NODE_DIR" = "." ]; then OUT_FILE="$ROOT_DIR/junit-integration.xml"; else OUT_FILE="$ROOT_DIR/junit-frontend-integration.xml"; fi\n'
            '  (cd "$NODE_DIR"\n'
            + vitest_run.format(target="tests/integration ")
            + "  )\n"
            "fi"
        )
    else:
        unit = (
            f"{locate}\n"
            'if [ -n "$NODE_DIR" ] && grep -q \'"test"\' "$NODE_DIR/package.json"; then\n'
            '  (cd "$NODE_DIR" && "$PM" test)\n'
            "fi"
        )
        integration = (
            f"{locate}\n"
            'if [ -n "$NODE_DIR" ] && grep -q \'"test:integration"\' "$NODE_DIR/package.json"; then\n'
            '  (cd "$NODE_DIR" && "$PM" run test:integration)\n'
            "fi"
        )
    return install, lint, unit, integration


def _build_image_command(detected_dockerfiles: list[str]) -> str:
    candidates = ["Dockerfile", *(f for f in detected_dockerfiles if f != "Dockerfile")]
    quoted = " ".join(shlex.quote(f) for f in candidates)
    return (
        'DOCKERFILE=""\n'
        f"for _df in {quoted}; do\n"
        '  if [ -f "$_df" ]; then DOCKERFILE="$_df"; break; fi\n'
        "done\n"
        'if [ -z "$DOCKERFILE" ]; then\n'
        '  echo "No Dockerfile found in workspace for build_image stage." >&2\n'
        "  exit 1\n"
        "fi\n"
        'DOCKERFILE_DIR="$(dirname "$DOCKERFILE")"\n'
        'DOCKERFILE_NAME="$(basename "$DOCKERFILE")"\n'
        'if [ -n "${BUILDKIT_HOST:-}" ] && command -v buildctl >/dev/null 2>&1; then\n'
        '  buildctl build --frontend dockerfile.v0 --local context=. --local dockerfile="$DOCKERFILE_DIR" --opt filename="$DOCKERFILE_NAME" --output type=oci,dest=image.oci\n'
        "elif command -v docker >/dev/null 2>&1; then\n"
        '  docker build -f "$DOCKERFILE" -t "aof-build:${GIT_COMMIT_SHA:-local}" .\n'
        "else\n"
        '  echo "Neither BUILDKIT_HOST+buildctl nor docker CLI is available to build container images." >&2\n'
        "  exit 1\n"
        "fi"
    )


def recommended_ci_stages(stack: dict[str, list[str]]) -> list[dict[str, object]]:
    """Return default CI stage enablement (build_image disabled unless Dockerfile exists)."""
    has_dockerfile = "Dockerfile" in (stack.get("container_manifests") or ())
    default_enabled = {"checkout", "dependency_setup", "lint", "unit_tests"}
    if has_dockerfile:
        default_enabled.add("build_image")
    return [
        {"key": key, "enabled": key in default_enabled, "parameters": {}}
        for key in CI_STAGES
    ]


def _defaults(
    stack: dict[str, list[str]], detected_paths: tuple[str, ...] = ()
) -> dict[str, str]:
    managers = stack["package_managers"]
    python = (
        "Python" in stack["languages"]
        or "Pytest" in stack["test_runners"]
        or bool({"pip", "poetry", "uv", "pdm", "conda"}.intersection(managers))
    )
    node = bool(
        {"JavaScript", "TypeScript"}.intersection(stack["languages"])
        or {"Node.js", "Vue", "React", "Next.js", "Nuxt", "Hono", "NestJS"}.intersection(
            stack["frameworks"]
        )
        or bool({"Vitest", "Jest", "Playwright", "Mocha", "Node Test"}.intersection(stack["test_runners"]))
        or {"npm", "yarn", "pnpm", "bun"}.intersection(managers)
    )
    dependency_setup: list[str] = []
    lint: list[str] = []
    unit: list[str] = []
    integration: list[str] = []
    py_dirs = _extract_detected_python_dirs(detected_paths)
    py_locate = _python_locate_snippet(py_dirs)
    interpreter = (
        f'{py_locate}\nif [ -x "$PY_DIR/.venv/bin/python" ]; then PY="$(cd "$PY_DIR" && pwd)/.venv/bin/python"; '
        "elif [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=/opt/aof-pybase/bin/python; fi"
        if py_locate
        else "if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=/opt/aof-pybase/bin/python; fi"
    )
    if python:
        dependency_setup.extend(
            _python_dependency_setup(
                managers, _extract_detected_req_files(detected_paths), py_dirs
            )
        )
        lint.extend((interpreter, '"$PY" -m compileall -q -x "/[.][^/]+" .'))
        if py_locate:
            unit.extend(
                (
                    interpreter,
                    'ROOT_DIR="$(pwd)"\n(cd "$PY_DIR" && "$PY" -m pytest --junitxml="$ROOT_DIR/junit-unit.xml")',
                )
            )
        else:
            unit.extend((interpreter, '"$PY" -m pytest --junitxml=junit-unit.xml'))
        integration.extend(_python_integration_command(interpreter))
    if node:
        n_dep, n_lint, n_unit, n_int = _node_stage_commands(
            managers,
            stack["test_runners"],
            _extract_detected_node_dirs(detected_paths),
        )
        dependency_setup.append(n_dep)
        lint.append(n_lint)
        unit.append(n_unit)
        integration.append(n_int)
    fallback_integration = "\n".join(_python_integration_command(interpreter))
    return {
        "dependency_setup": "\n".join(dependency_setup) or ":",
        "lint": "\n".join(lint)
        or "if [ -d .git ]; then git diff --check HEAD; else :; fi",
        "unit_tests": "\n".join(unit)
        or f'{interpreter}\n"$PY" -m pytest --junitxml=junit-unit.xml',
        "integration_tests": "\n".join(integration) or fallback_integration,
        "eval": _default_eval_script(bound_dataset=True),
        "build_image": _build_image_command(_extract_detected_dockerfiles(detected_paths)),
    }


def _default_pipeline_templates_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "templates" / "pipelines"
        if bundled.is_dir():
            return bundled
    here = Path(__file__).resolve()
    if len(here.parents) > 4:
        repo_templates = here.parents[4] / "templates" / "pipelines"
        if repo_templates.is_dir():
            return repo_templates
    return Path("/templates/pipelines")


class DeclarativeJenkinsfileGenerator:
    def __init__(self, templates: Path | None = None):
        if templates is None:
            templates = _default_pipeline_templates_dir()
        self.environment = Environment(
            loader=FileSystemLoader(templates),
            undefined=StrictUndefined,
            keep_trailing_newline=True,
            autoescape=False,
        )

    def render(self, ctx: AccessContext, spec: BlueprintSpec) -> RenderedBlueprint:
        if (
            not isinstance(spec, JenkinsBlueprintSpec)
            or spec.template_revision != TEMPLATE_VERSION
        ):
            raise invalid_blueprint("Unsupported Blueprint template")
        enabled = _validate_stages(spec.stages, existing=spec.jenkinsfile_mode == "EXISTING")
        stage_config: JsonObject = {
            "stages": list(spec.stages),
            "commit_sha": spec.commit_sha,
        }
        if spec.source_snapshot_id is not None:
            stage_config["source_snapshot_id"] = spec.source_snapshot_id
        if spec.jenkinsfile_mode == "EXISTING":
            if spec.existing_jenkinsfile is None:
                raise invalid_blueprint(
                    "No readable root Jenkinsfile at the pinned commit"
                )
            try:
                return RenderedBlueprint(
                    stage_config, spec.existing_jenkinsfile.decode("utf-8")
                )
            except UnicodeDecodeError:
                raise invalid_blueprint(
                    "The repository Jenkinsfile must be UTF-8"
                ) from None
        if spec.jenkinsfile_mode != "GENERATED":
            raise invalid_blueprint("Unsupported Jenkinsfile mode")
        if not set(enabled).intersection(CI_STAGES):
            raise invalid_blueprint("Enable at least one CI stage")

        if (
            "build_image" in enabled
            and "script" not in enabled["build_image"]
            and spec.stack_detected
            and "Dockerfile" not in (spec.stack.get("container_manifests") or ())
        ):
            raise invalid_blueprint(
                "Cannot enable build_image stage because no Dockerfile was detected in stack profile; add a Dockerfile, update stack overrides, or provide a custom build script"
            )

        defaults = _defaults(spec.stack, spec.detected_paths)
        eval_params = enabled.get("eval", {})
        defaults["eval"] = _default_eval_script(
            bound_dataset="dataset_version_id" in eval_params
        )
        stages = {}
        for key, parameters in enabled.items():
            if key in CI_STAGES:
                stages[key] = {
                    "timeout_minutes": parameters.get("timeout_minutes", 10),
                    "bound_dataset": "dataset_version_id" in parameters,
                    "script": "set -eu\n"
                    + str(parameters.get("script", defaults.get(key, ":"))),
                }
        text = self.environment.get_template(TEMPLATE_NAME).render(
            stages=stages,
            repository_url=spec.repository_url,
            trusted_cd=False,
            local_verification=spec.local_verification,
        )
        return RenderedBlueprint(stage_config, text)
