from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from io import BytesIO
import re
from urllib.parse import urlsplit
from uuid import UUID
from xml.etree import ElementTree as ET

import httpx
from sqlalchemy import select

from app.adapters.generator import DeclarativeJenkinsfileGenerator, JenkinsBlueprintSpec
from app.adapters.git.remote import PinnedGitTransport
from app.adapters.protocols import (
    ExecutionRef, ExecutionSnapshot, ExecutionSpec, LogPage, LookupResult, SealedSecret,
)
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.eval_policy import encoded_config, eval_stage, resolve_profiles
from app.models import EvalDataset, EvalDatasetVersion
from app.schemas.governance import ModelSettings
from app.core.security_guards import controller_identity, resolve_endpoint
from app.models import Credential, PipelineBlueprint, PipelineRun, Project, Workspace


class CIUnavailable(Exception):
    pass


class ReportTooLarge(ValueError):
    pass


class UnknownOutcome(CIUnavailable):
    pass


class DispatchRejected(Exception):
    pass


@dataclass(frozen=True)
class RemediationExecutionSpec(ExecutionSpec):
    repository_url: str
    stages: tuple[dict, ...]
    stack: dict


@dataclass(frozen=True)
class Observation(ExecutionSnapshot):
    ref: ExecutionRef


def job_name(workspace_id, project_id, revision):
    return f"aof-{UUID(workspace_id).hex[:8]}-{UUID(project_id).hex[:12]}-r{revision}"


def confined_script(script: str) -> str:
    """Accept declarative stages composed of literal shell/echo steps only.

    Groovy sandboxing controls APIs, not node selection. Validate the entire
    grammar before replacing the sole scheduling expression.
    """
    literal = r"'(?:[^'\\\x00-\x1f]|\\['\\])*'"
    step = rf"(?:sh|echo)\s+{literal}\s*;?\s*"
    stage = rf"stage\s*\(\s*{literal}\s*\)\s*\{{\s*steps\s*\{{\s*(?:{step})+\}}\s*\}}\s*"
    agent = r"any|\{\s*label\s+'untrusted-eval'\s*\}"
    match = re.fullmatch(rf"\s*pipeline\s*\{{\s*agent\s+(?P<agent>{agent})\s+stages\s*\{{\s*(?:{stage})+\}}\s*\}}\s*", script)
    if match is None:
        raise DispatchRejected("Unsupported repository Pipeline syntax")
    return script[:match.start("agent")] + "{ label 'untrusted-eval' }" + script[match.end("agent"):]


_SECRET_PARAM_NAMES = frozenset({"AOF_EXECUTION_FETCH_TOKEN"})


def job_xml(script, parameters):
    root = ET.Element("flow-definition")
    ET.SubElement(root, "assignedNode").text = "untrusted-eval"
    props = ET.SubElement(root, "properties")
    defs = ET.SubElement(ET.SubElement(props, "hudson.model.ParametersDefinitionProperty"), "parameterDefinitions")
    for name in parameters:
        tag = (
            "hudson.model.PasswordParameterDefinition"
            if name in _SECRET_PARAM_NAMES
            else "hudson.model.StringParameterDefinition"
        )
        ET.SubElement(ET.SubElement(defs, tag), "name").text = name
    definition = ET.SubElement(root, "definition", {"class": "org.jenkinsci.plugins.workflow.cps.CpsFlowDefinition"})
    ET.SubElement(definition, "script").text = script
    ET.SubElement(definition, "sandbox").text = "true"
    return ET.tostring(root, encoding="utf-8")


def credential_xml(cred_id: str, username: str, password: str, description: str) -> bytes:
    root = ET.Element(
        "com.cloudbees.plugins.credentials.impl.UsernamePasswordCredentialsImpl"
    )
    ET.SubElement(root, "scope").text = "GLOBAL"
    ET.SubElement(root, "id").text = cred_id
    ET.SubElement(root, "description").text = description
    ET.SubElement(root, "username").text = username
    ET.SubElement(root, "password").text = password
    ET.SubElement(root, "usernameSecret").text = "false"
    return ET.tostring(root, encoding="utf-8")


