import asyncio
from threading import Lock
import base64
import logging
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.exc import StaleDataError
from starlette.exceptions import HTTPException
from app.adapters.artifacts import LocalFsArtifactStore
from app.adapters.detector import RuleBasedProjectDetector
from app.adapters.generator import DeclarativeJenkinsfileGenerator
from app.adapters.git import RoutingGitProvider
from app.adapters.git.remediation import RemediationGitAdapter
from app.adapters.llm import ModelProviders
from app.adapters.protocols import RedactedEvent, SealedSecret
from app.adapters.identity import LocalJwtIdentityAdapter
from app.adapters.observability import (
    LangfuseObservabilityAdapter,
    StructuredLogObservabilityAdapter,
)
from app.adapters.secrets import LocalEncryptedSecretAdapter
from app.adapters.local_workspace import CompanionCommandRuntimeProvider
from app.adapters.knowledge import build_knowledge_connectors
from app.adapters.knowledge.host_companion_bridge import make_host_companion_file_reader
from app.domains.knowledge import KnowledgeService
from app.domains.local_workspace.companion_auth import CompanionReplayCache
from app.api.knowledge_routes import router as knowledge_router
from app.api.local_workspace_routes import router as local_workspace_router
from app.api.mcp_routes import router as mcp_router
from app.api.deps import canonical_id
from app.adapters.ci import JenkinsAdapter
from app.adapters.deploy import JenkinsComposeDeploymentAdapter
from app.adapters.deploy.provenance import BuildManifests
from app.api.deployments_routes import router as deployments_router
from app.api.diagnostics_routes import router as diagnostics_router
from app.api.runs_routes import router as runs_router
from app.api.webhooks_routes import router as webhooks_router
from app.reconciliation import reconcile_once
from app.domains.deployments.reconciler import renew_leases
from app.api.evaluations_routes import router as evaluations_router
from app.api.quality_gates_routes import router as quality_gates_router
from app.api.projects_routes import router as projects_router
from app.api.remediations_routes import router as remediations_router
from app.api.snapshots_routes import router as snapshots_router
from app.domains.workspaces.membership import membership_query
from app.api.routes import router
from app.core.attestation import VerifierKeyRing, load_or_bootstrap_verifier_public_key
from app.core.config import Settings, installation_secret
from app.core.context import AccessContext
from app.core.db import create_db_engine
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.core.security_guards import GitNetworkPolicy
from app.core.throttle import LoginThrottle
from app.domains.workspaces.bootstrap import bootstrap
from app.domains.workspaces.governance import (
    GIT_HTTP_CREDENTIAL_KINDS,
    GIT_SSH_CREDENTIAL_KINDS,
    load_git_network_policy,
    redactor_for,
)
from app.models import Credential, User
from app.models.base import new_id, utcnow


def _alembic_config(database_url: str) -> Config:
    import sys

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass and (Path(meipass) / "alembic.ini").is_file():
        root = Path(meipass)
    else:
        root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return cfg


_VALIDATION_LOC_PREFIXES = frozenset({"body", "query", "path", "header", "cookie"})
_MAX_VALIDATION_ERRORS = 10


