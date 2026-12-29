"""Tests for v1.9.4 infrastructure dependency catalog, manifest service inspector, and starter Compose customizer."""

from __future__ import annotations

import io
from pathlib import Path
import subprocess
import tarfile

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session
import yaml  # type: ignore[import-untyped]

from app.adapters.deploy.compose_guard import validate_repo_compose
from app.adapters.identity import password_hash
from app.compose_dependencies import (
    DEPENDENCY_CATALOG,
    StarterDependencySelection,
    detect_project_dependencies,
    parse_compose_manifest_services,
    render_starter_compose_bundle,
)
from app.core.config import Settings
from app.core.errors import ServiceError
from app.domains.deployments.state_profile import analyze_state_profile
from app.main import create_app
from app.models import (
    AuthorizedRoot,
    DevelopmentHost,
    DevelopmentService,
    LocalProjectBinding,
    User,
    WorkspaceMembership,
)
from app.project_readiness import _extract_required_env_keys

VALID_SHA256 = "a" * 64


def _git(repo_dir: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo_dir, check=True, capture_output=True)


def _init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "ci@example.com")
    _git(repo_dir, "config", "user.name", "CI")


def _commit_all(repo_dir: Path, msg: str) -> None:
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", msg)


def _make_app(tmp_path: Path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/starter_compose.db",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        local_git_roots=(tmp_path / "repos",),
        bootstrap_admin_password=None,
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=False,
    )
    app = create_app(settings)
    return app, settings


def _login(client: TestClient, app, settings: Settings) -> tuple[str, dict[str, str]]:
    ws_id = app.state.bootstrap_workspace_id
    password = (
        settings.secret_key_file.parent / "bootstrap_admin_secret.txt"
    ).read_text(encoding="utf-8")
    headers = {"X-Workspace-Id": ws_id}
    res = client.post(
        "/api/v1/auth/login",
        headers=headers,
        json={"subject": settings.bootstrap_admin_subject, "password": password},
    )
    assert res.status_code == 200
    headers["Authorization"] = "Bearer " + res.json()["access_token"]
    return ws_id, headers


def _build_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, data in files.items():
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_catalog_completeness_and_all_eight_dependencies_compose_and_external():
    expected_kinds = [
        "postgres",
        "mysql",
        "mariadb",
        "redis",
        "mongodb",
        "minio",
        "qdrant",
        "rabbitmq",
    ]
    assert [spec.kind for spec in DEPENDENCY_CATALOG] == expected_kinds
    for spec in DEPENDENCY_CATALOG:
        assert 3 <= len(spec.recommended_images) <= 4
        assert spec.default_image in spec.recommended_images
        assert spec.env_keys

        # 1. Each catalog entry in COMPOSE mode passes compose_guard, state_profile, and env key parity.
        compose_bundle = render_starter_compose_bundle(
            entry_service="backend",
            port=8000,
            protection_level="STANDARD",
            dependencies=[
                StarterDependencySelection(kind=spec.kind, mode="COMPOSE")
            ],
        )
        doc = validate_repo_compose(
            compose_bundle.compose_yaml,
            "backend",
            require_digest_locked=False,
        )
        svc_cfg = doc["services"][spec.default_service_name]
        assert svc_cfg["image"] == spec.default_image
        assert svc_cfg["healthcheck"]["test"]
        assert svc_cfg["volumes"]
        # Ensure zero hardcoded plaintext secrets in infra env values
        for env_val in (svc_cfg.get("environment") or {}).values():
            assert "${" in str(env_val)
        entry_cfg = doc["services"]["backend"]
        assert entry_cfg["depends_on"][spec.default_service_name] == {
            "condition": "service_healthy"
        }
        state_rep = analyze_state_profile({}, compose_bundle.compose_yaml)
        assert state_rep.volumes.stateful_services_without_volumes == []

        req_keys, _ = _extract_required_env_keys(
            compose_bundle.compose_yaml, compose_bundle.dotenv_example
        )
        assert req_keys == compose_bundle.env_bundle_required_keys

        # 2. Each catalog entry in EXTERNAL mode omits infra container and wires required env_bundle URL keys.
        ext_bundle = render_starter_compose_bundle(
            entry_service="backend",
            port=8000,
            protection_level="STANDARD",
            dependencies=[
                StarterDependencySelection(kind=spec.kind, mode="EXTERNAL")
            ],
        )
        ext_doc = validate_repo_compose(
            ext_bundle.compose_yaml,
            "backend",
            require_digest_locked=False,
        )
        assert list(ext_doc["services"].keys()) == ["backend"]
        assert "depends_on" not in ext_doc["services"]["backend"]
        assert ext_bundle.env_bundle_required_keys
        ext_req_keys, _ = _extract_required_env_keys(
            ext_bundle.compose_yaml, ext_bundle.dotenv_example
        )
        assert ext_req_keys == ext_bundle.env_bundle_required_keys


