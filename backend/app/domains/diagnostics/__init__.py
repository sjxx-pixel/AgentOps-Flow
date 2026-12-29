from collections.abc import Callable
from pathlib import Path

from cryptography.exceptions import InvalidTag
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.adapters.llm import ModelConfig, ModelSuggestions, egress_denied, unavailable
from app.adapters.protocols import (
    DiagnosticInput,
    EgressPolicy,
    GitProvider,
    LLMProvider,
    RepoRef,
    SealedSecret,
    SecretProvider,
)
from app.core.context import AccessContext
from app.core.errors import ServiceError, forbidden, missing
from app.core.eval_policy import is_local_endpoint
from app.core.redaction import Redactor
from app.domains.audit import append
from app.domains.evaluations.egress import eval_runs_allow_external_llm
from app.domains.pipelines.runs import load_run, scoped
from app.domains.projects import load_project, require_git_binding, require_operator
from app.models import (
    Credential,
    DiagnosticReport,
    EvalRun,
    PipelineBlueprint,
    Workspace,
)
from app.models.base import new_id
from app.schemas.diagnostics import (
    DiagnosticFeedback,
    DiagnosticModelReadinessView,
    DiagnosticView,
    ErrorExplainRequest,
    ErrorExplainView,
    NewDiagnostic,
)
from app.schemas.governance import ModelSettings, Page

from .explain import check_model_readiness, explain_error_with_model

from .evidence import (
    collect_records,
    commit_subject,
    console_tail,
    peek_diagnostic_tier,
    resolve_diagnostic_route as resolve_diagnostic_route,
)


def _assert_eval_linked(
    db: Session, ctx: AccessContext, run_id: str, eval_id: str
) -> None:
    if (
        db.scalar(
            scoped(ctx, EvalRun).where(
                EvalRun.pipeline_run_id == run_id, EvalRun.id == eval_id
            )
        )
        is None
    ):
        raise missing()


def assert_run_egress_allowed(
    db: Session, ctx: AccessContext, run_id: str, eval_run_id: str | None = None
) -> None:
    run = load_run(db, ctx, run_id)
    if eval_run_id is not None:
        _assert_eval_linked(db, ctx, run_id, eval_run_id)
    blueprint = db.scalar(
        scoped(ctx, PipelineBlueprint).where(PipelineBlueprint.id == run.blueprint_id)
    )
    if blueprint is None:
        raise egress_denied()
    stages = blueprint.stage_config_json
    if isinstance(stages, dict):
        stages = stages.get("stages", stages)
    if isinstance(stages, dict):
        stages = [dict(config, key=key) for key, config in stages.items()]

    stage_ver_ids: list[str] = []
    for stage in stages:
        if stage["key"] == "eval" and stage.get("enabled", True):
            version_id = stage.get("parameters", stage).get("dataset_version_id")
            if version_id:
                stage_ver_ids.append(str(version_id))

    # UNION follows cache provenance across runs and terminates on cyclic references.
    # Share exact evaluation selection with evidence collection (F21) while preserving AC16.
    from .evidence import selected_eval_runs

    evals = select(
        EvalRun.id, EvalRun.dataset_version_id, EvalRun.cache_source_eval_run_id
    ).where(EvalRun.workspace_id == ctx.workspace_id)
    seeds = [key for key in (run.baseline_eval_run_id, eval_run_id) if key is not None]
    if eval_run_id is None:
        selected_ids = selected_eval_runs(db, ctx, run, None).with_only_columns(EvalRun.id)
        base_query = evals.where(
            or_(EvalRun.id.in_(selected_ids), EvalRun.id.in_(seeds))
            if seeds
            else EvalRun.id.in_(selected_ids)
        )
    else:
        # Preserve AC16: explicit eval_run_id still checks all linked run evaluations conservatively.
        base_query = evals.where(
            or_(EvalRun.pipeline_run_id == run_id, EvalRun.id.in_(seeds))
        )
    contributing = base_query.cte(recursive=True)
    contributing = contributing.union(
        evals.join(contributing, EvalRun.id == contributing.c.cache_source_eval_run_id)
    )
    contributing_ids = list(db.scalars(select(contributing.c.id)))
    if not eval_runs_allow_external_llm(
        db,
        ctx,
        project_id=run.project_id,
        eval_run_ids=contributing_ids,
        stage_version_ids=stage_ver_ids,
        check_approved_notes=True,
    ):
        raise egress_denied()


def load_model_settings(db: Session, ctx: AccessContext) -> ModelSettings:
    """Load and validate Workspace LLM model and diagnostic routing settings."""
    workspace = db.get(Workspace, ctx.workspace_id)
    try:
        return (
            ModelSettings.model_validate(workspace.model_settings_json or {})
            if workspace
            else ModelSettings()
        )
    except ValueError:
        raise unavailable() from None


def resolve_tier_profile_id(
    db: Session, ctx: AccessContext, tier: str
) -> str | None:
    """Resolve the configured Workspace profile ID for a FAST/DEEP routing tier."""
    routing = load_model_settings(db, ctx).diagnostic_routing
    if routing is None:
        return None
    return routing.deep_profile_id if tier == "DEEP" else routing.fast_profile_id