def _format_validation_error(
    exc: RequestValidationError,
) -> tuple[str, dict[str, object]]:
    """Build safe, redacted field-level validation errors without echoing raw inputs."""
    redactor = Redactor()
    items: list[dict[str, object]] = []
    for raw in exc.errors()[:_MAX_VALIDATION_ERRORS]:
        raw_loc = raw.get("loc") or ()
        loc = [str(part) for part in raw_loc]
        if len(loc) > 1 and loc[0] in _VALIDATION_LOC_PREFIXES:
            field = ".".join(loc[1:])
        elif loc:
            field = ".".join(loc)
        else:
            field = "request"
        msg = str(raw.get("msg") or "Invalid value").strip()
        if msg.startswith("Value error, "):
            msg = msg.removeprefix("Value error, ").strip()
        msg = redactor.redact(msg)[:200] or "Invalid value"
        err_type = str(raw.get("type") or "value_error")[:80]
        items.append(
            {
                "field": field,
                "loc": loc,
                "message": msg,
                "type": err_type,
            }
        )
    if not items:
        return "Invalid request", {"errors": []}
    parts = [
        f"{item['field']} — {item['message']}"
        if item["field"] not in {"body", "request"}
        else str(item["message"])
        for item in items[:3]
    ]
    suffix = f" (+{len(items) - 3} more)" if len(items) > 3 else ""
    summary = f"Invalid request: {'; '.join(parts)}{suffix}"
    return summary, {"errors": items}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        command.upgrade(_alembic_config(settings.database_url), "head")
        engine = create_db_engine(settings.database_url)
        sessions = sessionmaker(engine)
        try:
            master = (
                base64.b64decode(
                    settings.agentopsflow_master_key.get_secret_value(), validate=True
                )
                if settings.agentopsflow_master_key
                else installation_secret(
                    settings.secret_key_file, lambda: secrets.token_bytes(32)
                )
            )
            signing = (
                settings.jwt_secret_key.get_secret_value().encode()
                if settings.jwt_secret_key
                else installation_secret(
                    settings.secret_key_file.parent / "jwt.key",
                    lambda: secrets.token_bytes(32),
                )
            )

            def lookup(wid: str, subject: str) -> tuple[str, str] | None:
                with sessions() as db:
                    row = db.execute(
                        membership_query(wid).where(
                            User.identity_provider == "local", User.subject == subject
                        )
                    ).one_or_none()
                    return (
                        (row[0].id, row[0].password_hash)
                        if row and row[0].password_hash
                        else None
                    )

            git_cred_kinds = tuple(
                sorted(GIT_HTTP_CREDENTIAL_KINDS | GIT_SSH_CREDENTIAL_KINDS)
            )

            def git_credential(
                ctx: AccessContext, identifier: str
            ) -> SealedSecret | None:
                with sessions() as db:
                    row = db.execute(
                        select(Credential.ciphertext, Credential.key_version).where(
                            Credential.workspace_id == ctx.workspace_id,
                            Credential.id == identifier,
                            Credential.kind.in_(git_cred_kinds),
                        )
                    ).one_or_none()
                    return SealedSecret(*row) if row else None

            def git_policy(ctx: AccessContext) -> GitNetworkPolicy:
                with sessions() as db:
                    return load_git_network_policy(db, ctx, settings=settings)

            app.state.settings = settings
            app.state.companion_replay_cache = CompanionReplayCache()
            app.state.development_runtime_provider = CompanionCommandRuntimeProvider(app.state)
            app.state.identity = LocalJwtIdentityAdapter(
                signing,
                lookup,
                session_ttl_minutes=settings.session_ttl_minutes,
            )
            app.state.throttle = LoginThrottle()
            app.state.engine = engine
            app.state.sessions = sessions
            app.state.secrets = LocalEncryptedSecretAdapter(master)
            app.state.knowledge_connectors = build_knowledge_connectors(
                settings.local_knowledge_roots,
                shared_control_plane_roots=settings.shared_local_knowledge_roots,
                host_companion_reader=make_host_companion_file_reader(sessions),
            )
            app.state.knowledge = KnowledgeService(
                sessions,
                app.state.knowledge_connectors,
                app.state.secrets,
                redactor_factory=lambda ctx: redactor_for(app.state, ctx),
            )
            app.state.git = RoutingGitProvider(
                settings.local_git_roots,
                app.state.secrets,
                git_credential,
                policy_lookup=git_policy,
                mirrors_dir=settings.git_mirrors_dir,
                ca_bundles_dir=settings.git_ca_bundles_dir,
            )
            app.state.remediation_git = RemediationGitAdapter(
                app.state.git, settings.remediation_repos_dir
            )
            app.state.llm = ModelProviders(
                connect_timeout_seconds=settings.llm_connect_timeout_seconds,
                diagnose_timeout_seconds=settings.llm_diagnose_timeout_seconds,
                remediation_timeout_seconds=settings.llm_remediation_timeout_seconds,
                diagnose_max_tokens=settings.llm_diagnose_max_tokens,
            )
            app.state.project_detector = RuleBasedProjectDetector()
            app.state.pipeline_generator = DeclarativeJenkinsfileGenerator()
            app.state.artifacts = LocalFsArtifactStore(settings.artifacts_dir)
            verifier_key_path = settings.secret_key_file.parent / "eval_verifier_ed25519.key"
            active_verifier_key_id, verifier_pub_key = load_or_bootstrap_verifier_public_key(
                verifier_key_path
            )
            eval_verifier_keys = VerifierKeyRing()
            eval_verifier_keys.register(verifier_pub_key)
            app.state.active_verifier_key_id = active_verifier_key_id
            app.state.eval_verifier_keys = eval_verifier_keys
            app.state.observability = LangfuseObservabilityAdapter(
                sessions,
                app.state.secrets,
                fallback=StructuredLogObservabilityAdapter(Redactor()),
                redactor_factory=lambda ctx: redactor_for(app.state, ctx),
            )
            with sessions() as db:
                app.state.bootstrap_workspace_id = bootstrap(db, settings)
            app.state.ci = JenkinsAdapter(sessions, app.state.secrets)
            app.state.build_manifests = BuildManifests(app.state.ci, app.state.artifacts)
            app.state.deployment_provider = JenkinsComposeDeploymentAdapter(sessions, app.state.secrets)
            app.state.reconcile_lock = Lock()
            app.state.recover_journals = True
            stopped = asyncio.Event()

            async def reconcile_loop():
                while not stopped.is_set():
                    try:
                        await asyncio.to_thread(reconcile_once, app)
                    except Exception:
                        logging.getLogger(__name__).error("Reconciliation sweep interrupted")
                    try:
                        await asyncio.wait_for(stopped.wait(), settings.reconcile_interval_seconds)
                    except TimeoutError:
                        pass

            async def heartbeat_loop():
                while not stopped.is_set():
                    try:
                        await asyncio.wait_for(stopped.wait(), 20)
                    except TimeoutError:
                        try:
                            await asyncio.to_thread(renew_leases, app.state)
                        except Exception:
                            logging.getLogger(__name__).exception("Deployment lease renewal interrupted")

            workers = ([asyncio.create_task(reconcile_loop()), asyncio.create_task(heartbeat_loop())]
                       if settings.enable_background_reconciler else [])
            try:
                yield
            finally:
                stopped.set()
                await asyncio.gather(*workers)
        finally:
            engine.dispose()

    app = FastAPI(lifespan=lifespan)
    app.include_router(router)
    app.include_router(local_workspace_router)
    app.include_router(projects_router)
    app.include_router(snapshots_router)
    app.include_router(runs_router)
    app.include_router(deployments_router)
    app.include_router(diagnostics_router)
    app.include_router(webhooks_router)
    app.include_router(evaluations_router)
    app.include_router(quality_gates_router)
    app.include_router(remediations_router)
    app.include_router(knowledge_router)
    app.include_router(mcp_router)

    def error(request, status, code, message, details=None):
        correlation = request.state.correlation_id
        return JSONResponse(
            {
                "error": {
                    "code": code,
                    "message": message,
                    "details": details if isinstance(details, dict) else {},
                    "correlation_id": correlation,
                }
            },
            status_code=status,
            headers={"X-Correlation-Id": correlation},
        )

    @app.middleware("http")
    async def correlate(request: Request, call_next):
        request.state.correlation_id = str(uuid4())
        try:
            if "x-correlation-id" in request.headers:
                request.state.correlation_id = canonical_id(
                    request.headers["x-correlation-id"]
                )
        except ServiceError as exc:
            return error(request, exc.status, exc.code, str(exc), exc.details)
        response = await call_next(request)
        response.headers["X-Correlation-Id"] = request.state.correlation_id
        ctx = getattr(request.state, "access_context", None)
        if ctx is not None:
            request.app.state.observability.emit(
                ctx,
                RedactedEvent(
                    new_id(),
                    "http.response",
                    utcnow(),
                    {"status": response.status_code},
                ),
            )
        elif response.status_code in (401, 403, 429):
            logging.getLogger("agentopsflow.security").warning(
                "Authentication denied status=%d correlation_id=%s",
                response.status_code,
                request.state.correlation_id,
            )
        return response

    @app.exception_handler(ServiceError)
    async def service_error(request, exc):
        return error(request, exc.status, exc.code, str(exc), exc.details)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        message, details = _format_validation_error(exc)
        return error(request, 422, "VALIDATION_ERROR", message, details)

    @app.exception_handler(StaleDataError)
    async def stale(request, exc):
        return error(request, 409, "STALE_VERSION", "Resource changed concurrently")

    @app.exception_handler(IntegrityError)
    async def conflict(request, exc):
        return error(request, 409, "CONFLICT", "Constraint conflict")

    @app.exception_handler(OperationalError)
    async def unavailable(request, exc):
        return error(request, 503, "DEPENDENCY_UNAVAILABLE", "Database unavailable")

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        codes = {
            400: "INVALID_HEADER",
            401: "UNAUTHENTICATED",
            403: "FORBIDDEN",
            404: "NOT_FOUND",
            409: "CONFLICT",
            413: "TOO_LARGE",
            422: "VALIDATION_ERROR",
            503: "DEPENDENCY_UNAVAILABLE",
        }
        return error(
            request,
            exc.status_code,
            codes.get(exc.status_code, "HTTP_ERROR"),
            "Request rejected",
        )

    return app


app = create_app()