def test_auto_detection_across_manifests_code_state_profile_and_local_evidence():
    # 1. Python requirements + pyproject + package.json + code signals
    files = {
        "requirements-prod.txt": "psycopg[binary]>=3.2\ncelery[redis]>=5.4\n",
        "pyproject.toml": (
            '[project]\nname = "demo"\ndependencies = ["qdrant-client>=1.11"]\n'
            '[tool.poetry.dependencies]\npython = "^3.12"\naio-pika = "^9.4"\n'
        ),
        "web/package.json": '{"dependencies": {"mongoose": "^8.0.0", "minio": "^8.0.0"}}',
        "app/storage.py": 'DSN = "mariadb+pymysql://u:p@db:3306/app"\n',
    }
    state_rep = analyze_state_profile(
        {"db.py": "import pymysql\n"},
        None,
    )
    detected = detect_project_dependencies(
        files=files,
        state_profile=state_rep,
    )
    assert len(detected) == 8
    by_kind = {item.kind: item for item in detected}
    assert by_kind["postgres"].detected is True
    assert by_kind["postgres"].detected_from == "requirements-prod.txt"
    assert by_kind["redis"].detected is True
    assert by_kind["redis"].detected_from == "requirements-prod.txt"
    assert by_kind["qdrant"].detected is True
    assert by_kind["qdrant"].detected_from == "pyproject.toml"
    assert by_kind["rabbitmq"].detected is True
    assert by_kind["rabbitmq"].detected_from == "pyproject.toml"
    assert by_kind["mongodb"].detected is True
    assert by_kind["mongodb"].detected_from == "web/package.json"
    assert by_kind["minio"].detected is True
    assert by_kind["minio"].detected_from == "web/package.json"
    assert by_kind["mariadb"].detected is True
    assert by_kind["mariadb"].detected_from == "app/storage.py"
    assert by_kind["mysql"].detected is True
    assert by_kind["mysql"].detected_from == "state_profile"

    # 2. Pure local_stack_evidence_json fallback (when no git commit or snapshot exists yet)
    local_only_detected = detect_project_dependencies(
        local_stack_evidence=[
            {
                "external_dependencies": [
                    {
                        "name": "postgresql",
                        "kind": "PYTHON_DEPENDENCY",
                        "source": "backend/requirements.txt",
                    },
                    {
                        "name": "redis-cache",
                        "kind": "COMPOSE_SERVICE",
                        "source": "docker-compose.yml",
                    },
                ]
            }
        ]
    )
    loc_by_kind = {item.kind: item for item in local_only_detected}
    assert loc_by_kind["postgres"].detected is True
    assert loc_by_kind["postgres"].detected_from == "backend/requirements.txt"
    assert loc_by_kind["redis"].detected is True
    assert loc_by_kind["redis"].detected_from == "docker-compose.yml"
    for k in ("mysql", "mariadb", "mongodb", "minio", "qdrant", "rabbitmq"):
        assert loc_by_kind[k].detected is False
        assert loc_by_kind[k].detected_from is None


