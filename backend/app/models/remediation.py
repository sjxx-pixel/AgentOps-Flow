from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, OwnedRow, UTCDateTime, Versioned, constraint_name


class RemediationProposal(Versioned, OwnedRow, Base):
    __tablename__ = "remediation_proposals"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id", "id", name="uq_remediation_proposals_workspace_id_id"
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "project_id",
            "proposal_branch",
            name="uq_remediation_proposals_branch",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "verification_run_id",
            name="uq_remediation_proposals_verification_run",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "preparation_token",
            name="uq_remediation_proposals_preparation_token",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_remediation_proposals_workspace_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name="fk_remediation_proposals_project_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name="fk_remediation_proposals_source_run_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "diagnostic_report_id"],
            ["diagnostic_reports.workspace_id", "diagnostic_reports.id"],
            name="fk_remediation_proposals_diagnostic_report_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "verification_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name="fk_remediation_proposals_verification_run_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "requested_by"],
            ["users.workspace_id", "users.id"],
            name="fk_remediation_proposals_requested_by",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "approved_by"],
            ["users.workspace_id", "users.id"],
            name="fk_remediation_proposals_approved_by",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "replay_policy_id"],
            ["quality_gate_policies.workspace_id", "quality_gate_policies.id"],
            name="fk_remediation_proposals_replay_policy_id",
        ),
        sa.CheckConstraint("version_no >= 1", name="ck_remediation_proposals_version"),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'PROPOSED', 'VERIFYING', 'VERIFIED_PASS', "
            "'VERIFIED_BLOCKED', 'APPROVED', 'REJECTED', 'FAILED', 'CANCELLED')",
            name="ck_remediation_proposals_status",
        ),
        sa.CheckConstraint(
            "routing_tier IN ('FAST', 'DEEP')", name="ck_remediation_proposals_tier"
        ),
        sa.CheckConstraint(
            "verification_mode IN ('REGRESSION_REPLAY', 'CURRENT_POLICY_VERIFICATION', 'DUAL_MODE')",
            name="ck_remediation_proposals_verification_mode",
        ),
        sa.CheckConstraint(
            "(status = 'APPROVED' AND approved_by IS NOT NULL AND approved_at IS NOT NULL) "
            "OR (status <> 'APPROVED' AND approved_by IS NULL AND approved_at IS NULL)",
            name="ck_remediation_proposals_approval",
        ),
        sa.CheckConstraint(
            "status NOT IN ('PROPOSED', 'VERIFYING', 'VERIFIED_PASS', 'VERIFIED_BLOCKED', 'APPROVED') "
            "OR (patch_unified_diff IS NOT NULL AND patch_sha256 IS NOT NULL "
            "AND touched_files_json IS NOT NULL)",
            name="ck_remediation_proposals_patch",
        ),
        sa.CheckConstraint(
            "status NOT IN ('VERIFIED_PASS', 'VERIFIED_BLOCKED') "
            "OR (verification_run_id IS NOT NULL AND candidate_commit_sha IS NOT NULL)",
            name="ck_remediation_proposals_verification",
        ),
        sa.Index(
            "ix_remediation_proposals_source",
            "workspace_id",
            "source_run_id",
            "created_at",
            "id",
        ),
        sa.Index(
            "ix_remediation_proposals_status",
            "workspace_id",
            "status",
            "created_at",
            "id",
        ),
        sa.Index(
            "ix_remediation_proposals_project",
            "workspace_id",
            "project_id",
            "created_at",
            "id",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    source_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    diagnostic_report_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    requested_by: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    status: Mapped[str] = mapped_column(sa.String(24), nullable=False, default="DRAFT")
    routing_tier: Mapped[str] = mapped_column(sa.String(8), nullable=False)
    model_profile_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    model_config_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    target_branch: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    proposal_branch: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    base_commit_sha: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    source_paths_json: Mapped[list[str]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    patch_unified_diff: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    patch_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    touched_files_json: Mapped[list[str] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    summary: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    generation_started_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    preparation_token: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    candidate_commit_sha: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    verification_run_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    review_only: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.false()
    )
    approved_by: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(sa.String(80), nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    verification_mode: Mapped[str] = mapped_column(
        sa.String(32),
        nullable=False,
        default="DUAL_MODE",
        server_default="DUAL_MODE",
    )
    replay_policy_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    replay_summary_json: Mapped[dict | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    allowed_source_roots_json: Mapped[list[str] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    failure_details_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )


class RemediationAttempt(OwnedRow, Base):
    """Durable single-repair attempt ledger enforcing unique (workspace_id, source_pipeline_run_id)."""

    __tablename__ = "remediation_attempts"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_remediation_attempts_workspace_id_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "source_pipeline_run_id",
            name=constraint_name("uq_remediation_attempts_ws_source_run"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "proposal_id",
            name=constraint_name("uq_remediation_attempts_ws_proposal"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_remediation_attempts_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_remediation_attempts_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_remediation_attempts_source_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "proposal_id"],
            ["remediation_proposals.workspace_id", "remediation_proposals.id"],
            name=constraint_name("fk_remediation_attempts_proposal_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "requested_by"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_remediation_attempts_requested_by"),
        ),
        sa.CheckConstraint(
            "attempt_status IN ('CLAIMED', 'COMPLETED', 'FAILED', 'CANCELLED')",
            name=constraint_name("ck_remediation_attempts_status"),
        ),
        sa.Index(
            constraint_name("ix_remediation_attempts_project"),
            "workspace_id",
            "project_id",
            "created_at",
            "id",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    source_pipeline_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    proposal_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    requested_by: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    attempt_status: Mapped[str] = mapped_column(
        sa.String(24), nullable=False, default="CLAIMED", server_default="CLAIMED"
    )
