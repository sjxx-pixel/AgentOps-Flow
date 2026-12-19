# ADR 0012 — Protected delivery admission and executable provenance

**Status:** Accepted and audited for `v1.4-A` Control Plane security hardening (`0e2d7d8`, `AC46–AC53`); `v1.4-B` partial `sut_artifact_sha256` binding implemented at `fb906b9`, with end-to-end build-once-evaluate-same-identity executable provenance consolidated under **`v1.6-B` (`P11-C`)** per [ADR 0016](0016-agent-workflow-architecture-and-roadmap-realignment.md).
**Extends:** [ADR 0004](0004-deterministic-five-state-quality-gate.md), [ADR 0006](0006-repo-compose-ssh-delivery-and-webhooks.md).

## Context

Post-`v1.3` source auditing verified critical gaps between AgentOpsFlow's documented delivery contract (`AC04`, `ADR-0006`) and actual runtime enforcement:
- `EXISTING` repository-supplied Jenkinsfiles were not rejected by `recheck_delivery_gate()` or webhook execution guards.
- Enabled empty `QualityGatePolicy` rules evaluated to `PASS`, and `SKIPPED` gates were unconditionally permitted for release creation.
- OCI manifest verification (`provenance.py`) accepted JSON `org.opencontainers.image.digest` annotations even when raw manifest bytes did not match the requested SHA-256 digest.
- Automatic deployment and delayed release dispatch read mutable current `Project`/`DeploymentEnvironment` settings instead of checking an immutable authorization snapshot; `REPO_COMPOSE` allowed rebuild drift between evaluation and deployment.

## Decision

1. **Shared Execution Authority Guard (`v1.4-A`)**:
   - Centralize execution-authority validation across manual trigger, retry, webhook, scheduled dispatch, auto-deployment, release creation, approval, and dispatch.
   - Reject `EXISTING` repository Jenkinsfile runs from authorizing any protected `Release` or protected `Baseline`.
   - Reject enabled empty rules on protected `QualityGatePolicy` revisions and disallow `SKIPPED` gates on protected environments unless explicitly permitted (`allow_skipped_gate=true` and `require_evaluation=false`).
2. **Byte-Exact Manifest & Immutable Authorization Snapshots (`v1.4-A`)**:
   - Require exact SHA-256 byte equality between downloaded OCI manifest bytes and the pinned digest (annotations may confirm metadata, never substitute for content hash). Ensure stored Artifact hash, bytes, and `storage_key` are identical.
   - Freeze an immutable `authorization_snapshot_sha256` & `environment_config_sha256` on `Release` creation/approval and re-verify full delivery gate eligibility and snapshot equality immediately before `DeploymentProvider.start()` dispatch.
   - Enforce canonical request-digest comparison on webhook idempotency replays and bind `PipelineRun` to its dispatched controller identity while separating deterministic permanent report errors (`ReportTooLarge`/malformed) from transient `CIUnavailable` retries.
3. **Evaluated Executable Binding (`v1.6-B / P11-C`, Consolidated from `v1.4-B` Stage 1)**:
   - Bind `sut_artifact_sha256` across protected `EvalRun` and `Release` under a demonstrable **build-once, evaluate-by-immutable-identity, release-the-same-identity** contract (resolving the current `declarative_Jenkinsfile.j2` `eval -> build_image` ordering and `image.oci` vs `aof-image-manifest.json` handoff gap, and requiring locked executable evidence beyond recipe-only hashes for protected `REPO_COMPOSE`) so post-evaluation image or dependency rebuild drift blocks protected delivery even when `commit_sha` is unchanged. Keep ordinary verified `REPO_COMPOSE` delivery unaffected.

## Consequences

- Closes `P0-02..P0-05` and `U01–U08` immediately in `v1.4-A` without breaking valid `v1.0–v1.3` workflows or requiring new containers.
