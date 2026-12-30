"""Regression suite across 28 real public GitHub OSS Agent skeletons + monorepo/multi-PM/false-block edge cases."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.adapters.deploy.compose_guard import validate_repo_compose
from app.adapters.detector import RuleBasedProjectDetector
from app.adapters.generator import (
    DeclarativeJenkinsfileGenerator,
    JenkinsBlueprintSpec,
    recommended_ci_stages,
)
from app.adapters.git.files import Blob, scan_files
from app.core.context import AccessContext
from app.core.redaction import Redactor
from app.models import Project
from app.project_readiness.ci_cd_checks import _check_cd_packaging, _check_ci_basics
from app.project_readiness.models_and_scan import (
    _RepoSnapshot,
    _extract_required_env_keys,
    _find_compose_in_files,
)

FIXTURE_PATH = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "oss_agent_skeletons"
    / "public_oss_agents.json"
)
OSS_CORPUS: list[dict] = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
CTX = AccessContext(
    principal="oss-corpus-tester",
    workspace_id="ws-oss-corpus",
    role="admin",
    correlation_id="corr-oss-corpus",
)


def test_corpus_has_at_least_25_distinct_public_github_oss_agent_repos() -> None:
    assert len(OSS_CORPUS) >= 25
    repos = [item["repo"] for item in OSS_CORPUS]
    assert len(repos) == len(set(repos))
    for item in OSS_CORPUS:
        assert "/" in item["repo"]
        assert len(item["commit_sha"]) == 40
        assert isinstance(item["files"], dict) and item["files"]


@pytest.mark.parametrize(
    "skeleton",
    OSS_CORPUS,
    ids=[item["repo"] for item in OSS_CORPUS],
)
def test_public_oss_agent_skeleton_detection_ci_generation_and_zero_false_ci_block(
    skeleton: dict,
) -> None:
    files_map: dict[str, str] = dict(skeleton["files"])
    # Include extra deep monorepo manifest paths (empty lock/package stubs) to exercise >64 file trees
    for extra in skeleton.get("extra_manifest_paths") or ():
        files_map.setdefault(extra, "{}\n" if extra.endswith(".json") else "")

    blobs = [
        Blob(path, "a" * 40, len(content.encode("utf-8")))
        for path, content in files_map.items()
    ]
    scan = scan_files(blobs, lambda b: files_map[b.path].encode("utf-8"))
    detector = RuleBasedProjectDetector()
    profile = detector.detect(CTX, scan.files)

    # Every public OSS Agent repo must detect at least one language and one package manager
    assert profile.languages, f"No language detected for {skeleton['repo']}"
    assert profile.package_managers, f"No package manager detected for {skeleton['repo']}"

    stack_dict = {
        "languages": list(profile.languages),
        "frameworks": list(profile.frameworks),
        "package_managers": list(profile.package_managers),
        "test_runners": list(profile.test_runners),
        "container_manifests": list(profile.container_manifests),
        "entry_service": profile.entry_service,
        "detected_port": profile.detected_port,
    }

    # Generated CI Jenkinsfile must render cleanly with zero validation errors
    generator = DeclarativeJenkinsfileGenerator()
    spec = JenkinsBlueprintSpec(
        repository_url=f"https://github.com/{skeleton['repo']}",
        stack=stack_dict,
        commit_sha=skeleton["commit_sha"],
        existing_jenkinsfile=None,
        jenkinsfile_mode="GENERATED",
        template_revision="declarative-v1",
        stages=tuple(recommended_ci_stages(stack_dict)),
        detected_paths=tuple(f.path for f in scan.files),
        stack_detected=True,
    )
    rendered = generator.render(CTX, spec)
    assert "pipeline {" in rendered.text

    # CI readiness basics must have ZERO false-positive BLOCKED checks across all 28 OSS repos
    scanned_map = {f.path: f.content.decode("utf-8", "replace") for f in scan.files}
    c_path, c_text = _find_compose_in_files(scanned_map, "docker-compose.yml")
    proj = Project(
        id="proj-oss",
        workspace_id=CTX.workspace_id,
        slug="oss-agent",
        name=skeleton["repo"],
        provider="github",
        repository_url=f"https://github.com/{skeleton['repo']}",
        default_branch=skeleton["default_branch"],
    )
    repo_snap = _RepoSnapshot(
        status="SCANNED",
        commit_sha=skeleton["commit_sha"],
        files=scanned_map,
        has_dockerignore=".dockerignore" in files_map,
        dockerignore_text=files_map.get(".dockerignore"),
        gitignore_text=files_map.get(".gitignore"),
        dotenv_example_text=files_map.get(".env.example") or files_map.get(".env.sample"),
        compose_path=c_path,
        compose_text=c_text,
    )
    ci_checks = []
    _check_ci_basics(
        project=proj,
        repo=repo_snap,
        effective_stack=stack_dict,
        blueprints=[type("BP", (), {"revision": 1})()],
        jenkins_url="http://127.0.0.1:18080",
        enable_repair=False,
        checks=ci_checks,
        sensitive=[],
    )
    ci_blocked = [c for c in ci_checks if c.status == "BLOCKED"]
    assert ci_blocked == [], f"Unexpected CI BLOCKED on {skeleton['repo']}: {ci_blocked}"


def test_monorepo_shallow_first_manifest_priority_under_64_file_cap() -> None:
    """70 deep packages/pkg-XX/package.json files must never evict root pnpm-lock.yaml or pyproject.toml."""
    files_map = {
        f"apps/pkg-{i:02d}/package.json": '{"name": "sub"}\n' for i in range(70)
    }
    files_map["package.json"] = '{"name": "root", "packageManager": "pnpm@9.12.0"}\n'
    files_map["pnpm-lock.yaml"] = ""
    files_map["pyproject.toml"] = '[project]\nname = "agent"\ndependencies = ["pydantic-ai"]\n[tool.pdm]\n'
    files_map["pdm.lock"] = "x" * (300 * 1024)  # >256 KiB lockfile must still register via NAME_ONLY_MANIFESTS

    blobs = [Blob(p, "b" * 40, len(c.encode("utf-8"))) for p, c in files_map.items()]
    scan = scan_files(blobs, lambda b: files_map[b.path].encode("utf-8"))
    scanned_paths = {f.path for f in scan.files}
    assert {"package.json", "pnpm-lock.yaml", "pyproject.toml", "pdm.lock"}.issubset(scanned_paths)

    profile = RuleBasedProjectDetector().detect(CTX, scan.files)
    assert "pnpm" in profile.package_managers
    assert "pdm" in profile.package_managers
    assert "PydanticAI" in profile.frameworks


def test_multi_package_managers_bun_conda_setup_py_and_custom_dockerfile() -> None:
    files_map = {
        "package.json": '{"name": "web", "packageManager": "bun@1.2.2", "scripts": {"test": "bun test"}}\n',
        "bun.lock": "x" * (400 * 1024),
        "environment.yml": "name: agent-env\ndependencies:\n  - python=3.12\n  - pip:\n    - crewai>=0.80\n    - fastmcp\n",
        "setup.py": 'from setuptools import setup\nsetup(name="legacy", install_requires=["dspy-ai>=2.5"])\n',
        "docker/api.dockerfile": "FROM python:3.12-slim\nEXPOSE 8090\n",
    }
    blobs = [Blob(p, "c" * 40, len(c.encode("utf-8"))) for p, c in files_map.items()]
    scan = scan_files(blobs, lambda b: files_map[b.path].encode("utf-8"))
    profile = RuleBasedProjectDetector().detect(CTX, scan.files)

    assert {"bun", "conda", "pip"}.issubset(set(profile.package_managers))
    assert {"CrewAI", "MCP", "DSPy"}.issubset(set(profile.frameworks))
    assert "Node Test" in profile.test_runners
    assert "Dockerfile" in profile.container_manifests
    assert profile.detected_port == 8090


def test_eliminate_false_blocked_on_image_only_compose_subdir_mounts_and_env_keys() -> None:
    # 1. Subdirectory Compose mounting ../../ (inside repo root!) passes compose_guard, while ../../../ fails closed
    subdir_compose = (
        "services:\n"
        "  agent:\n"
        "    image: ghcr.io/example/agent:0.9.0\n"
        "    ports:\n"
        '      - "127.0.0.1:8080:8080"\n'
        "    volumes:\n"
        "      - ../../:/workspace\n"
        "    environment:\n"
        "      - OPENAI_API_KEY=${OPENAI_API_KEY}\n"
        "      - REDIS_PASSWORD=${REDIS_PASSWORD:-}\n"
        "      - OPTIONAL_SENTRY_DSN=${OPTIONAL_SENTRY_DSN}\n"
    )
    validate_repo_compose(
        subdir_compose, "agent", compose_relpath="containers/dev/compose.yml"
    )
    with pytest.raises(ValueError, match="escapes repository root"):
        validate_repo_compose(
            subdir_compose.replace("../../:/workspace", "../../../outside:/workspace"),
            "agent",
            compose_relpath="containers/dev/compose.yml",
        )

    # 2. Image-only Compose without a local Dockerfile must NOT be falsely BLOCKED on dockerfile check
    proj = Project(
        id="p-img",
        workspace_id=CTX.workspace_id,
        slug="img-only",
        name="Image Only Agent",
        provider="github",
        repository_url="https://github.com/example/agent",
        default_branch="main",
    )
    dotenv_example = (
        "MAX_TOKENS=4096\n"
        "TOKENIZER_PARALLELISM=false\n"
        "BYPASS_CACHE=false\n"
        "LANGFUSE_PUBLIC_KEY=\n"
        "LANGFUSE_SECRET_KEY=\n"
        "OPTIONAL_SENTRY_DSN=\n"
        "OPENAI_API_KEY=your_openai_api_key\n"
    )
    snap = _RepoSnapshot(
        status="SCANNED",
        commit_sha="d" * 40,
        files={"containers/dev/compose.yml": subdir_compose, ".gitignore": ".env\n"},
        gitignore_text=".env\n",
        dotenv_example_text=dotenv_example,
        compose_path="containers/dev/compose.yml",
        compose_text=subdir_compose,
    )
    cd_checks = []
    _check_cd_packaging(
        project=proj,
        target="cd_remote_ssh",
        repo=snap,
        effective_stack={"container_manifests": ["Docker Compose"], "entry_service": "agent"},
        selected_env=None,
        redactor=Redactor(()),
        checks=cd_checks,
        sensitive=[],
    )
    by_id = {c.id: c for c in cd_checks}
    assert by_id["dockerfile"].status == "PASS"
    assert by_id["compose_guard"].status == "PASS"

    # 3. _extract_required_env_keys flags ONLY OPENAI_API_KEY — zero false blocks on MAX_TOKENS, ${REDIS_PASSWORD:-}, or blank optional keys
    req_keys, opt_keys = _extract_required_env_keys(subdir_compose, dotenv_example)
    assert req_keys == ["OPENAI_API_KEY"]
    assert {
        "MAX_TOKENS",
        "TOKENIZER_PARALLELISM",
        "BYPASS_CACHE",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "OPTIONAL_SENTRY_DSN",
        "REDIS_PASSWORD",
    }.issubset(set(opt_keys))
