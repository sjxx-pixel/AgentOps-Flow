from dataclasses import dataclass, field
import re
from pathlib import Path
from uuid import UUID

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app.adapters.protocols import BlueprintSpec, JsonObject, RenderedBlueprint
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.eval_policy import evaluation_options, validate_attested_stage_policy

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


@dataclass(frozen=True)
class JenkinsBlueprintSpec(BlueprintSpec):
    repository_url: str
    stack: dict[str, list[str]]
    commit_sha: str
    existing_jenkinsfile: bytes | None = field(repr=False)
    local_verification: bool = False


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


def _validate_stages(stages: tuple[JsonObject, ...], *, existing: bool) -> dict[str, JsonObject]:
    seen: set[str] = set()
    enabled: dict[str, JsonObject] = {}
    for stage in stages:
        key = stage.get("key")
        parameters = stage.get("parameters")
        if not isinstance(key, str) or key not in STAGE_KEYS or key in seen:
            raise invalid_blueprint("Stages must use distinct canonical keys")
        seen.add(key)
        if not isinstance(parameters, dict) or not isinstance(
            stage.get("enabled"), bool
        ):
            raise invalid_blueprint("Invalid stage configuration")
        allowed = (
            {"timeout_minutes", "script"}
            if key in SCRIPT_OVERRIDES
            else {"timeout_minutes"}
        )
        if key == 'eval':
            allowed.update(
                (
                    "dataset_version_id",
                    "model_config_json",
                    "evaluator_type",
                    "eval_config_hash",
                    "trial_index",
                    "execution_mode",
                    "sut_artifact_sha256",
                    "judge_fingerprint_sha256",
                )
            )
            allowed.update(validate_eval_options(parameters, existing=existing))
            if "execution_mode" in parameters:
                try:
                    validate_attested_stage_policy(
                        parameters,
                        existing_jenkinsfile=existing,
                        enabled=bool(stage["enabled"]),
                    )
                except ValueError as exc:
                    raise invalid_blueprint(str(exc)) from None
            if "trial_index" in parameters and (type(parameters["trial_index"]) is not int or not 1 <= parameters["trial_index"] <= 2147483647):
                raise invalid_blueprint("Invalid trial index")
            if "evaluator_type" in parameters and (not isinstance(parameters["evaluator_type"],str) or not 1 <= len(parameters["evaluator_type"]) <= 80):
                raise invalid_blueprint("Invalid evaluator type")
            if "eval_config_hash" in parameters and not re.fullmatch("[0-9a-f]{64}",str(parameters["eval_config_hash"])):
                raise invalid_blueprint("Invalid evaluator configuration hash")
            for digest_key in ("sut_artifact_sha256", "judge_fingerprint_sha256"):
                if digest_key in parameters:
                    val = parameters[digest_key]
                    if not isinstance(val, str) or not re.fullmatch("[0-9a-f]{64}", val):
                        raise invalid_blueprint(f"Invalid {digest_key}")
            if 'dataset_version_id' in parameters:
                try:
                    if str(UUID(str(parameters['dataset_version_id']))) != parameters['dataset_version_id']:
                        raise ValueError
                except ValueError:
                    raise invalid_blueprint('Invalid dataset version ID') from None
        if parameters.keys() - allowed:
            raise invalid_blueprint("Unsupported stage parameter")
        timeout = parameters.get("timeout_minutes", 10)
        if (
            not isinstance(timeout, int)
            or isinstance(timeout, bool)
            or not 1 <= timeout <= 1440
        ):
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