def is_local_model_profile(
    db: Session,
    ctx: AccessContext,
    profile_id: str | None,
    *,
    settings: ModelSettings | None = None,
) -> bool:
    """Return True iff the selected profile is marked local and targets a local endpoint.

    Never opens or decrypts credentials so egress denial fires before secret access.
    """
    if settings is None:
        try:
            settings = load_model_settings(db, ctx)
        except ServiceError:
            return False
    selected = settings.default_profile_id if profile_id is None else profile_id
    profile = settings.by_id.get(selected) if selected is not None else None
    return bool(
        profile is not None
        and profile.model.strip()
        and profile.is_local
        and is_local_endpoint(profile.endpoint)
    )


def resolve_profile_model_config(
    db: Session,
    ctx: AccessContext,
    profile_id: str | None,
    *,
    secrets: SecretProvider | None = None,
) -> tuple[str, ModelConfig]:
    """Resolve a Workspace profile using the injected SecretProvider for credentials."""
    settings = load_model_settings(db, ctx)
    selected = settings.default_profile_id if profile_id is None else profile_id
    profile = settings.by_id.get(selected) if selected is not None else None
    if profile is None or not profile.model.strip():
        raise unavailable()

    token = None
    identifier = str(profile.credential_id) if profile.credential_id else None
    if identifier:
        row = db.scalar(
            scoped(ctx, Credential).where(
                Credential.id == identifier,
                Credential.kind.in_(("model", "llm")),
            )
        )
        if row is None or secrets is None:
            raise unavailable()
        try:
            token = (
                secrets.open(
                    ctx, identifier, SealedSecret(row.ciphertext, row.key_version)
                )
                .get_secret_value()
                .decode("ascii")
            )
        except (InvalidTag, ValueError):
            raise unavailable() from None
        if not token or any(not 33 <= ord(char) <= 126 for char in token):
            raise unavailable()
    return profile.id, ModelConfig(
        profile.endpoint,
        profile.model,
        identifier,
        token,
        profile.protocol,
        profile.supports_json_mode,
        bool(profile.is_local),
        profile.vendor,
        profile.thinking_mode,
    )


def resolve_tier_model_config(
    db: Session,
    ctx: AccessContext,
    tier: str,
    *,
    secrets: SecretProvider | None = None,
) -> tuple[str, ModelConfig]:
    """Resolve the Workspace ModelConfig routed for a FAST/DEEP tier."""
    selected = resolve_tier_profile_id(db, ctx, tier)
    return resolve_profile_model_config(db, ctx, selected, secrets=secrets)