def test_parse_compose_manifest_services_and_profiles():
    sample_yaml = """
services:
  postgres:
    image: postgres:16-alpine
    ports:
      - "5432:5432"
  qdrant:
    image: qdrant/qdrant:v1.12.4
    profiles: ["full", "rag"]
    ports:
      - target: 6333
        published: "6333"
        host_ip: 127.0.0.1
  backend:
    build: .
    ports:
      - "127.0.0.1:8000:8000"
  worker:
    build:
      context: .
    profiles: full
"""
    services, profiles = parse_compose_manifest_services(sample_yaml)
    assert profiles == ["full", "rag"]
    by_name = {s.name: s for s in services}
    assert by_name["postgres"].image == "postgres:16-alpine"
    assert by_name["postgres"].has_build is False
    assert by_name["postgres"].is_infra is True
    assert by_name["postgres"].ports == ["5432:5432"]
    assert by_name["qdrant"].is_infra is True
    assert by_name["qdrant"].profiles == ["full", "rag"]
    assert by_name["qdrant"].ports == ["127.0.0.1:6333:6333"]
    assert by_name["backend"].has_build is True
    assert by_name["backend"].is_infra is False
    assert by_name["worker"].has_build is True
    assert by_name["worker"].is_infra is False
    assert by_name["worker"].profiles == ["full"]

    # Malformed YAML returns empty gracefully rather than raising 500
    bad_services, bad_profiles = parse_compose_manifest_services("services: [broken: yaml")
    assert bad_services == []
    assert bad_profiles == []


def test_protected_digest_enforcement_and_adversarial_validation():
    # 1. PROTECTED mode rejects non-digest image tag with 422 ServiceError
    with pytest.raises(ServiceError) as exc_tag:
        render_starter_compose_bundle(
            entry_service="backend",
            port=8000,
            protection_level="PROTECTED",
            dependencies=[
                StarterDependencySelection(
                    kind="postgres",
                    mode="COMPOSE",
                    service_name="postgres",
                    image="postgres:16-alpine",
                )
            ],
        )
    assert exc_tag.value.status == 422

    # 2. PROTECTED mode rejects omitted image with 422 ServiceError
    with pytest.raises(ServiceError) as exc_missing:
        render_starter_compose_bundle(
            entry_service="backend",
            port=8000,
            protection_level="PROTECTED",
            dependencies=[
                StarterDependencySelection(kind="postgres", mode="COMPOSE")
            ],
        )
    assert exc_missing.value.status == 422

    # 3. PROTECTED mode succeeds with @sha256 digest and ignores lingering UI image field on EXTERNAL rows
    digest_img = f"postgres:16-alpine@sha256:{VALID_SHA256}"
    protected_bundle = render_starter_compose_bundle(
        entry_service="backend",
        port=8000,
        protection_level="PROTECTED",
        dependencies=[
            StarterDependencySelection(
                kind="postgres",
                mode="COMPOSE",
                service_name="postgres",
                image=digest_img,
            ),
            StarterDependencySelection(
                kind="redis",
                mode="EXTERNAL",
                image="redis:7-alpine",
            ),
        ],
    )
    doc = validate_repo_compose(
        protected_bundle.compose_yaml,
        "backend",
        require_digest_locked=True,
    )
    assert doc["services"]["postgres"]["image"] == digest_img
    assert "build" not in doc["services"]["backend"]
    assert protected_bundle.env_bundle_required_keys == ["POSTGRES_PASSWORD", "REDIS_URL"]

    # 4. Reject shell metacharacters, invalid service names, collisions, and duplicate kinds
    for bad_image in (
        "postgres:16; rm -rf /",
        "postgres:16$(whoami)",
        "postgres:16`id`",
        "-invalid:tag",
        "postgres:16/../alpine",
    ):
        with pytest.raises(ServiceError) as bad_img_exc:
            render_starter_compose_bundle(
                entry_service="backend",
                port=8000,
                dependencies=[
                    StarterDependencySelection(
                        kind="postgres", mode="COMPOSE", image=bad_image
                    )
                ],
            )
        assert bad_img_exc.value.status == 422

    with pytest.raises(ServiceError) as collide_exc:
        render_starter_compose_bundle(
            entry_service="postgres",
            port=8000,
            dependencies=[
                StarterDependencySelection(
                    kind="postgres", mode="COMPOSE", service_name="postgres"
                )
            ],
        )
    assert collide_exc.value.status == 422