def _defaults(stack: dict[str, list[str]]) -> dict[str, str]:
    managers = stack["package_managers"]
    python = (
        "Python" in stack["languages"]
        or "Pytest" in stack["test_runners"]
        or bool({"pip", "poetry", "uv"}.intersection(managers))
    )
    node = bool(
        {"JavaScript", "TypeScript"}.intersection(stack["languages"])
        or {"Node.js", "Vue", "React"}.intersection(stack["frameworks"])
        or "Vitest" in stack["test_runners"]
        or {"npm", "yarn", "pnpm"}.intersection(managers)
    )
    dependency_setup: list[str] = []
    lint: list[str] = []
    unit: list[str] = []
    integration: list[str] = []
    interpreter = "if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=/opt/aof-pybase/bin/python; fi"
    if python:
        if "uv" in managers:
            dependency_setup.append("uv sync --locked")
        elif "poetry" in managers:
            dependency_setup.append(
                "POETRY_VIRTUALENVS_IN_PROJECT=true poetry install --no-interaction"
            )
        else:
            dependency_setup.extend(
                (
                    "if [ -f .python-version ]; then uv venv --seed .venv; "
                    "else /opt/aof-pybase/bin/python -m venv --system-site-packages .venv; fi",
                    "if [ -f requirements.txt ]; then .venv/bin/python -m pip install -r requirements.txt; "
                    "elif [ -f pyproject.toml ]; then .venv/bin/python -m pip install .; fi",
                )
            )
        lint.extend((interpreter, '"$PY" -m compileall -q -x "/[.][^/]+" .'))
        unit.extend((interpreter, '"$PY" -m pytest --junitxml=junit-unit.xml'))
        integration.extend(
            (
                interpreter,
                '"$PY" -m pytest -m integration --junitxml=junit-integration.xml',
            )
        )
    if node:
        manager = next((name for name in ("pnpm", "yarn") if name in managers), "npm")
        install_cmd = {
            "pnpm": "pnpm install --frozen-lockfile",
            "yarn": "yarn install --frozen-lockfile",
            "npm": "if [ -f package-lock.json ]; then npm ci; else npm install; fi",
        }[manager]
        dependency_setup.append(
            f"if [ -f package.json ]; then {install_cmd}; "
            f"elif [ -f frontend/package.json ]; then (cd frontend && {install_cmd}); fi"
        )
        lint.append(
            f'if [ -f package.json ] && grep -q \'"lint"\' package.json; then {manager} run lint; '
            f'elif [ -f frontend/package.json ] && grep -q \'"lint"\' frontend/package.json; then (cd frontend && {manager} run lint); fi'
        )
        if "Vitest" in stack["test_runners"]:
            command = {
                "npm": "npm exec -- vitest",
                "pnpm": "pnpm exec vitest",
                "yarn": "yarn vitest",
            }[manager]
            unit.append(
                f"if [ -f package.json ]; then {command} run --reporter=junit --outputFile=junit-unit.xml; "
                f"elif [ -f frontend/package.json ]; then (cd frontend && {command} run --reporter=junit --outputFile=../junit-frontend.xml); fi"
            )
            integration.append(
                f"if [ -f package.json ]; then {command} run tests/integration --reporter=junit --outputFile=junit-integration.xml; "
                f"elif [ -f frontend/package.json ]; then (cd frontend && {command} run tests/integration --reporter=junit --outputFile=../junit-frontend-integration.xml); fi"
            )
        else:
            unit.append(
                f'if [ -f package.json ] && grep -q \'"test"\' package.json; then {manager} test; '
                f'elif [ -f frontend/package.json ] && grep -q \'"test"\' frontend/package.json; then (cd frontend && {manager} test); fi'
            )
            integration.append(
                f'if [ -f package.json ] && grep -q \'"test:integration"\' package.json; then {manager} run test:integration; '
                f'elif [ -f frontend/package.json ] && grep -q \'"test:integration"\' frontend/package.json; then (cd frontend && {manager} run test:integration); fi'
            )
    return {
        "dependency_setup": "\n".join(dependency_setup) or ":",
        "lint": "\n".join(lint) or "git diff --check HEAD",
        "unit_tests": "\n".join(unit)
        or f'{interpreter}\n"$PY" -m pytest --junitxml=junit-unit.xml',
        "integration_tests": "\n".join(integration)
        or f'{interpreter}\n"$PY" -m pytest -m integration --junitxml=junit-integration.xml',
        "eval": (
            f'{interpreter}\n"$PY" -m eval.run_eval --output eval_report.json '
            '--dataset ".aof_dataset.jsonl" '
            '--pipeline-run-id "${AOF_PIPELINE_RUN_ID:?Set the Pipeline Run ID}" '
            '--dataset-version-id "${AOF_DATASET_VERSION_ID:?Set the Dataset Version ID}" '
            '--commit-sha "$GIT_COMMIT_SHA"'
        ),
        "build_image": (
            ': "${BUILDKIT_HOST:?Configure an isolated BuildKit builder}"\n'
            "buildctl build --frontend dockerfile.v0 --local context=. "
            "--local dockerfile=. --output type=oci,dest=image.oci"
        ),
    }


class DeclarativeJenkinsfileGenerator:
    def __init__(self, templates: Path | None = None):
        if templates is None:
            templates = Path(__file__).resolve().parents[4] / "templates" / "pipelines"
            if not templates.is_dir():
                templates = Path("/templates/pipelines")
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

        defaults = _defaults(spec.stack)
        if 'dataset_version_id' not in enabled.get('eval', {}):
            defaults['eval'] = defaults['eval'].replace('.aof_dataset.jsonl', '${AOF_EVAL_DATASET:?Set the Eval Dataset path}')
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