class Diagnostics:
    def __init__(
        self,
        db: Session,
        git: GitProvider,
        root: Path,
        secrets: SecretProvider,
        redactor: Callable[[AccessContext], Redactor],
        model: Callable[[ModelConfig, Redactor], LLMProvider],
    ):
        self.db = db
        self.git = git
        self.root = root
        self.secrets = secrets
        self.redactor = redactor
        self.model = model

    def list(
        self, ctx: AccessContext, run_id: str, page: int, page_size: int
    ) -> Page[DiagnosticView]:
        load_run(self.db, ctx, run_id)
        query = scoped(ctx, DiagnosticReport).where(
            DiagnosticReport.pipeline_run_id == run_id
        )
        total = self.db.scalar(select(func.count()).select_from(query.subquery())) or 0
        rows = self.db.scalars(
            query.order_by(
                DiagnosticReport.created_at.desc(), DiagnosticReport.id.desc()
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return Page(
            items=[DiagnosticView.model_validate(row) for row in rows],
            total=total,
            page=page,
            page_size=page_size,
        )

    def _prepare_model_settings(
        self, ctx: AccessContext, run, eval_id: str | None
    ) -> ModelSettings:
        workspace = self.db.get(Workspace, ctx.workspace_id)
        if workspace is None or not workspace.model_settings_json:
            raise unavailable()
        settings = load_model_settings(self.db, ctx)
        routing = settings.diagnostic_routing
        if routing is None:
            preliminary_profile_id = None
        elif routing.fast_profile_id == routing.deep_profile_id:
            preliminary_profile_id = routing.fast_profile_id
        else:
            preliminary_tier = peek_diagnostic_tier(self.db, ctx, run, eval_id)
            preliminary_profile_id = (
                routing.deep_profile_id
                if preliminary_tier == "DEEP"
                else routing.fast_profile_id
            )
        if not is_local_model_profile(
            self.db, ctx, preliminary_profile_id, settings=settings
        ):
            assert_run_egress_allowed(self.db, ctx, run.id, eval_id)
        return settings

    def _resolve_model_target(
        self,
        ctx: AccessContext,
        run,
        eval_id: str | None,
        settings: ModelSettings,
        tier: str,
    ) -> tuple[str, ModelConfig, RepoRef | None]:
        routing = settings.diagnostic_routing
        profile_id = (
            (routing.deep_profile_id if tier == "DEEP" else routing.fast_profile_id)
            if routing is not None
            else None
        )
        selected_profile_id, config = resolve_profile_model_config(
            self.db, ctx, profile_id, secrets=self.secrets
        )
        if not (config.is_local and is_local_endpoint(config.endpoint)):
            assert_run_egress_allowed(self.db, ctx, run.id, eval_id)
        repo = None
        if run.commit_sha and not run.source_snapshot_id:
            project = load_project(self.db, ctx, run.project_id)
            provider, url, _ = require_git_binding(project)
            repo = RepoRef(url, project.credential_id, provider=provider)
        return selected_profile_id, config, repo

    def create(
        self, ctx: AccessContext, run_id: str, data: NewDiagnostic
    ) -> DiagnosticView:
        require_operator(ctx)
        run = load_run(self.db, ctx, run_id)
        eval_id = str(data.eval_run_id) if data.eval_run_id else None
        if eval_id is not None:
            _assert_eval_linked(self.db, ctx, run_id, eval_id)

        settings = (
            self._prepare_model_settings(ctx, run, eval_id) if data.use_model else None
        )

        try:
            redactor = self.redactor(ctx)
        except (InvalidTag, ValueError):
            if data.use_model:
                raise unavailable() from None
            raise
        evidence = collect_records(self.db, ctx, run, eval_id, redactor)
        tier, reason = resolve_diagnostic_route(
            evidence.facts, use_model=data.use_model
        )

        selected_profile_id, config, repo = None, None, None
        branch, sha = run.branch, run.commit_sha
        if settings is not None:
            selected_profile_id, config, repo = self._resolve_model_target(
                ctx, run, eval_id, settings, tier
            )
        self.db.commit()

        tail = console_tail(self.root, ctx, run_id, redactor)
        suggestions = evidence.suggestions
        category: str | None = evidence.category
        confidence = None
        if config:
            excerpts = []
            if repo and sha:
                subject = commit_subject(ctx, self.git, repo, branch, sha, redactor)
                if subject:
                    excerpts.append(f"Git commit subject: {subject}")
            if tail:
                excerpts.append(f"Console log tail: {tail}")
            suggestions = self.model(config, redactor).diagnose(
                ctx,
                DiagnosticInput(evidence.facts, tuple(excerpts)),
                EgressPolicy("model", True),
            )
            if isinstance(suggestions, ModelSuggestions):
                category, confidence = (
                    suggestions.root_cause_category,
                    suggestions.confidence,
                )

        row = DiagnosticReport(
            id=new_id(),
            workspace_id=ctx.workspace_id,
            pipeline_run_id=run_id,
            eval_run_id=eval_id,
            facts_json={
                **evidence.facts,
                "untrusted_console_tail": tail,
                "routing_tier": tier,
                "selected_profile_id": selected_profile_id,
                "routing_reason": reason,
            },
            hypotheses_json=list(suggestions.hypotheses),
            root_cause_category=category,
            confidence=confidence,
            recommended_fixes_json=list(suggestions.recommended_fixes),
            suggested_cases_json=list(suggestions.suggested_cases),
        )
        self.db.add(row)
        return self._save(ctx, row, "POST /runs/{run_id}/diagnostics")

    def feedback(
        self, ctx: AccessContext, identifier: str, data: DiagnosticFeedback
    ) -> DiagnosticView:
        require_operator(ctx)
        if ctx.principal.machine:
            raise forbidden()
        row = self.db.scalar(
            scoped(ctx, DiagnosticReport).where(DiagnosticReport.id == identifier)
        )
        if row is None:
            raise missing()
        row.feedback_status = data.feedback_status
        if "feedback_note" in data.model_fields_set:
            row.feedback_note = (
                self.redactor(ctx).redact(data.feedback_note)
                if data.feedback_note
                else data.feedback_note
            )
        return self._save(ctx, row, "PATCH /diagnostics/{id}/feedback")

    def model_readiness(
        self, ctx: AccessContext, project_id: str | None = None
    ) -> DiagnosticModelReadinessView:
        settings = load_model_settings(self.db, ctx)
        return check_model_readiness(self.db, ctx, settings, project_id=project_id)

    def explain_error(
        self, ctx: AccessContext, data: ErrorExplainRequest
    ) -> ErrorExplainView:
        settings = load_model_settings(self.db, ctx)
        return explain_error_with_model(
            self.db,
            ctx,
            data,
            settings=settings,
            resolve_config=lambda pid: resolve_profile_model_config(
                self.db, ctx, pid, secrets=self.secrets
            ),
            secrets=self.secrets,
            redactor_fn=self.redactor,
            model_fn=self.model,
        )

    def _save(
        self, ctx: AccessContext, row: DiagnosticReport, operation: str
    ) -> DiagnosticView:
        append(self.db, ctx, operation, "diagnostic_report", row.id)
        self.db.flush()
        result = DiagnosticView.model_validate(row)
        self.db.commit()
        return result
