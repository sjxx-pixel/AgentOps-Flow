"""Tests for 3-Layer Generalized CD Data Persistence, Pre-Deploy Migration, and Data Bootstrap (ADR-0018)."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
import sqlite3
import tarfile

import pytest

from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.domains.deployments import bootstrap, environments, releases
from app.domains.deployments.persistence_policy import (
    PersistencePolicy,
    extract_migration_digest,
    normalize_persistence_policy,
)
from app.domains.deployments.state_profile import analyze_state_profile
from app.models import PipelineBlueprint, PipelineRun, Project, QualityGatePolicy, Release
from app.models.base import new_id, utcnow
from app.schemas.deployments import (
    DataBootstrapCreate,
    EnvironmentCreate,
    EnvironmentPatch,
    RollbackRequest,
)


def _sqlite_bytes(rows: list[tuple[str, str]]) -> bytes:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "seed.sqlite3"
        conn = sqlite3.connect(str(p))
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.executemany("INSERT INTO kv VALUES (?, ?)", rows)
        conn.commit()
        conn.close()
        return p.read_bytes()


def test_layer1_state_profile_generalized_detection():
    # 1. Stateless app
    stateless = analyze_state_profile(
        {"pyproject.toml": 'dependencies = ["fastapi", "uvicorn"]'},
        "services:\n  api:\n    image: app:latest\n",
    )
    assert stateless.topology == "STATELESS"
    assert not stateless.embedded_state_unmounted
    assert not stateless.cross_engine_upgrade_detected

    # 2. Embedded SQLite + Chroma without Compose persistent volumes
    embedded = analyze_state_profile(
        {
            "pyproject.toml": 'dependencies = ["fastapi", "aiosqlite", "chromadb", "alembic"]',
            "alembic.ini": "[alembic]\nscript_location = alembic\n",
            ".gitignore": "models/\n*.safetensors\n",
        },
        "services:\n  api:\n    build: .\n    ports: ['8000:8000']\n",
        gitignore_text="models/\n*.safetensors\n",
    )
    assert embedded.topology == "EMBEDDED_STATE"
    assert "sqlite" in embedded.embedded_engines
    assert "chromadb" in embedded.embedded_engines
    assert "alembic" in embedded.migration_tools
    assert embedded.embedded_state_unmounted is True
    assert embedded.heavy_asset_signals
    assert ["alembic", "upgrade", "head"] in embedded.recommended_migration_commands

    # 3. Cross-engine upgrade (local SQLite + Compose MySQL with named volume)
    cross = analyze_state_profile(
        {
            "requirements.txt": "fastapi\nsqlite3\npymysql\nalembic\n",
            "app/db.py": 'DEFAULT_DB = "sqlite:///./dev.db"\n',
        },
        (
            "services:\n"
            "  mysql:\n"
            "    image: mysql:8.0\n"
            "    volumes:\n"
            "      - mysql_data:/var/lib/mysql\n"
            "  backend:\n"
            "    build: .\n"
            "volumes:\n"
            "  mysql_data:\n"
        ),
    )
    assert cross.topology == "HYBRID_STATE"
    assert cross.cross_engine_upgrade_detected is True
    assert cross.cross_engine_pair == "sqlite -> mysql"
    assert cross.embedded_state_unmounted is False
    assert cross.volumes.stateful_services_without_volumes == []


def test_layer2_persistence_policy_blocks_shell_injection_and_allows_argv():
    # Reject shell launcher
    with pytest.raises(ValueError, match="scripts/migrate.py"):
        PersistencePolicy.model_validate(
            {
                "declared_mounts": [],
                "pre_deploy_migration": {
                    "enabled": True,
                    "service": "backend",
                    "command": ["sh", "-c", "alembic upgrade head"],
                },
            }
        )
    # Reject chained shell metacharacters
    with pytest.raises(ValueError, match="scripts/migrate.py"):
        PersistencePolicy.model_validate(
            {
                "declared_mounts": [],
                "pre_deploy_migration": {
                    "enabled": True,
                    "service": "backend",
                    "command": ["alembic", "upgrade", "head", "&&", "echo", "done"],
                },
            }
        )
    # Accept direct repository script argv + valid HOST_BIND under allowed prefix
    normalized = normalize_persistence_policy(
        {
            "declared_mounts": [
                {
                    "name": "app-data",
                    "service": "backend",
                    "container_path": "/var/lib/aof-data",
                    "kind": "HOST_BIND",
                    "source": "/opt/aof/data",
                    "backup_before_migrate": True,
                }
            ],
            "pre_deploy_migration": {
                "enabled": True,
                "service": "backend",
                "command": ["python", "scripts/migrate.py"],
                "timeout_seconds": 180,
                "backup_before_run": True,
                "backup_target_type": "SQLITE_PATH",
                "backup_target_path": "/var/lib/aof-data/app.sqlite3",
            },
        },
        allowed_bind_prefixes=["/opt/aof"],
    )
    assert normalized is not None
    assert extract_migration_digest(normalized) is not None

    # Reject HOST_BIND outside allowed_bind_prefixes
    with pytest.raises(ValueError, match="allowed_bind_prefixes"):
        normalize_persistence_policy(normalized, allowed_bind_prefixes=["/srv/other"])


def test_layer2_environment_digest_and_rollback_schema_compatibility(platform):
    app = platform[0]
    with app.state.sessions() as db:
        ws = db.execute(__import__("sqlalchemy").text("SELECT id FROM workspaces LIMIT 1")).scalar_one()
        user_id = db.execute(__import__("sqlalchemy").text("SELECT id FROM users LIMIT 1")).scalar_one()
        admin_ctx = AccessContext(Principal(user_id, ws, "admin", machine=False), ws, "admin", "corr-1")
        machine_ctx = AccessContext(Principal(user_id, ws, "bot", machine=True), ws, "admin", "corr-2")

        proj = Project(
            id=new_id(),
            workspace_id=ws,
            name="PersistProj",
            slug="persist-proj",
            provider=None,
            status="ACTIVE",
            default_branch=None,
        )
        db.add(proj)
        db.commit()

        env_view = environments.create_environment(
            db,
            admin_ctx,
            proj.id,
            EnvironmentCreate(
                name="staging",
                require_manual_approval=False,
                deploy_mode="REPO_COMPOSE",
                entry_service="backend",
                persistence_policy=PersistencePolicy.model_validate(
                    {
                        "declared_mounts": [],
                        "pre_deploy_migration": {
                            "enabled": True,
                            "service": "backend",
                            "command": ["alembic", "upgrade", "head"],
                            "backup_before_run": False,
                            "backup_target_type": "NONE",
                        },
                    }
                ),
            ),
            app.state.secrets,
            app.state.artifacts.root,
        )
        env = environments.environment(db, admin_ctx, env_view.id)
        digest_before = releases.environment_config_digest(env, db=db, ctx=admin_ctx)

        # Machine token cannot modify pre_deploy_migration
        with pytest.raises(ServiceError) as exc_info:
            environments.patch_environment(
                db,
                machine_ctx,
                env.id,
                EnvironmentPatch(
                    version_no=env.version_no,
                    persistence_policy=PersistencePolicy.model_validate(
                        {
                            "declared_mounts": [],
                            "pre_deploy_migration": {
                                "enabled": True,
                                "service": "backend",
                                "command": ["python", "scripts/migrate.py"],
                                "backup_before_run": False,
                                "backup_target_type": "NONE",
                            },
                        }
                    ),
                ),
                app.state.secrets,
                app.state.artifacts.root,
            )
        assert exc_info.value.status == 403

        # Human admin update changes environment_config_digest (so stale approvals drift)
        updated_view = environments.patch_environment(
            db,
            admin_ctx,
            env.id,
            EnvironmentPatch(
                version_no=env.version_no,
                persistence_policy=PersistencePolicy.model_validate(
                    {
                        "declared_mounts": [],
                        "pre_deploy_migration": {
                            "enabled": True,
                            "service": "backend",
                            "command": ["python", "scripts/migrate.py"],
                            "backup_before_run": False,
                            "backup_target_type": "NONE",
                        },
                    }
                ),
            ),
            app.state.secrets,
            app.state.artifacts.root,
        )
        env = environments.environment(db, admin_ctx, env.id)
        digest_after = releases.environment_config_digest(env, db=db, ctx=admin_ctx)
        assert digest_after != digest_before
        assert updated_view.persistence_policy_json is not None

        # Create two healthy releases with different migration_command_sha256 -> rollback requires confirmation
        pol = QualityGatePolicy(
            id=new_id(),
            workspace_id=ws,
            project_id=proj.id,
            revision=1,
            enabled=False,
            block_warning=False,
            rules_json=[],
        )
        bp = PipelineBlueprint(
            id=new_id(),
            workspace_id=ws,
            project_id=proj.id,
            revision=1,
            existing_jenkinsfile_mode="GENERATED",
            stage_config_json={},
            template_version="v1",
            rendered_jenkinsfile="pipeline {}",
        )
        db.add_all([pol, bp])
        db.flush()
        run1 = PipelineRun(
            id=new_id(),
            workspace_id=ws,
            project_id=proj.id,
            blueprint_id=bp.id,
            policy_id=pol.id,
            client_run_token=new_id(),
            trigger_type="MANUAL",
            branch="main",
            commit_sha="1" * 40,
            status="SUCCEEDED",
            parameters_json={},
        )
        run2 = PipelineRun(
            id=new_id(),
            workspace_id=ws,
            project_id=proj.id,
            blueprint_id=bp.id,
            policy_id=pol.id,
            client_run_token=new_id(),
            trigger_type="MANUAL",
            branch="main",
            commit_sha="2" * 40,
            status="SUCCEEDED",
            parameters_json={},
        )
        db.add_all([run1, run2])
        db.flush()
        rel1 = Release(
            id=new_id(),
            workspace_id=ws,
            project_id=proj.id,
            environment_id=env.id,
            pipeline_run_id=run1.id,
            commit_sha="1" * 40,
            image_tag="compose-1",
            image_digest="a" * 64,
            client_run_token=new_id(),
            is_rollback=False,
            status="HEALTHY",
            deploy_mode="REPO_COMPOSE",
            migration_command_sha256="1" * 64,
            created_at=utcnow(),
            finished_at=utcnow(),
        )
        rel2 = Release(
            id=new_id(),
            workspace_id=ws,
            project_id=proj.id,
            environment_id=env.id,
            pipeline_run_id=run2.id,
            commit_sha="2" * 40,
            image_tag="compose-2",
            image_digest="b" * 64,
            client_run_token=new_id(),
            is_rollback=False,
            status="HEALTHY",
            deploy_mode="REPO_COMPOSE",
            migration_command_sha256="2" * 64,
            created_at=utcnow(),
            finished_at=utcnow(),
        )
        db.add_all([rel1, rel2])
        db.flush()
        env.current_healthy_release_id = rel2.id
        db.commit()

        with pytest.raises(ServiceError) as rb_err:
            releases.rollback(db, admin_ctx, rel2.id, RollbackRequest(confirm_schema_compatibility=False), "rb-1")
        assert rb_err.value.status == 409
        assert rb_err.value.code == "SCHEMA_MIGRATION_COMPATIBILITY_CONFIRM_REQUIRED"


def test_layer3_data_bootstrap_mutex_if_empty_and_backup_replace(platform, tmp_path: Path):
    app = platform[0]
    with app.state.sessions() as db:
        ws = db.execute(__import__("sqlalchemy").text("SELECT id FROM workspaces LIMIT 1")).scalar_one()
        user_id = db.execute(__import__("sqlalchemy").text("SELECT id FROM users LIMIT 1")).scalar_one()
        admin_ctx = AccessContext(Principal(user_id, ws, "admin", machine=False), ws, "admin", "corr-b1")
        operator_ctx = AccessContext(Principal(user_id, ws, "op", machine=False), ws, "operator", "corr-b2")
        machine_admin_ctx = AccessContext(Principal(user_id, ws, "bot", machine=True), ws, "admin", "corr-b3")

        proj = Project(
            id=new_id(),
            workspace_id=ws,
            name="BootstrapProj",
            slug="bootstrap-proj",
            provider=None,
            status="ACTIVE",
            default_branch=None,
        )
        db.add(proj)
        db.commit()
        env_view = environments.create_environment(
            db,
            admin_ctx,
            proj.id,
            EnvironmentCreate(
                name="staging",
                require_manual_approval=False,
                deploy_mode="REPO_COMPOSE",
                entry_service="backend",
            ),
            app.state.secrets,
            app.state.artifacts.root,
        )

        # Non-admin & machine-admin cannot use BACKUP_AND_REPLACE
        for bad_ctx in (operator_ctx, machine_admin_ctx):
            with pytest.raises(ServiceError) as exc_info:
                bootstrap.create_bootstrap_job(
                    db,
                    bad_ctx,
                    env_view.id,
                    DataBootstrapCreate(
                        source_kind="DIRECT_UPLOAD",
                        payload_kind="SQLITE_DB",
                        mode="BACKUP_AND_REPLACE",
                        target_service="backend",
                        target_path="/var/lib/aof-data/app.sqlite3",
                        confirm_environment_name="staging",
                        reason="replace test",
                    ),
                    f"k-{bad_ctx.correlation_id}",
                )
            assert exc_info.value.status == 403

        # Prepare local target root with existing SQLite DB
        target_root = tmp_path / "target"
        backup_root = tmp_path / "backups"
        staging_root = tmp_path / "staging"
        existing_db = target_root / "var" / "lib" / "aof-data" / "app.sqlite3"
        existing_db.parent.mkdir(parents=True, exist_ok=True)
        existing_db.write_bytes(_sqlite_bytes([("old_key", "old_val")]))

        adapter = bootstrap.LocalFilesystemBootstrapAdapter(target_root, backup_root)
        new_seed = _sqlite_bytes([("new_key", "new_val")])

        # 1. IF_EMPTY acquires lock, blocks concurrent env edit, then aborts cleanly with 409 TARGET_NOT_EMPTY
        job1 = bootstrap.create_bootstrap_job(
            db,
            operator_ctx,
            env_view.id,
            DataBootstrapCreate(
                source_kind="DIRECT_UPLOAD",
                payload_kind="SQLITE_DB",
                mode="IF_EMPTY",
                target_service="backend",
                target_path="/var/lib/aof-data/app.sqlite3",
            ),
            "k-if-empty",
            payload_bytes_data=new_seed,
        )
        # Environment is mutex-locked while bootstrap is active
        env_row = environments.environment(db, admin_ctx, env_view.id)
        assert env_row.locked_by_bootstrap_job_id == job1.id
        with pytest.raises(ServiceError) as lock_err:
            environments.patch_environment(
                db,
                admin_ctx,
                env_view.id,
                EnvironmentPatch(version_no=env_row.version_no, container_port=9090),
                app.state.secrets,
                app.state.artifacts.root,
            )
        assert lock_err.value.code == "ENVIRONMENT_LOCKED"

        # Executing IF_EMPTY against non-empty DB refuses overwrite and releases lock
        with pytest.raises(ServiceError) as empty_err:
            bootstrap.execute_bootstrap_job(
                db,
                operator_ctx,
                job1.id,
                payload_bytes_data=new_seed,
                adapter=adapter,
                staging_root=staging_root,
            )
        assert empty_err.value.status == 409
        assert empty_err.value.code == "TARGET_NOT_EMPTY"
        assert environments.environment(db, admin_ctx, env_view.id).locked_by_bootstrap_job_id is None
        assert not any(staging_root.iterdir())  # ephemeral staged file deleted in finally

        # 2. BACKUP_AND_REPLACE with human admin + confirm_environment_name backs up old DB, replaces, cleans up
        job2 = bootstrap.create_bootstrap_job(
            db,
            admin_ctx,
            env_view.id,
            DataBootstrapCreate(
                source_kind="DIRECT_UPLOAD",
                payload_kind="SQLITE_DB",
                mode="BACKUP_AND_REPLACE",
                target_service="backend",
                target_path="/var/lib/aof-data/app.sqlite3",
                confirm_environment_name="staging",
                reason="Initial verified seed import",
            ),
            "k-replace",
            payload_bytes_data=new_seed,
        )
        done = bootstrap.execute_bootstrap_job(
            db,
            admin_ctx,
            job2.id,
            payload_bytes_data=new_seed,
            adapter=adapter,
            staging_root=staging_root,
        )
        assert done.status == "SUCCEEDED"
        assert done.backup_ref and done.backup_ref.startswith("sqlite-backup:")
        assert done.payload_sha256 == hashlib.sha256(new_seed).hexdigest()
        assert environments.environment(db, admin_ctx, env_view.id).locked_by_bootstrap_job_id is None
        assert not any(staging_root.iterdir())

        # Verify target DB now holds new_val and backup DB preserved old_val
        conn = sqlite3.connect(str(existing_db))
        assert conn.execute("SELECT k, v FROM kv").fetchall() == [("new_key", "new_val")]
        conn.close()
        bak_files = list(backup_root.rglob("*.sqlite3"))
        assert len(bak_files) == 1
        bak_conn = sqlite3.connect(str(bak_files[0]))
        assert bak_conn.execute("SELECT k, v FROM kv").fetchall() == [("old_key", "old_val")]
        bak_conn.close()

        # 3. Abort releases lock cleanly
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
            info = tarfile.TarInfo("index.json")
            raw = b'{"ok":true}'
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
        job3 = bootstrap.create_bootstrap_job(
            db,
            operator_ctx,
            env_view.id,
            DataBootstrapCreate(
                source_kind="DIRECT_UPLOAD",
                payload_kind="DIRECTORY_ARCHIVE",
                mode="IF_EMPTY",
                target_service="backend",
                target_path="/var/lib/aof-data/vectors",
            ),
            "k-abort",
            payload_bytes_data=buf.getvalue(),
        )
        aborted = bootstrap.abort_bootstrap_job(db, operator_ctx, job3.id, job3.version_no, "cancelled")
        assert aborted.status == "ABORTED"
        assert environments.environment(db, admin_ctx, env_view.id).locked_by_bootstrap_job_id is None
