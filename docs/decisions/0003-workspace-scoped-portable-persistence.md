# ADR 0003 — Workspace ownership and portable persistence from day one

**Accepted at Phase 0 for Developer v1.**

Introducing ownership after local records exist would require guessing which Workspace owns historical Credentials, Releases and Audit Entries. Require a non-null `workspace_id` foreign key on each core resource, a composite lookup index on `(workspace_id, id)` or `(workspace_id, slug)`, and Workspace-consistent relationships. Every domain operation takes Access Context and scopes queries by Workspace first.

Use SQLAlchemy 2.x with `String(36)` IDs, UTC `DateTime(timezone=True)`, `Numeric(12, 6)` for scores, costs and thresholds, standard `JSON` and explicitly named constraints. Use Alembic with `render_as_batch=True`. Bind `version_no` as `version_id_col` on Project, Pipeline Blueprint, Pipeline Run, Deployment Environment and Release.

SQLite-specific domain SQL or floating-point thresholds would make a PostgreSQL move change query or gate semantics. Last-write-wins updates can erase a competing transition. Use optimistic concurrency and short transactions on either side of external I/O. This requires explicit conflict handling and reconciliation. Verify stale writes fail, cross-Workspace references fail and decimal and UTC values round-trip across supported engines.
