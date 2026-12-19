# Execution model

Developer edition design contract, Phase 0. A Pipeline Run binds a Pipeline Blueprint revision to a commit. A Release binds a qualified image digest and commit to one Deployment Environment. A successful build alone grants no delivery authority.

## Execution ownership

| Component | Owns |
| --- | --- |
| FastAPI Control Plane | Authenticate, resolve Access Context, validate configuration, inspect bounded manifest bytes through ProjectDetector, persist intents and state transitions, evaluate Quality Gate Policy, aggregate validated reports and serve redacted logs. The asyncio reconciler performs bounded adapter I/O outside database transactions. |
| Jenkins Controller | Accept parameterized jobs through CIEngine, maintain queue and build identity, schedule Stage Executions on inbound agents. Configure zero built-in executors. |
| Untrusted inbound agent (`untrusted-eval`) | Checkout (using ephemeral stage-scoped `GIT_ASKPASS` deleted before downstream stages when `Project.credential_id` is configured), lint, unit and integration tests, Agent Eval, and image builds without host Docker access. Publish scoped reports and immutable artifacts. No deployment authority. |
| Trusted inbound agent (`trusted-cd`) | Under the opt-in cd profile, execute approved platform-owned deployment, external `entry_service` HTTP/TCP health verification, and volume-preserving Rollback procedures against either `LOCAL_COMPOSE` (`MANAGED_IMAGE` or statically validated `REPO_COMPOSE`) or `REMOTE_SSH_COMPOSE` targets (`StrictHostKeyChecking=yes` against pinned `ssh_known_hosts`). |

## Pipeline Run transitions

Only the domain transition method may change `PipelineRun`. Each row enumerates all legal outgoing edges. Matching repeated observations are no-ops. Reject other commands and discard stale observations. Record the cause and expected `version_no` on each transition.

| From | Allowed destination and guard |
| --- | --- |
| CREATED | TRIGGERING when the durable dispatch claim is won. ABORTED on authorized cancellation before dispatch. |
| TRIGGERING | QUEUED on correlated Jenkins acceptance. FAILED on definitive rejection. ABORTED on confirmed cancellation. SYNC_ERROR on irrecoverable or unresolved identity after reconciliation. |
| QUEUED | RUNNING on correlated executable start. ABORTED on confirmed queue cancellation or skipped build. SYNC_ERROR on exhausted reconciliation. |
| RUNNING | GATE_EVALUATING on completed execution eligible for report evaluation, including evaluator failure. FAILED on ordinary execution failure. ABORTED on confirmed abort. SYNC_ERROR on irreconcilable execution evidence. |
| GATE_EVALUATING | SUCCEEDED when policy admits delivery. GATE_BLOCKED on FAIL, ERROR or a policy-protected WARNING. |
| GATE_BLOCKED | WAIVED only on an authorized human Gate Waiver for FAIL or a blocking WARNING. ERROR requires corrected evidence in a new Pipeline Run. |
| WAIVED | No outgoing edge. Downstream delivery may request a separate Release subject to approval and the Deployment Environment mutex. |
| SUCCEEDED, FAILED, ABORTED, SYNC_ERROR | No outgoing edges. Only SUCCEEDED in this group may request downstream delivery. |

Jenkins status alone cannot determine a Gate Decision. Persist the immutable Gate Decision and the gate transition together. PASS admits delivery. SKIPPED requires an explicitly inapplicable or disabled evaluation under policy (and protected environments reject SKIPPED unless explicitly configured; planned hardening in `v1.4-A`, [ADR-0012](../decisions/0012-protected-delivery-and-executable-provenance.md)). WARNING follows the recorded policy. Gate Waiver creation, audit and transition to WAIVED share a transaction. Preserve original verdict and rule results.

> **`v1.4-B` Control-Plane Extension (Implemented at `fb906b9`):** When low-confidence, high-variance, high-risk, or `UNKNOWN` required Judge outcomes trigger mandatory human review ([ADR-0008](../decisions/0008-two-level-judge-calibration-citations-and-uncertainty.md)), the run remains durably in `GATE_EVALUATING` across restarts without re-importing or re-dispatching, settling to `SUCCEEDED`/`GATE_BLOCKED` on adjudication or non-waivable `ERROR` on review timeout.

