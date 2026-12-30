import base64
import inspect
import json
from uuid import UUID
from xml.etree import ElementTree as ET

from sqlalchemy import select

from app.adapters.ci import (
    CIUnavailable,
    DispatchRejected,
    JenkinsAdapter,
    UnknownOutcome,
    bounded,
    credential_xml,
    job_xml,
)
from app.adapters.protocols import (
    DeploymentSnapshot,
    ExecutionRef,
    GitCheckoutBinding,
    ReleaseSpec,
    SealedSecret,
)
from app.models import Credential, Release
from . import compose_guard
from .compose import (
    ComposeReleaseSpec,
    SubprocessComposeRunner,
    compose_command,
    manifest,
)
from .compose_guard import format_dotenv
from ._worker_driver_local import _WORKER_DRIVER_LOCAL_PY
from ._worker_driver_remote import _WORKER_DRIVER_REMOTE_PY

__all__ = [
    "ComposeReleaseSpec",
    "JenkinsComposeDeploymentAdapter",
    "SubprocessComposeRunner",
]

WORKER_DRIVER_PY = _WORKER_DRIVER_LOCAL_PY + _WORKER_DRIVER_REMOTE_PY

class JenkinsComposeDeploymentAdapter(JenkinsAdapter):
    """Each immutable release gets a platform-generated job on the trusted target."""

    def _expected_controller(self, ctx, token: str) -> str | None:
        with self.sessions() as db:
            return db.scalar(
                select(Release.controller_identity_sha256).where(
                    Release.workspace_id == ctx.workspace_id,
                    Release.client_run_token == token,
                )
            )

    def _binding(self, ctx, token):
        with self.sessions() as db:
            identifier = db.scalar(
                select(Release.id).where(
                    Release.workspace_id == ctx.workspace_id,
                    Release.client_run_token == token,
                )
            )
        if not identifier:
            raise CIUnavailable("Unknown deployment token")
        return f"aof-cd-{UUID(identifier).hex}", ""

    def _sync_secret_b64(
        self,
        ctx,
        client,
        cred_id: str | None,
        expected_kind: str,
        prefix: str,
        transform=None,
    ) -> str | None:
        if not cred_id:
            return None
        with self.sessions() as db:
            row = db.execute(
                select(Credential.ciphertext, Credential.key_version).where(
                    Credential.workspace_id == ctx.workspace_id,
                    Credential.id == cred_id,
                    Credential.kind == expected_kind,
                )
            ).one_or_none()
            if not row:
                raise DispatchRejected(f"Deployment {expected_kind} credential unavailable")
            raw_bytes = self.secrets.open(ctx, cred_id, SealedSecret(*row)).get_secret_value()
        if transform is not None:
            raw_bytes = transform(raw_bytes)
        b64_payload = base64.b64encode(raw_bytes).decode("ascii")
        jcred_id = f"aof-{prefix}-{UUID(ctx.workspace_id).hex[:8]}-{UUID(cred_id).hex[:12]}"
        xml = credential_xml(
            jcred_id,
            "aof",
            b64_payload,
            f"AgentOpsFlow {expected_kind} secret for deployment",
        )
        cfg_path = f"credentials/store/system/domain/_/credential/{jcred_id}/config.xml"
        existing = client.get(cfg_path)
        if existing.status_code == 404:
            client.post(
                "credentials/store/system/domain/_/createCredentials",
                content=xml,
                headers={"Content-Type": "application/xml"},
            ).raise_for_status()
        else:
            existing.raise_for_status()
            client.post(
                cfg_path, content=xml, headers={"Content-Type": "application/xml"}
            ).raise_for_status()
        return jcred_id

    def _render_standard_managed_script(self, spec: ComposeReleaseSpec) -> str:
        encoded = base64.b64encode(manifest(spec).encode()).decode()
        deploy_command = " ".join(compose_command(spec, wait=False))
        verify_command = " ".join(compose_command(spec, recreate=False))
        port = int(spec.container_port)
        hp = spec.health_path or "/health"
        marker_cmd = (
            f'docker compose -p {spec.compose_project_name} -f compose.json exec -T app '
            f'python -c "from urllib.request import urlopen; '
            f"r=urlopen('http://127.0.0.1:{port}{hp}',timeout=2); "
            f'print(r.headers.get(\'X-Demo-Data-Marker\',\'\'))" > marker.txt || true'
            if spec.probe_mode == "HTTP"
            else ": > marker.txt"
        )
        return f"""pipeline {{
    agent {{ label 'trusted-cd' }}
    options {{
        skipDefaultCheckout()
        timeout(time: 5, unit: 'MINUTES')
    }}
    parameters {{
        string(name: 'CLIENT_RUN_TOKEN', defaultValue: '', trim: true)
    }}
    stages {{
        stage('deploy') {{
            steps {{
                deleteDir()
                writeFile file: 'compose.json', text: '{encoded}', encoding: 'Base64'
                sh '{deploy_command}'
            }}
        }}
        stage('verify-health') {{
            steps {{
                sh '{verify_command}'
                sh '''{marker_cmd}'''
                archiveArtifacts artifacts: 'marker.txt', allowEmptyArchive: true
            }}
        }}
    }}
    post {{
        always {{
            cleanWs(deleteDirs: true, disableDeferredWipeout: true)
        }}
    }}
}}"""

    def _render_extended_script(
        self,
        spec: ComposeReleaseSpec,
        git_binding: GitCheckoutBinding,
        env_jcred: str | None,
        ssh_jcred: str | None,
        *,
        workspace_id: str,
    ) -> str:
        guard_b64 = base64.b64encode(
            inspect.getsource(compose_guard).encode("utf-8")
        ).decode("ascii")
        driver_b64 = base64.b64encode(WORKER_DRIVER_PY.encode("utf-8")).decode("ascii")
        cfg_payload = {
            "release_id": spec.release_id,
            "workspace_id": workspace_id,
            "compose_project_name": spec.compose_project_name,
            "commit_sha": spec.commit_sha,
            "deploy_mode": spec.deploy_mode,
            "target_type": spec.target_type,
            "compose_file": spec.compose_file,
            "entry_service": spec.entry_service,
            "container_port": int(spec.container_port),
            "probe_mode": spec.probe_mode,
            "health_path": spec.health_path,
            "ready_path": spec.ready_path,
            "source_mode": spec.source_mode,
            "source_snapshot_id": spec.source_snapshot_id,
            "repository_url": spec.repository_url,
            "branch": spec.branch,
            "git_auth_mode": git_binding.auth_mode,
            "git_ssh_known_hosts": git_binding.ssh_known_hosts,
            "git_ca_bundle_pem": git_binding.ca_bundle_pem,
            "allowed_bind_prefixes": list(spec.allowed_bind_prefixes),
            "ssh_host": spec.ssh_host,
            "ssh_port": int(spec.ssh_port),
            "ssh_user": spec.ssh_user,
            "ssh_known_hosts": spec.ssh_known_hosts,
            "remote_deploy_dir": spec.remote_deploy_dir,
            "expected_compose_sha256": spec.expected_compose_sha256,
            "no_build": bool(spec.no_build),
            "pre_deploy_migration": spec.pre_deploy_migration,
            "compose_options": spec.compose_options,
        }
        spec_b64 = base64.b64encode(
            json.dumps(cfg_payload).encode("utf-8")
        ).decode("ascii")
        managed_write = ""
        if spec.deploy_mode == "MANAGED_IMAGE":
            m_b64 = base64.b64encode(manifest(spec).encode("utf-8")).decode("ascii")
            managed_write = (
                f"writeFile file: 'compose.json', text: '{m_b64}', encoding: 'Base64'\n                "
            )
        bindings: list[str] = []
        if git_binding.auth_mode == "HTTP_ASKPASS" and git_binding.jcred_id:
            bindings.append(
                f"usernamePassword(credentialsId: '{git_binding.jcred_id}', usernameVariable: 'AOF_GIT_USER', passwordVariable: 'AOF_GIT_PASS')"
            )
        elif git_binding.auth_mode == "SSH_KEY" and git_binding.jcred_id:
            bindings.append(
                f"string(credentialsId: '{git_binding.jcred_id}', variable: 'AOF_GIT_SSH_KEY_B64')"
            )
        if env_jcred:
            bindings.append(
                f"usernamePassword(credentialsId: '{env_jcred}', usernameVariable: 'AOF_ENV_U', passwordVariable: 'AOF_ENV_B64')"
            )
        if ssh_jcred:
            bindings.append(
                f"usernamePassword(credentialsId: '{ssh_jcred}', usernameVariable: 'AOF_SSH_U', passwordVariable: 'AOF_SSH_KEY_B64')"
            )
        deploy_step = "sh 'python3 driver.py deploy'"
        verify_step = "sh 'python3 driver.py verify'"
        if bindings:
            joined = ", ".join(bindings)
            deploy_step = f"withCredentials([{joined}]) {{\n                    {deploy_step}\n                }}"
        if ssh_jcred:
            ssh_only = f"usernamePassword(credentialsId: '{ssh_jcred}', usernameVariable: 'AOF_SSH_U', passwordVariable: 'AOF_SSH_KEY_B64')"
            verify_step = f"withCredentials([{ssh_only}]) {{\n                    {verify_step}\n                }}"
        extra_params = (
            "\n        password(name: 'AOF_SNAPSHOT_FETCH_TOKEN', defaultValue: '', description: 'One-time source snapshot fetch token')"
            if spec.source_mode == "SNAPSHOT"
            else ""
        )
        return f"""pipeline {{
    agent {{ label 'trusted-cd' }}
    options {{
        skipDefaultCheckout()
        timeout(time: 30, unit: 'MINUTES')
    }}
    parameters {{
        string(name: 'CLIENT_RUN_TOKEN', defaultValue: '', trim: true){extra_params}
    }}
    stages {{
        stage('deploy') {{
            steps {{
                deleteDir()
                writeFile file: 'compose_guard.py', text: '{guard_b64}', encoding: 'Base64'
                writeFile file: 'driver.py', text: '{driver_b64}', encoding: 'Base64'
                writeFile file: 'aof_spec.json', text: '{spec_b64}', encoding: 'Base64'
                {managed_write}{deploy_step}
            }}
        }}
        stage('verify-health') {{
            steps {{
                {verify_step}
                archiveArtifacts artifacts: 'marker.txt,migration_result.json', allowEmptyArchive: true
            }}
        }}
    }}
    post {{
        always {{
            cleanWs(deleteDirs: true, disableDeferredWipeout: true)
        }}
    }}
}}"""

    def _prepare_extended_script(
        self, ctx, client, spec: ComposeReleaseSpec
    ) -> tuple[str, list[str], dict[str, str]]:
        if spec.deploy_mode == "REPO_COMPOSE" and spec.source_mode == "SNAPSHOT":
            if not spec.source_snapshot_id or not spec.snapshot_fetch_token:
                raise DispatchRejected("Snapshot deployment missing snapshot grant token")
            git_binding = GitCheckoutBinding()
        elif spec.deploy_mode == "REPO_COMPOSE" and spec.project_id:
            git_binding = self.sync_git_checkout_binding(ctx, client, spec.project_id)
        else:
            git_binding = GitCheckoutBinding()

        def _parse_env_bundle(raw: bytes) -> bytes:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("env_bundle must be a JSON object")
            return format_dotenv(parsed).encode("utf-8")

        env_jcred = self._sync_secret_b64(
            ctx,
            client,
            spec.env_credential_id,
            "env_bundle",
            "env",
            transform=_parse_env_bundle,
        )
        ssh_jcred = (
            self._sync_secret_b64(
                ctx, client, spec.ssh_credential_id, "ssh", "ssh"
            )
            if spec.target_type == "REMOTE_SSH_COMPOSE"
            else None
        )
        script = self._render_extended_script(
            spec,
            git_binding,
            env_jcred,
            ssh_jcred,
            workspace_id=ctx.workspace_id,
        )
        param_names = ["CLIENT_RUN_TOKEN"]
        extra_build_params: dict[str, str] = {}
        if spec.source_mode == "SNAPSHOT":
            assert spec.snapshot_fetch_token is not None
            param_names.append("AOF_SNAPSHOT_FETCH_TOKEN")
            extra_build_params["AOF_SNAPSHOT_FETCH_TOKEN"] = spec.snapshot_fetch_token
        return script, param_names, extra_build_params

    def start(self, ctx, spec: ReleaseSpec, client_run_token: str) -> ExecutionRef:
        if not isinstance(spec, ComposeReleaseSpec):
            raise DispatchRejected("Incomplete target specification")
        job, _ = self._binding(ctx, client_run_token)
        use_standard = (
            spec.deploy_mode == "MANAGED_IMAGE"
            and spec.target_type == "LOCAL_COMPOSE"
            and not spec.env_credential_id
            and not spec.pre_deploy_migration
        )
        submitting = False
        expected_ctrl = self._expected_controller(ctx, client_run_token)
        try:
            with self._client(
                ctx,
                mutate=True,
                expected_controller=expected_ctrl,
                require_controller=True,
            ) as client:
                agent = client.get("computer/trusted-cd-1/api/json")
                if agent.status_code == 200 and agent.json().get("offline") is True:
                    raise DispatchRejected(
                        "Trusted CD agent is offline; enable Compose profile cd"
                    )
                if use_standard:
                    script = self._render_standard_managed_script(spec)
                    param_names = ["CLIENT_RUN_TOKEN"]
                    build_params = {"CLIENT_RUN_TOKEN": client_run_token}
                else:
                    script, param_names, extra_build_params = (
                        self._prepare_extended_script(ctx, client, spec)
                    )
                    build_params = {
                        "CLIENT_RUN_TOKEN": client_run_token,
                        **extra_build_params,
                    }
                xml = ET.fromstring(job_xml(script, param_names))
                node = xml.find("assignedNode")
                assert node is not None
                node.text = "trusted-cd"
                config = client.get(f"job/{job}/config.xml")
                if config.status_code == 404:
                    client.post(
                        "createItem",
                        params={"name": job},
                        content=ET.tostring(xml),
                        headers={"Content-Type": "application/xml"},
                    ).raise_for_status()
                else:
                    config.raise_for_status()
                    raise DispatchRejected("Deployment job already exists")
                submitting = True
                response = client.post(
                    f"job/{job}/buildWithParameters",
                    data=build_params,
                )
                if 400 <= response.status_code < 500:
                    raise DispatchRejected("Deployment rejected")
                response.raise_for_status()
                queue = (
                    response.headers.get("Location", "").rstrip("/").rsplit("/", 1)[-1]
                )
                if not queue.isdecimal():
                    raise UnknownOutcome("Queue acknowledgement unavailable")
                ctrl = getattr(client, "_aof_controller_identity", None)
                return ExecutionRef(job, client_run_token, queue, None, controller_identity_sha256=ctrl)
        except DispatchRejected:
            raise
        except CIUnavailable as exc:
            if submitting:
                raise UnknownOutcome(
                    "Deployment submission requires reconciliation"
                ) from exc
            raise DispatchRejected("Deployment job provisioning failed") from exc
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError) as exc:
            if submitting:
                raise UnknownOutcome(
                    "Deployment submission requires reconciliation"
                ) from exc
            raise DispatchRejected("Invalid deployment credential or configuration") from exc

    def observe(self, ctx, ref):
        observation = super().observe(ctx, ref)
        if observation.status in {"QUEUED", "RUNNING"}:
            if any(
                s["stage_key"] == "deploy" and s["status"] == "SUCCEEDED"
                for s in observation.stages
            ):
                return DeploymentSnapshot("VERIFYING_HEALTH", None, None)
            return DeploymentSnapshot(observation.status, None, None)
        if observation.status == "ABORTED" and observation.ref.build_number is None:
            return DeploymentSnapshot("FAILED", None, None)
        verified = observation.status == "SUCCESS" and any(
            s["stage_key"] == "verify-health" and s["status"] == "SUCCEEDED"
            for s in observation.stages
        )
        health: dict[str, object] = {"passed": verified}
        if verified:
            job, _ = self._binding(ctx, ref.client_run_token)
            build = observation.ref
            expected_ctrl = build.controller_identity_sha256 or self._expected_controller(ctx, ref.client_run_token)
            path = f"job/{job}/{build.build_number}/artifact/marker.txt"
            with self._client(ctx, expected_controller=expected_ctrl, require_controller=True) as client, client.stream("GET", path) as response:
                if response.status_code != 404:
                    health["data_marker"] = (
                        bounded(response, 1024)
                        .decode("utf8", errors="replace")
                        .strip()
                    )
        return DeploymentSnapshot(
            "HEALTHY" if verified else "DEGRADED",
            {"passed": verified},
            health,
        )