def test_api_endpoints_git_snapshot_local_fallback_and_readiness_templates(tmp_path):
    repo_dir = tmp_path / "repos" / "api-svc"
    _init_repo(repo_dir)
    (repo_dir / "requirements.txt").write_text(
        "fastapi>=0.115\nuvicorn>=0.30\npsycopg[binary]>=3.2\nredis>=5.0\n",
        encoding="utf-8",
    )
    (repo_dir / "main.py").write_text(
        'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/health")\ndef h(): return {"ok": True}\n',
        encoding="utf-8",
    )
    _commit_all(repo_dir, "initial app without compose")

    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        ws_id, headers = _login(client, app, settings)

        # Create viewer JWT user to verify read-only endpoints permit authenticated project readers
        with Session(app.state.engine) as db:
            viewer_user = User(
                workspace_id=ws_id,
                subject="catalog-viewer",
                display_name="Catalog Viewer",
                identity_provider="local",
                password_hash=password_hash(b"ViewerPassword-123456!"),
                enabled=True,
            )
            db.add(viewer_user)
            db.flush()
            db.add(
                WorkspaceMembership(
                    workspace_id=ws_id,
                    user_id=viewer_user.id,
                    role="viewer",
                )
            )
            db.commit()

        vw_login = client.post(
            "/api/v1/auth/login",
            headers={"X-Workspace-Id": ws_id},
            json={"subject": "catalog-viewer", "password": "ViewerPassword-123456!"},
        )
        assert vw_login.status_code == 200, vw_login.text
        viewer_headers = {
            "X-Workspace-Id": ws_id,
            "Authorization": f"Bearer {vw_login.json()['access_token']}",
        }

        proj = client.post(
            "/api/v1/projects",
            headers=headers,
            json={
                "slug": "api-svc",
                "name": "API Service",
                "provider": "local",
                "repository_url": str(repo_dir),
                "default_branch": "main",
            },
        )
        assert proj.status_code == 201, proj.text
        pid = proj.json()["id"]

        # 1. GET /compose-manifest-services when compose does not exist yet -> exists=False + detected postgres & redis
        m1 = client.get(
            f"/api/v1/projects/{pid}/compose-manifest-services",
            headers=viewer_headers,
        )
        assert m1.status_code == 200, m1.text
        body1 = m1.json()
        assert body1["compose_file"] == "docker-compose.yml"
        assert body1["exists"] is False
        assert body1["services"] == []
        assert body1["available_profiles"] == []
        assert len(body1["detected_dependencies"]) == 8
        deps1 = {d["kind"]: d for d in body1["detected_dependencies"]}
        assert deps1["postgres"]["detected"] is True
        assert deps1["postgres"]["detected_from"] == "requirements.txt"
        assert deps1["postgres"]["env_keys"] == ["DATABASE_URL", "POSTGRES_PASSWORD"]
        assert deps1["redis"]["detected"] is True
        assert deps1["redis"]["detected_from"] == "requirements.txt"
        assert deps1["mysql"]["detected"] is False

        # Path traversal in compose_file query param -> 422
        bad_path = client.get(
            f"/api/v1/projects/{pid}/compose-manifest-services?compose_file=../etc/passwd",
            headers=viewer_headers,
        )
        assert bad_path.status_code == 422

        # 2. Upgraded default starter docker-compose.yml in readiness pre-includes detected postgres + redis!
        r_starter = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose",
            headers=viewer_headers,
        )
        assert r_starter.status_code == 200, r_starter.text
        tpls = {
            t["path"]: t["content"]
            for t in r_starter.json()["recommended_templates"]
        }
        starter_compose = tpls["docker-compose.yml"]
        starter_dotenv = tpls[".env.example"]
        parsed_starter = validate_repo_compose(starter_compose, "app")
        assert "postgres" in parsed_starter["services"]
        assert "redis" in parsed_starter["services"]
        assert parsed_starter["services"]["postgres"]["healthcheck"]["test"]
        assert parsed_starter["services"]["redis"]["healthcheck"]["test"]
        assert "postgres_data" in parsed_starter["volumes"]
        assert "redis_data" in parsed_starter["volumes"]
        assert parsed_starter["services"]["app"]["depends_on"] == {
            "postgres": {"condition": "service_healthy"},
            "redis": {"condition": "service_healthy"},
        }
        assert "POSTGRES_PASSWORD=changeme" in starter_dotenv
        assert "REDIS_PASSWORD=changeme" in starter_dotenv

        # 3. POST /starter-compose-preview with custom version tags and mixed COMPOSE + EXTERNAL modes
        prev_res = client.post(
            f"/api/v1/projects/{pid}/starter-compose-preview",
            headers=viewer_headers,
            json={
                "entry_service": "backend",
                "port": 8000,
                "protection_level": "STANDARD",
                "dependencies": [
                    {
                        "kind": "postgres",
                        "mode": "COMPOSE",
                        "service_name": "postgres",
                        "image": "registry.internal:5000/db/postgres:15-alpine",
                    },
                    {
                        "kind": "redis",
                        "mode": "EXTERNAL",
                    },
                ],
            },
        )
        assert prev_res.status_code == 200, prev_res.text
        prev_body = prev_res.json()
        assert prev_body["env_bundle_required_keys"] == [
            "POSTGRES_PASSWORD",
            "REDIS_URL",
        ]
        prev_doc = yaml.safe_load(prev_body["compose_yaml"])
        assert (
            prev_doc["services"]["postgres"]["image"]
            == "registry.internal:5000/db/postgres:15-alpine"
        )
        assert "redis" not in prev_doc["services"]
        assert prev_doc["services"]["backend"]["environment"]["REDIS_URL"] == "${REDIS_URL}"
        assert "REDIS_URL=<required>" in prev_body["dotenv_example"]

        # PROTECTED preview without @sha256 -> 422 via HTTP endpoint
        prot_fail = client.post(
            f"/api/v1/projects/{pid}/starter-compose-preview",
            headers=viewer_headers,
            json={
                "entry_service": "backend",
                "port": 8000,
                "protection_level": "PROTECTED",
                "dependencies": [
                    {
                        "kind": "postgres",
                        "mode": "COMPOSE",
                        "image": "postgres:16-alpine",
                    }
                ],
            },
        )
        assert prot_fail.status_code == 422

        # 4. Commit a multi-profile Compose file to Git and inspect via GET /compose-manifest-services
        (repo_dir / "docker-compose.yml").write_text(
            "services:\n"
            "  postgres:\n"
            "    image: postgres:16-alpine\n"
            "    ports:\n"
            '      - "5432:5432"\n'
            "  qdrant:\n"
            "    image: qdrant/qdrant:v1.12.4\n"
            "    profiles: [full]\n"
            "  backend:\n"
            "    build: .\n"
            "    ports:\n"
            '      - "127.0.0.1:8000:8000"\n',
            encoding="utf-8",
        )
        _commit_all(repo_dir, "add compose with profile")

        m2 = client.get(
            f"/api/v1/projects/{pid}/compose-manifest-services",
            headers=viewer_headers,
        )
        assert m2.status_code == 200, m2.text
        body2 = m2.json()
        assert body2["exists"] is True
        assert body2["available_profiles"] == ["full"]
        svcs2 = {s["name"]: s for s in body2["services"]}
        assert svcs2["postgres"]["is_infra"] is True
        assert svcs2["qdrant"]["profiles"] == ["full"]
        assert svcs2["backend"]["has_build"] is True
        assert svcs2["backend"]["is_infra"] is False

        # Non-existent custom compose_file does NOT falsely match root docker-compose.yml
        m_other = client.get(
            f"/api/v1/projects/{pid}/compose-manifest-services?compose_file=deploy/other-compose.yml",
            headers=viewer_headers,
        )
        assert m_other.status_code == 200
        assert m_other.json()["exists"] is False
        assert m_other.json()["compose_file"] == "deploy/other-compose.yml"

        # 5. LOCAL_ONLY project with LocalProjectBinding.local_stack_evidence_json fallback BEFORE any snapshot,
        #    then with an uploaded Source Snapshot!
        loc_proj = client.post(
            "/api/v1/projects",
            headers=headers,
            json={"slug": "local-compose-app", "name": "Local Compose App"},
        )
        assert loc_proj.status_code == 201
        loc_pid = loc_proj.json()["id"]

        with Session(app.state.engine) as db:
            host = DevelopmentHost(
                workspace_id=ws_id,
                name="local-box",
                os_family="WINDOWS",
                status="ONLINE",
            )
            db.add(host)
            db.flush()
            root = AuthorizedRoot(
                workspace_id=ws_id,
                host_id=host.id,
                opaque_root_key="root-key-1",
                display_label="Work",
            )
            db.add(root)
            db.flush()
            binding = LocalProjectBinding(
                workspace_id=ws_id,
                project_id=loc_pid,
                host_id=host.id,
                authorized_root_id=root.id,
                relative_path="local-compose-app",
                local_stack_evidence_json={
                    "external_dependencies": [
                        {
                            "name": "qdrant",
                            "kind": "PYTHON_DEPENDENCY",
                            "source": "pyproject.toml",
                        },
                        {
                            "name": "postgresql",
                            "kind": "PYTHON_DEPENDENCY",
                            "source": "pyproject.toml",
                        },
                    ]
                },
            )
            db.add(binding)
            db.flush()
            db.add(
                DevelopmentService(
                    workspace_id=ws_id,
                    binding_id=binding.id,
                    name="agent-api",
                    service_kind="BACKEND",
                    relative_root=".",
                    launch_profile_json={
                        "executable": "python",
                        "args": ["-m", "uvicorn", "app:app"],
                        "port": 9001,
                    },
                )
            )
            db.commit()

        loc_pre = client.get(
            f"/api/v1/projects/{loc_pid}/compose-manifest-services",
            headers=viewer_headers,
        )
        assert loc_pre.status_code == 200, loc_pre.text
        loc_pre_body = loc_pre.json()
        assert loc_pre_body["exists"] is False
        loc_deps = {d["kind"]: d for d in loc_pre_body["detected_dependencies"]}
        assert loc_deps["qdrant"]["detected"] is True
        assert loc_deps["qdrant"]["detected_from"] == "pyproject.toml"
        assert loc_deps["postgres"]["detected"] is True

        # Omit entry_service & port on POST /starter-compose-preview -> resolves 'agent-api' and 9001 from binding!
        loc_preview = client.post(
            f"/api/v1/projects/{loc_pid}/starter-compose-preview",
            headers=viewer_headers,
            json={
                "dependencies": [
                    {"kind": "qdrant", "mode": "COMPOSE"},
                ]
            },
        )
        assert loc_preview.status_code == 200, loc_preview.text
        loc_prev_doc = yaml.safe_load(loc_preview.json()["compose_yaml"])
        assert "agent-api" in loc_prev_doc["services"]
        assert loc_prev_doc["services"]["agent-api"]["ports"] == ["127.0.0.1:9001:9001"]

        # Upload a snapshot containing compose.yaml and inspect it via source_snapshot_id
        snap_bytes = _build_tar_gz(
            {
                "compose.yaml": (
                    b"services:\n"
                    b"  minio:\n"
                    b"    image: minio/minio:RELEASE.2024-11-07T00-52-20Z\n"
                    b"  agent-api:\n"
                    b"    build: .\n"
                ),
            }
        )
        snap_res = client.post(
            f"/api/v1/projects/{loc_pid}/snapshots/upload",
            headers=headers,
            files={"file": ("snap.tar.gz", snap_bytes, "application/gzip")},
            data={"label": "v1"},
        )
        assert snap_res.status_code == 201, snap_res.text
        snap_id = snap_res.json()["id"]

        loc_post = client.get(
            f"/api/v1/projects/{loc_pid}/compose-manifest-services?source_snapshot_id={snap_id}",
            headers=viewer_headers,
        )
        assert loc_post.status_code == 200, loc_post.text
        loc_post_body = loc_post.json()
        assert loc_post_body["exists"] is True
        assert loc_post_body["compose_file"] == "compose.yaml"
        assert [s["name"] for s in loc_post_body["services"]] == ["minio", "agent-api"]
        post_deps = {d["kind"]: d for d in loc_post_body["detected_dependencies"]}
        assert post_deps["minio"]["detected"] is True
        assert post_deps["minio"]["detected_from"] == "compose.yaml"