### Jenkins observations

Read the configured job's queue/build APIs through CIEngine. Match job identity and `client_run_token`. Queue state below describes an observation, not a Jenkins result enum. A later correlated build proves earlier admission and start where applicable. Apply intervening legal edges in order if polling missed them.

| Queue / Build API observation | Domain interpretation |
| --- | --- |
| queued, no executable yet | QUEUED. A blocked or waiting queue item stays QUEUED. A missing queue item triggers a build lookup. |
| executable with building=true | RUNNING. A null result while building is normal. |
| SUCCESS | GATE_EVALUATING. Read the required evidence before deciding delivery. |
| UNSTABLE | GATE_EVALUATING for evaluation findings. FAILED for an ordinary failed test or build requirement. Without attributable stage evidence, fail closed as FAILED. |
| FAILURE | FAILED for checkout, build or test failure. An identified evaluator crash goes to GATE_EVALUATING and produces blocking ERROR. |
| ABORTED | ABORTED on confirmed build abort. |
| NOT_BUILT | ABORTED with skipped-build reason. Do not synthesize a successful Stage Execution. |

A cancelled queue item without an executable maps to ABORTED. Unknown, incomplete or contradictory external status prompts reconciliation. Never infer cancellation from a timeout. See the [Jenkins Remote Access API](https://www.jenkins.io/doc/book/using/remote-access-api/).

## Dispatch, retry and restart

1. Authenticate and authorize the operation in its Workspace before returning even a replay. Require an Idempotency-Key on trigger, Release and Rollback. In one transaction, insert the unique `(workspace_id, operation, idempotency_key)`, canonical request digest, command target and newly generated unique `client_run_token`. Concurrent identical requests return the original resource and status. A different digest for the same key returns 409 Conflict.
2. Win a versioned dispatch claim and commit intent before external I/O. CIEngine passes the persisted token as a parameter to Jenkins `buildWithParameters`. The adapter records queue location and later build identity in short follow-up transactions. Rollback creates a distinct Release with its own command identity.
3. After a timeout, lost response or crash between dispatch and acknowledgement, search both the job's queue items and recent builds for the token. Cover the dispatch window, including queue-to-build handoff, and recheck after visibility delay. One match attaches the execution. Multiple distinct executions, gaps in retention or an unavailable API require operator reconciliation with the target held against further mutation.
4. A token correlates observations. Jenkins submission itself has no uniqueness guarantee. Re-dispatch with the same token only after definitive evidence the original request could never execute, and a fresh exclusive claim. An empty search alone cannot establish this. Keep ambiguous delivery commands pending investigation under the mutex. Exhausted Pipeline Run reconciliation records SYNC_ERROR with evidence and never authorizes delivery.

| Operation | Retry policy |
| --- | --- |
| Queue/build reads, existing artifact reads, read-only health probes, progressive log fetch | Bounded exponential backoff with jitter up to a configured deadline. Resume from the last committed cursor. |
| Submit build, deploy, Rollback, cancel | No automatic transport retry. Persist intent first, reconcile actual execution and target state, then apply the guarded command protocol. |

On startup and periodically, sweep non-terminal runs, pending dispatch claims, active Release operations and stale mutex owners by Workspace. Reconstruct a scoped machine Access Context. Poll external identities outside transactions. Treat callbacks as authenticated hints. In one transaction deduplicate by source, external execution and event ID (or stable event fingerprint), compare versions and advance only a legal transition. A later poll and callback for the same transition cause one state change.

Track log cursors per external build and Stage Execution stream, in source bytes. Fetch from the committed offset. Redact before storage or SSE, buffering incomplete patterns across chunks. Atomically append sanitized content and advance the raw byte offset through bytes safely consumed. Ignore overlapping bytes, refetch gaps and reconcile source truncation without rewinding a committed stream. A restart resumes at the same boundary.

## Release transitions and mutex

| From | Legal destinations and evidence |
| --- | --- |
| PENDING_APPROVAL | ACQUIRING_LOCK on human admin approval, or immediately when the environment policy permits automatic approval, for the eligible Pipeline Run and pinned image. FAILED on final rejection. |
| ACQUIRING_LOCK | DEPLOYING after winning the mutex. FAILED on conflicting owner (409 Conflict) or definitive preflight failure. |
| DEPLOYING | VERIFYING_HEALTH after confirmed deployment. FAILED on definitive failure before target mutation. VERIFYING_HEALTH also covers an identified target with a partial deployment requiring assessment. Ambiguous outcomes retain ownership during reconciliation. |
| VERIFYING_HEALTH | HEALTHY when required smoke and health checks pass. DEGRADED on confirmed unhealthy state or verification deadline with known deployment identity. |
| HEALTHY, DEGRADED | ROLLING_BACK after authorized Rollback obtains or retains the mutex and confirms that this Release is still current. DEGRADED may enter FAILED when recovery is definitively unavailable. |
| ROLLING_BACK | ROLLED_BACK after verifying the last known healthy image and target health. FAILED on definitive Rollback or recovery verification failure. |
| ROLLED_BACK, FAILED | Terminal. Record actual target evidence and recovery needs. |

Reject a busy target even when human approval would be required. At dispatch, a Rollback uses a new Release linked by `rollback_of_release_id` to the affected Release and `rollback_target_release_id` to the healthy image source. In one transaction acquire or transfer the mutex to the new Release, advance it to DEPLOYING and mark the affected Release ROLLING_BACK. The new Release follows DEPLOYING → VERIFYING_HEALTH. Verified restoration atomically marks the new Release HEALTHY, advances `current_healthy_release_id` and marks the affected Release ROLLED_BACK. Record definitive recovery failure as FAILED on both. Apply the same protocol to automatic Rollback. A failed recovery verification settles the new Release through DEGRADED → FAILED.

A Deployment Environment is unique on `(workspace_id, project_id, environment)`. Acquire by compare-and-swap (CAS) on that row's observed `version_no` and unowned state. Set `locked_by_release_id`, `locked_until` and increment `version_no` atomically with the Release transition. A competing deployment or Rollback receives 409 Conflict before any external mutation. Set a 60-second lease and renew every 20 seconds. Renew or clear only with matching owner and current version. Reacquire for a later Rollback after a healthy Release has relinquished ownership.

Expiry initiates investigation. Check queue/build token, live target digest and active workers, then fence or confirm termination of the old execution before CAS-clearing the expired owner. If quiescence cannot be proved, keep the target unavailable. Check ownership before each mutation. Release the mutex after settled health or recovery outcome and confirmed cessation of side effects. Rollback changes the image within the same scoped Compose namespace and reuses the Deployment Environment's persistent volumes. Preserve volumes even when recovery fails.

---

## Planned `v1.5` local development runtime lifecycle (`DevelopmentRuntime`, [ADR-0013](../decisions/0013-local-dev-workspace-runtime-boundary.md))

Local development runtimes are strictly distinct from `PipelineRun` and `Release` and grant zero delivery authority.

```mermaid
stateDiagram-v2
  [*] --> STARTING
  STARTING --> RUNNING
  STARTING --> FAILED
  STARTING --> UNKNOWN
  RUNNING --> STOPPING
  RUNNING --> EXITED
  RUNNING --> UNKNOWN
  STOPPING --> STOPPED
  STOPPING --> UNKNOWN
  UNKNOWN --> RUNNING
  UNKNOWN --> EXITED
  UNKNOWN --> STOPPED
  FAILED --> [*]
  STOPPED --> [*]
  EXITED --> [*]
```

- **Separate Health State:** Track health independently as `UNKNOWN`, `HEALTHY`, or `UNHEALTHY` (a `RUNNING` process may be `UNHEALTHY`).
- **Command & Lease Invariants:** Persist command intent, `Idempotency-Key`, `AuditEntry`, `client_run_token`, and physical host-scoped `PortLease` `(host_id, bind_address, port, protocol)` before signaling the companion. A restart creates a new `DevelopmentRuntime` attempt only after the prior owned instance reaches `STOPPED` or `EXITED`.
- **Ownership & Reconciliation:** Bind each runtime to `(host_id, client_run_token, pid, process_start_time, os_group_handle)`. Never kill unrelated processes on port conflict; never hold the global `app/reconciliation.py` lock while awaiting a disconnected companion; resolve ambiguous outcomes via `client_run_token` lookup before clearing leases.

## Planned `v1.6–v1.7` bounded agent workflow execution contract ([ADR-0016](../decisions/0016-agent-workflow-architecture-and-roadmap-realignment.md))

```mermaid
flowchart TD
  A["Pre-Execution: Test Agent (Playbooks + Knowledge + History)\nprepares EvaluationCandidates"] --> B{"New / modified generated asset?"}
  B -->|Yes| C["Mandatory human approval bound to content_sha256\n(evaluations/datasets.py:publish)"]
  B -->|Existing approved DatasetVersion| D["Freeze immutable Evaluation Plan\n(commit, blueprint, dataset, Playbook/knowledge digests, policy)"]
  C --> D
  D --> E["Isolated execution\n(Jenkins CI/Eval · v1.6-B Dedicated Linux Verifier Worker handoff)"]
  E --> F["Validate evidence, completion/expiry & deterministic metrics"]
  F --> G{"Semantic Judge required?"}
  G -->|No| I["Deterministic 5-state GateEngine"]
  G -->|Yes| H["Single-pass semantic assessment\n(preserves configured trials & distinct metrics)"]
  H --> I
  I --> J{"Durable GateHumanReview required?"}
  J -->|Yes| K["Pause in GATE_EVALUATING -> Adjudicate / Timeout"]
  K --> L["Persist immutable GateDecision"]
  J -->|No| L
  L --> M{"Downstream Diagnostics & eligible failure +\nRepair opted-in + 1-attempt budget free?"}
  M -->|No| N["Terminal"]
  M -->|Yes| O["One RemediationProposal -> New REMEDIATION PipelineRun\n(cannot alter frozen datasets, Playbooks, rubrics, or gates)"]
  O --> P["Isolated re-test & necessary assessment -> VERIFIED_PASS / VERIFIED_BLOCKED / FAILED"]
  P --> Q["Terminal (Human disposition only)"]
```

- **Zero Backward Repair Edge on `PipelineRun`:** `pipelines/state_machine.py` remains untouched; automated repair always links a new `RemediationProposal` and separate `trigger_type="REMEDIATION"` child `PipelineRun`, preserving the original failed/blocked run and its `GateDecision` immutably.
- **Async Verifier Worker Completion & Expiry (`v1.6-B`):** When `PLATFORM_ATTESTED` execution dispatches to the Dedicated Linux Verifier Worker, `pipelines/reconciler` must honor an explicit verifier completion/expiry deadline before falling through to missing-report `ERROR` so in-flight protected verification is never misclassified as missing evidence.
- **Single-Pass Semantic Assessment (Enforced From First Semantic Workflow):** Bound to `(execution_id, case_key, observation_id, rubric_sha256, judge_fingerprint, evidence_digest, knowledge_snapshot_refs)`. Deterministic policy replay reuses persisted judgments without re-calling LLMs. Broader causal failure attribution stays downstream in `diagnostics` and never feeds back into the same Judge scoring pass. Multi-Judge debates, repeated re-judging of identical evidence, and multi-iteration repair loops are forbidden.
- **Durable Single-Repair Budget (`v1.7`):** Keyed by `(workspace_id, source_pipeline_run_id)` with a unique constraint so restarts, retries, or distinct idempotency keys cannot authorize a second automated repair attempt. Missing-report/evaluator/calibration `ERROR` runs and pending `UNKNOWN` reviews are ineligible for automated repair.