def disable_eval_stage(script: str) -> str:
    """Disable the generated eval stage cleanly without modifying the Blueprint."""
    if "stage('eval')" not in script:
        return script
    pattern = (
        r"(^        stage\('eval'\) \{\n(?:            options \{\n.*\n            \}\n)?)"
        r"            when \{ expression \{ return params\.AOF_EVAL_CACHE_HIT != 'true' \} \}\n"
    )
    updated, count = re.subn(
        pattern,
        r"\1            when { expression { return false } }\n",
        script,
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise DispatchRejected("Cannot disable evaluation stage")
    return updated


def inject_eval_credentials(script: str, bindings: dict[str, str]) -> str:
    if not bindings:
        return script
    # Only match generated stage boundaries. Shell overrides are escaped single-line literals.
    match = re.search(
        r"^        stage\('eval'\) \{\n(?:            options \{\n.*\n            \}\n)?"
        r"(?:            when \{ expression \{ return params\.AOF_EVAL_CACHE_HIT != 'true' \} \}\n)?"
        r'(?:            environment \{\n(?:                AOF_EVAL_\w+ = "\$\{params\.AOF_EVAL_\w+\}"\n)+            \}\n)?'
        r"            steps \{\n(?P<body>(?:\n|                sh [^\n]+\n)+)            \}$",
        script, re.MULTILINE,
    )
    if not match:
        raise DispatchRejected("Cannot scope evaluation credentials")
    entries = ", ".join(
        f"string(credentialsId: '{identifier}', variable: 'AOF_{role.upper()}_LLM_API_KEY')"
        for role, identifier in bindings.items()
    )
    body = "".join("    " + line + "\n" for line in match["body"].split("\n") if line)
    wrapped = f"                withCredentials([{entries}]) {{\n{body}                }}\n"
    return script[:match.start("body")] + wrapped + script[match.end("body"):]


def isolated_checkout(script: str, url: str) -> str:
    # Only the worker's read-only Git mount or a canonical public Git host.
    # No userinfo, Groovy escapes, query strings, or parent path segments.
    if not re.fullmatch(
        r"(?:(?:file://)?/mnt/(?:demo-repos|remediation-repos)/(?:[\w.-]+/)*[\w.-]+"
        r"|https://(?:github|gitee)\.com/[\w.-]+/[\w.-]+)", url
    ) or any(part in {".", ".."} for part in url.split("/")):
        raise DispatchRejected("Invalid verification repository")
    script, count = re.subn(
        r"^        AOF_REPOSITORY_URL = '[^\n]*'$",
        f"        AOF_REPOSITORY_URL = '{url}'",
        script, flags=re.MULTILINE,
    )
    if count != 1:
        raise DispatchRejected("Cannot bind verification checkout")
    return script


def inject_checkout_credentials(script: str, cred_id: str) -> str:
    marker = "stage('checkout')"
    idx = script.find(marker)
    if idx < 0:
        return script
    sh_marker = "sh '''#!/bin/sh"
    sh_start = script.find(sh_marker, idx)
    if sh_start < 0:
        return script
    sh_end = script.find("'''", sh_start + len(sh_marker))
    if sh_end < 0:
        return script
    sh_block = script[sh_start : sh_end + 3]
    wrapped = (
        f"withCredentials([usernamePassword(credentialsId: '{cred_id}', "
        "usernameVariable: 'AOF_GIT_USER', passwordVariable: 'AOF_GIT_PASS')]) {\n"
        f"                    {sh_block}\n"
        "                }"
    )
    return script[:sh_start] + wrapped + script[sh_end + 3 :]


def bounded(response, limit, error=CIUnavailable):
    data = bytearray()
    for chunk in response.raise_for_status().iter_bytes(chunk_size=65536):
        if len(data) + len(chunk) > limit:
            raise error('Jenkins response exceeds size limit')
        data.extend(chunk)
    return bytes(data)


def _matches(record, token):
    return any(p.get("name") == "CLIENT_RUN_TOKEN" and p.get("value") == token
               for action in record.get("actions", []) for p in action.get("parameters", []))


def _time(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc) if ms else None


_STAGE_STATUS_MAP = {
    "NOT_EXECUTED": "SKIPPED",
    "PAUSED_PENDING_INPUT": "RUNNING",
    "IN_PROGRESS": "RUNNING",
    "SUCCESS": "SUCCEEDED",
    "FAILED": "FAILED",
    "UNSTABLE": "FAILED",
    "ABORTED": "CANCELED",
    "QUEUED": "PENDING",
}


def _parse_stages(items: list[dict]) -> tuple[dict, ...]:
    stages = []
    prior_failed = False
    for item in items:
        name = item["name"]
        raw = item["status"]
        is_post = name.startswith("Declarative:")
        if prior_failed and not is_post and raw in {"FAILED", "NOT_EXECUTED"}:
            # Sequential declarative stages after a failed stage are skipped by Jenkins
            # even though wfapi/describe copies the upstream FAILED status onto them.
            state = "SKIPPED"
        else:
            state = _STAGE_STATUS_MAP.get(raw, "ERROR")
            if not is_post and raw == "FAILED":
                prior_failed = True
        start = item.get("startTimeMillis")
        end = (
            start + item["durationMillis"]
            if start and state not in {"RUNNING", "PENDING"} and "durationMillis" in item
            else None
        )
        stages.append(
            dict(
                stage_key=name,
                status=state,
                started_at=_time(start),
                finished_at=_time(end),
            )
        )
    return tuple(stages)


class JenkinsAdapter:
    def __init__(self, sessions, secrets, transport: httpx.BaseTransport | None = None):
        self.sessions = sessions
        self.secrets = secrets
        self.transport = transport

    def current_controller_identity(self, ctx) -> str:
        with self.sessions() as db:
            settings = (
                db.scalar(
                    select(Workspace.jenkins_settings_json).where(
                        Workspace.id == ctx.workspace_id
                    )
                )
                or {}
            )
            url = settings.get("url")
            if not url:
                raise CIUnavailable("Jenkins is unconfigured")
            return controller_identity(url)

    def _expected_controller(self, ctx, token: str) -> str | None:
        with self.sessions() as db:
            return db.scalar(
                select(PipelineRun.controller_identity_sha256).where(
                    PipelineRun.workspace_id == ctx.workspace_id,
                    PipelineRun.client_run_token == token,
                )
            )

    @contextmanager
    def _client(
        self,
        ctx,
        mutate=False,
        expected_controller: str | None = None,
        require_controller: bool = False,
    ):
        with self.sessions() as db:
            settings = db.scalar(select(Workspace.jenkins_settings_json).where(Workspace.id == ctx.workspace_id)) or {}
            url = settings.get("url")
            if not url:
                raise CIUnavailable("Jenkins is unconfigured")
            current_controller = controller_identity(url)
            if require_controller and (
                not expected_controller
                or not re.fullmatch(r"[0-9a-f]{64}", expected_controller)
            ):
                raise CIUnavailable("Missing or invalid Jenkins controller identity binding")
            if expected_controller is not None and (
                not re.fullmatch(r"[0-9a-f]{64}", expected_controller)
                or expected_controller != current_controller
            ):
                raise CIUnavailable("Jenkins controller endpoint changed since dispatch")
            auth = None
            credential = settings.get("credential_id")
            if credential:
                row = db.execute(select(Credential.ciphertext, Credential.key_version).where(
                    Credential.workspace_id == ctx.workspace_id, Credential.id == credential, Credential.kind == 'jenkins')).one_or_none()
                if not row:
                    raise CIUnavailable("Credential unavailable")
                value = self.secrets.open(ctx, credential, SealedSecret(*row)).get_secret_value().decode()
                username, sep, password = value.partition(":")
                auth = (username, password) if sep else ("aof_jenkins_admin", value)
        try:
            address = resolve_endpoint(url, allow_operator_local=True)
            with httpx.Client(base_url=url.rstrip("/") + "/", auth=auth, trust_env=False,
                              transport=self.transport or PinnedGitTransport(address), timeout=10) as client:
                if mutate:
                    crumb = client.get("crumbIssuer/api/json")
                    if crumb.status_code != 404:
                        data = crumb.raise_for_status().json()
                        client.headers[data["crumbRequestField"]] = data["crumb"]
                client._aof_controller_identity = current_controller  # type: ignore[attr-defined]
                yield client
        except (FileNotFoundError, ReportTooLarge):
            raise
        except (httpx.HTTPError, ValueError, TypeError, KeyError, OSError) as exc:
            raise CIUnavailable("Jenkins observation unavailable") from exc

    def _binding(self, ctx, token, spec=None):
        with self.sessions() as db:
            run = db.scalar(select(PipelineRun).where(PipelineRun.workspace_id == ctx.workspace_id,
                                                      PipelineRun.client_run_token == token))
            if run is None:
                raise CIUnavailable("Unknown run token")
            revision = db.scalar(select(PipelineBlueprint.revision).where(
                PipelineBlueprint.workspace_id == ctx.workspace_id, PipelineBlueprint.id == run.blueprint_id))
            job = job_name(ctx.workspace_id, run.project_id, revision)
            # A queued build must never inherit another build's checkout or credential bindings.
            plan = run.eval_plan_json or {}
            verification = run.trigger_type == "REMEDIATION"
            if spec is not None and verification != isinstance(spec, RemediationExecutionSpec):
                raise DispatchRejected("Invalid verification binding")
            if verification:
                if spec is not None:
                    candidate = plan.get("remediation_repo_url")
                    expected_url = candidate or db.scalar(select(Project.repository_url).where(
                        Project.workspace_id == ctx.workspace_id, Project.id == run.project_id
                    ))
                    if (
                        not plan.get("remediation_proposal_id")
                        or not run.branch.startswith("aof-remediation/")
                        or run.project_id != spec.project_id
                        or run.commit_sha != spec.commit_sha
                        or revision != spec.blueprint_revision
                        or expected_url != spec.repository_url
                        or (not candidate and not spec.repository_url.startswith("https://"))
                    ):
                        raise DispatchRejected("Invalid verification checkout binding")
                job += f"-verify-{UUID(run.id).hex}"
            elif plan.get("eval_enabled") is False:
                job += "-noeval"
            elif plan.get("cache_decision") == "HIT":
                job += "-cached"
            return job, run.branch

    def sync_git_credential(self, ctx: AccessContext, client: httpx.Client, project_id: str) -> str | None:
        with self.sessions() as db:
            proj = db.execute(
                select(Project.provider, Project.credential_id).where(
                    Project.workspace_id == ctx.workspace_id, Project.id == project_id
                )
            ).one_or_none()
            if not proj or not proj[1] or proj[0] == "local":
                return None
            provider, cred_uuid = proj
            row = db.execute(
                select(Credential.ciphertext, Credential.key_version).where(
                    Credential.workspace_id == ctx.workspace_id,
                    Credential.id == cred_uuid,
                    Credential.kind.in_(("git", "github", "gitee")),
                )
            ).one_or_none()
            if not row:
                raise DispatchRejected("Project Git credential unavailable")
            raw = (
                self.secrets.open(ctx, cred_uuid, SealedSecret(*row))
                .get_secret_value()
                .decode("utf-8")
            )
        user, sep, secret = raw.partition(":")
        if not sep:
            user = "oauth2" if provider == "gitee" else "x-access-token"
            secret = raw
        jcred_id = f"aof-git-{UUID(ctx.workspace_id).hex[:8]}-{UUID(cred_uuid).hex[:12]}"
        xml = credential_xml(jcred_id, user, secret, f"AgentOpsFlow Git credential for {project_id}")
        self._sync_credential(client, jcred_id, xml)
        return jcred_id

    @staticmethod
    def _sync_credential(client, jcred_id, xml):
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

    def sync_eval_credentials(self, ctx: AccessContext, client: httpx.Client, blueprint: PipelineBlueprint,
                              parameters=None) -> dict[str, str]:
        if (parameters or {}).get("AOF_EVAL_CACHE_HIT") == "true":
            return {}
        stage = eval_stage(blueprint.stage_config_json)
        if not stage or not stage.get("dataset_version_id"):
            return {}
        config = stage.get("model_config_json") or {}
        bindings = {}
        credentials: dict[str, bytes] = {}
        with self.sessions() as db:
            allowed = db.scalar(select(EvalDataset.allow_external_llm)
                .join(EvalDatasetVersion, EvalDatasetVersion.dataset_id == EvalDataset.id)
                .where(EvalDataset.workspace_id == ctx.workspace_id, EvalDataset.project_id == blueprint.project_id,
                       EvalDatasetVersion.workspace_id == ctx.workspace_id,
                       EvalDatasetVersion.id == stage["dataset_version_id"]))
            if allowed is None:
                raise DispatchRejected("Unknown evaluation dataset")
            raw = db.scalar(select(Workspace.model_settings_json).where(Workspace.id == ctx.workspace_id))
            try:
                selected = resolve_profiles(config, ModelSettings.model_validate(raw or {}).by_id, allowed)
                encoded = encoded_config(config, selected)
            except ValueError:
                raise DispatchRejected("Invalid evaluation profile or egress policy") from None
            if parameters is not None and (
                parameters.get("AOF_EVAL_LLM_CONFIG_B64", "") != encoded
                or parameters.get("AOF_ALLOW_EXTERNAL_LLM") != str(allowed).lower()
                or parameters.get("AOF_DATASET_VERSION_ID") != stage["dataset_version_id"]
            ):
                raise DispatchRejected("Evaluation binding changed before submission")
            is_attested = stage.get("execution_mode") == "PLATFORM_ATTESTED"
            if (
                is_attested
                and "target" in selected
                and "judge" in selected
                and selected["target"].credential_id
                and selected["target"].credential_id == selected["judge"].credential_id
            ):
                raise DispatchRejected(
                    "Target and Judge profiles cannot share a credential in PLATFORM_ATTESTED mode"
                )
            for role, profile in selected.items():
                # AC54: Never inject Judge credentials into untrusted SUT jobs in PLATFORM_ATTESTED mode.
                if is_attested and role == "judge":
                    continue
                if not profile.credential_id:
                    continue
                identifier = str(profile.credential_id)
                cid = f"aof-llm-{UUID(ctx.workspace_id).hex[:8]}-{profile.credential_id.hex[:12]}"
                bindings[role] = cid
                if cid in credentials:
                    continue
                row = db.execute(select(Credential.ciphertext, Credential.key_version).where(
                    Credential.workspace_id == ctx.workspace_id, Credential.id == identifier,
                    Credential.kind.in_(("model", "llm")))).one_or_none()
                if not row:
                    raise DispatchRejected("Evaluation credential unavailable")
                secret = self.secrets.open(ctx, identifier, SealedSecret(*row)).get_secret_value()
                root = ET.Element("org.jenkinsci.plugins.plaincredentials.impl.StringCredentialsImpl")
                ET.SubElement(root, "scope").text = "GLOBAL"
                ET.SubElement(root, "id").text = cid
                ET.SubElement(root, "secret").text = secret.decode("utf-8")
                credentials[cid] = ET.tostring(root, encoding="utf-8")
        for cid, xml in credentials.items():
            self._sync_credential(client, cid, xml)
        return bindings

    def dispatch(self, ctx: AccessContext, spec: ExecutionSpec, client_run_token: str) -> ExecutionRef:
        job, branch = self._binding(ctx, client_run_token, spec)
        with self.sessions() as db:
            blueprint = db.scalars(select(PipelineBlueprint).where(PipelineBlueprint.workspace_id == ctx.workspace_id,
                PipelineBlueprint.project_id == spec.project_id, PipelineBlueprint.revision == spec.blueprint_revision)).one()
            script = blueprint.rendered_jenkinsfile
            mode = blueprint.existing_jenkinsfile_mode
            if mode == "EXISTING":
                script = confined_script(script)
        if isinstance(spec, RemediationExecutionSpec):
            if mode != "GENERATED":
                raise DispatchRejected("Isolated checkout requires a generated Jenkinsfile")
            # Render only verification stages, including for remote proposals without
            # a local candidate mount. Never reuse the ordinary job's build stages.
            try:
                rendered = DeclarativeJenkinsfileGenerator().render(ctx, JenkinsBlueprintSpec(
                    stages=spec.stages, jenkinsfile_mode=mode,
                    template_revision=blueprint.template_version, repository_url="",
                    stack=spec.stack, commit_sha=spec.commit_sha,
                    existing_jenkinsfile=None, local_verification=not spec.repository_url.startswith("https://"),
                ))
            except ServiceError as exc:
                raise DispatchRejected("Invalid verification blueprint") from exc
            script = isolated_checkout(rendered.text, spec.repository_url)
        params = {**spec.parameters, "CLIENT_RUN_TOKEN": client_run_token, "GIT_COMMIT_SHA": spec.commit_sha, "GIT_BRANCH": branch}
        expected_ctrl = self._expected_controller(ctx, client_run_token)
        with self._client(
            ctx,
            mutate=True,
            expected_controller=expected_ctrl,
            require_controller=True,
        ) as client:
            if mode == "GENERATED" and (not isinstance(spec, RemediationExecutionSpec) or spec.repository_url.startswith("https://")):
                jcred_id = self.sync_git_credential(ctx, client, spec.project_id)
                if jcred_id:
                    script = inject_checkout_credentials(script, jcred_id)
            if mode == "GENERATED" and params.get("AOF_EVAL_SKIP") == "true":
                script = disable_eval_stage(script)
            elif mode == "GENERATED" and params.get("AOF_EVAL_CACHE_HIT") != "true":
                bindings = self.sync_eval_credentials(ctx, client, blueprint, params)
                script = inject_eval_credentials(script, bindings)
            xml = job_xml(script, params)
            config = f"job/{job}/config.xml"
            current = client.get(config)
            if current.status_code == 404:
                client.post("createItem", params={"name": job}, content=xml, headers={"Content-Type": "application/xml"}).raise_for_status()
            else:
                current.raise_for_status()
                client.post(config, content=xml, headers={"Content-Type": "application/xml"}).raise_for_status()
            try:
                response = client.post(f"job/{job}/buildWithParameters", data=params)
            except httpx.TransportError as exc:
                raise UnknownOutcome("Submission outcome unknown") from exc
            if 400 <= response.status_code < 500:
                raise DispatchRejected("Jenkins rejected submission")
            location = urlsplit(response.headers.get("Location", "")).path
            match = re.search(r"/queue/item/([0-9]+)/?$", location)
            if not response.is_success or not match:
                raise UnknownOutcome("Queue acknowledgement unavailable")
            ctrl = getattr(client, "_aof_controller_identity", None)
            return ExecutionRef(job, client_run_token, match[1], None, controller_identity_sha256=ctrl)

    def find(self, ctx, client_run_token):
        try:
            job, _ = self._binding(ctx, client_run_token)
            expected_ctrl = self._expected_controller(ctx, client_run_token)
            with self._client(ctx, expected_controller=expected_ctrl, require_controller=True) as client:
                ctrl = getattr(client, "_aof_controller_identity", None)
                queue = client.get("queue/api/json", params={"tree":"items[id,task[name],actions[parameters[name,value]],cancelled,executable[number]]"}).raise_for_status().json()["items"]
                builds = client.get(f"job/{job}/api/json", params={"tree":"builds[number,result,building,timestamp,actions[parameters[name,value]]]{0,50}"}).raise_for_status().json()["builds"]
                refs = [ExecutionRef(job, client_run_token, str(item["id"]), (item.get("executable") or {}).get("number"), controller_identity_sha256=ctrl)
                        for item in queue if item["task"]["name"] == job and _matches(item, client_run_token)]
                refs.extend(ExecutionRef(job, client_run_token, None, b["number"], controller_identity_sha256=ctrl) for b in builds
                            if _matches(b, client_run_token) and not any(r.build_number == b["number"] for r in refs))
                if len(refs) == 1:
                    return LookupResult("FOUND", refs[0])
                return LookupResult("UNKNOWN" if refs else "ABSENT", None)
        except CIUnavailable:
            return LookupResult("UNKNOWN", None)

    def observe(self, ctx, ref):
        job, _ = self._binding(ctx, ref.client_run_token)
        expected_ctrl = ref.controller_identity_sha256 or self._expected_controller(ctx, ref.client_run_token)
        with self._client(ctx, expected_controller=expected_ctrl, require_controller=True) as client:
            if ref.build_number is None:
                response = client.get(f"queue/item/{int(ref.queue_id)}/api/json")
                if response.status_code == 404:
                    found = self.find(ctx, ref.client_run_token)
                    if not found.ref or not found.ref.build_number:
                        raise CIUnavailable("Queue identity unavailable")
                    ref = found.ref
                else:
                    item = response.raise_for_status().json()
                    if item.get("task", {}).get("name", job) != job or ("actions" in item and not _matches(item,ref.client_run_token)):
                        raise CIUnavailable("Queue identity mismatch")
                    number = (item.get("executable") or {}).get("number")
                    if not number:
                        return Observation("ABORTED" if item.get("cancelled") else "QUEUED", (), None, None, ref)
                    ref = replace(ref, build_number=int(number))
            path = f"job/{job}/{int(ref.build_number)}/"
            build = client.get(path+"api/json").raise_for_status().json()
            if "actions" in build and not _matches(build, ref.client_run_token):
                raise CIUnavailable("Build identity mismatch")
            status = "RUNNING" if build.get("building") else build.get("result")
            if status not in {"RUNNING","SUCCESS","UNSTABLE","FAILURE","ABORTED","NOT_BUILT"}:
                raise CIUnavailable("Incomplete build observation")
            workflow = client.get(path+"wfapi/describe")
            stages = _parse_stages(workflow.raise_for_status().json()["stages"])
            start = build.get("timestamp")
            end = start + build["duration"] if start and status != "RUNNING" and "duration" in build else None
            return Observation(status, stages, _time(start), _time(end), ref)

    def cancel(self, ctx, ref):
        job, _ = self._binding(ctx, ref.client_run_token)
        expected_ctrl = ref.controller_identity_sha256 or self._expected_controller(ctx, ref.client_run_token)
        with self._client(ctx, mutate=True, expected_controller=expected_ctrl, require_controller=True) as client:
            if ref.build_number is None:
                response = client.post("queue/cancelItem", params={"id":int(ref.queue_id)})
            else:
                response = client.post(f"job/{job}/{int(ref.build_number)}/stop")
            if response.status_code not in {302,404,409}:
                response.raise_for_status()

    def logs(self, ctx, ref, offset):
        job, _ = self._binding(ctx, ref.client_run_token)
        expected_ctrl = ref.controller_identity_sha256 or self._expected_controller(ctx, ref.client_run_token)
        with self._client(ctx, expected_controller=expected_ctrl, require_controller=True) as client:
            with client.stream("GET", f"job/{job}/{int(ref.build_number)}/logText/progressiveText", params={"start":offset}) as response:
                content = bounded(response, 4 * 1024**2)
                cursor = int(response.headers["X-Text-Size"])
            if cursor < offset or (content and cursor == offset):
                raise CIUnavailable("Invalid provider cursor")
            return LogPage(content, cursor)

    def report(self, ctx, ref, name):
        path = {"junit":"testReport/api/json","eval_report.json":"artifact/eval_report.json"}[name]
        job, _ = self._binding(ctx, ref.client_run_token)
        expected_ctrl = ref.controller_identity_sha256 or self._expected_controller(ctx, ref.client_run_token)
        with self._client(ctx, expected_controller=expected_ctrl, require_controller=True) as client:
            with client.stream("GET", f"job/{job}/{int(ref.build_number)}/{path}") as response:
                if response.status_code == 404:
                    raise FileNotFoundError(name)
                return BytesIO(bounded(response, 32 * 1024**2, ReportTooLarge))
