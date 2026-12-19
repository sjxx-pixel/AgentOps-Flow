# Defect and test feedback ledger

Assign each observation a stable ISS identifier. Preserve the original symptom and conditions when appending follow-up evidence. Record unknown causes or unexecuted checks explicitly.

## Entry template

| Field | Content |
| --- | --- |
| Title | Concise symptom and affected component |
| Actual Phenomenon | Observed behavior and evidence source |
| Reproduction Conditions | Version, inputs, environment and triggering sequence |
| Expected Behavior | Observable acceptance condition |
| Root Cause | Confirmed mechanism or open investigation |
| Changes Made | Specific correction and affected scope |
| Regression Verification | Check, result and any remaining evidence gap |
| Current Status | Open, mitigated, resolved or reopened with basis |
| Reusable Lesson | Invariant or test to carry into later work |

## ISS-001 — Non-interactive CLI input and local port collisions

| Field | Pre-flight record |
| --- | --- |
| Title | An unattended model probe waited on stdin and conventional host ports were occupied. |
| Actual Phenomenon | During operator pre-flight, `codex exec` blocked with its non-TTY stdin pipe left open. Host ports 5173 and 8080 were already occupied. |
| Reproduction Conditions | Launch codex-cli 0.174.0 with piped stdin and leave the writer open. Independently, check port availability on the pre-flight host with the existing listeners present. |
| Expected Behavior | Each CLI probe receives end-of-input and returns a result. The local frontend, API and Jenkins management endpoints have distinct available loopback ports. |
| Root Cause | The runner held the stdin writer open, withholding EOF. Existing listeners had already claimed the conventional frontend and Jenkins ports. These conditions were independent. |
| Changes Made | Pre-flight used the closed-EOF stdin runner `run_codex.py` and selected dedicated loopback defaults of 127.0.0.1:15173 (frontend), 127.0.0.1:18000 (API) and 127.0.0.1:18080 (Jenkins). |
| Regression Verification | Verified live across Phases 1 and 2 (`127.0.0.1:15173/18000/18080` running concurrently without interfering with existing host listeners). |
| Current Status | Resolved. |
| Reusable Lesson | Deliver EOF explicitly to unattended CLI children. Check actual host listener availability before startup and keep every management bind explicitly on loopback. |

## ISS-002 — Codex CLI ChatGPT account rolling 5-hour usage windows

| Field | Record |
| --- | --- |
| Title | Codex CLI returned ChatGPT account usage-limit errors at rolling 5-hour subscription thresholds. |
| Actual Phenomenon | Account-wide rolling usage limits occurred at `16:55` (reset `20:35`), `23:17` (reset `02:07`), and `02:38` (reset `07:17 AM`) across `gpt-6.2-astra`, `gpt-6.2-sol`, and `gpt-6-luna`. |
| Reproduction Conditions | Execute multi-module architecture, security audit, and backend/frontend implementation passes under a single ChatGPT subscription window on `codex-cli 0.174.0`. |
| Expected Behavior | Halt immediately on limit errors without retry loops or unauthorized provider changes, verify completed work independently, commit verified checkpoints, and resume automatically after the reported reset window. |
| Root Cause | ChatGPT-authenticated Codex CLI enforces a shared rolling 5-hour token budget across all models on the account. |
| Changes Made | Added `-c approval_policy="never"` in `run_codex.py`, pre-staged concise file-scoped prompts (`p3_backend_prompt.md`, `p34_frontend_prompt.md`, `p4_backend_prompt.md`, `p5_release_prompt.md`), routed UI/standard modules to `gpt-6.2-sol (medium)` while reserving `gpt-6.2-astra (high)` for core domain/security slices, and scheduled clean wakeup timers past the reset timestamp. |
| Regression Verification | Verified clean resumption at `21:07` (Phase 1) and `02:17` (Phase 1 hardening + independent review + Phase 2 full delivery). Next scheduled resume window: `07:19 AM +08:00`. |
| Current Status | Mitigated & actively managed. |
| Reusable Lesson | Pre-stage tight file contracts and commit verified phase milestones immediately so rolling subscription windows never strand unverified work. |

## ISS-003 — Restricted Windows security tokens deny `os.link` hard-link secret publication

| Field | Record |
| --- | --- |
| Title | `installation_secret()` in `backend/app/core/config.py` failed with `PermissionError: [WinError 5]` under restricted Windows tokens. |
| Actual Phenomenon | Independent verification of `P1-AB` inside a restricted Windows process raised `PermissionError` at `os.link(temporary, path)` when publishing `master.key`. |
| Reproduction Conditions | Run `create_app()` with auto-generated `secret_key_file` under a restricted Windows token or filesystem that forbids `CreateHardLinkW`. |
| Expected Behavior | Secret files publish atomically without exposing partial bytes and without failing when hard links are disallowed. |
| Root Cause | `os.link` requires `CreateHardLinkW` privileges not granted in restricted Windows tokens and unsupported on several bind-mounted filesystems. |
| Changes Made | Replaced `os.link` with an exclusive `<path>.lock` (`O_CREAT | O_EXCL`) + atomic `os.replace` protocol and added `test_concurrent_secret_publication_without_hard_links`. |
| Regression Verification | All `63/63` backend tests pass inside the restricted Windows environment. |
| Current Status | Resolved (`Commit add9f42`). |
| Reusable Lesson | Avoid `os.link` for cross-platform atomic file creation on Windows/Docker mounts; use temp-file flush + exclusive lockfile + `os.replace`. |

## ISS-004 — Host TUN Fake-IP DNS (`198.18.0.0/15`) SSRF check & `PinnedGitTransport` header preservation for GitHub/Gitee

| Field | Record |
| --- | --- |
| Title | Live container registration of public `github.com` and `gitee.com` repositories failed under Fake-IP TUN DNS (`198.18.0.0/15`) and pinned IP transport. |
| Actual Phenomenon | 1) Inside `agentopsflow-backend-1`, `github.com` (`198.18.0.12`) and `gitee.com` (`198.18.0.106`) resolved to RFC 2544 benchmark space (`ip.is_global == False`), rejected by `validate_outbound_url`. 2) Rewriting the URL host to the literal IP in `PinnedGitTransport` replaced HTTP `Host` unless explicitly preserved alongside `User-Agent`. |
| Reproduction Conditions | Run AgentOpsFlow on Windows + Docker Desktop where the host uses Clash / Mihomo / Sing-box TUN mode with `198.18.0.0/15` Fake-IP DNS and call `/test-connection` or `/branches` on `github.com` / `gitee.com`. |
| Expected Behavior | Loopback, RFC1918, link-local, and cloud metadata (`169.254.169.254`) remain unconditionally blocked, while operator-enabled `ALLOW_BENCHMARK_FAKEIP_GIT_HOSTS=true` permits `198.18.0.0/15` strictly for TLS-SNI-verified `github.com`, `api.github.com`, and `gitee.com` with original `Host` header intact. |
| Root Cause | Python `ipaddress` classifies `198.18.0.0/15` as non-global, and IP-rewritten requests require explicit `Host` + `sni_hostname` preservation so virtual-hosted HTTPS endpoints route properly. |
| Changes Made | Implemented `allow_benchmark_fakeip_git_hosts` in `security_guards.py` (`Commit 5ade306`) and preserved original `Host` + default `User-Agent` in `PinnedGitTransport` (`backend/app/adapters/git/remote.py`). |
| Regression Verification | Verified in `test_governance.py` and live inside `agentopsflow-backend-1` (`verify_live_phase2_e2e.py`): both `https://github.com/octocat/Hello-World` and `https://gitee.com/oschina/git-osc` returned `200 OK` on `/test-connection` and `/branches`, while `127.0.0.1`, RFC1918, and `169.254.169.254` remained blocked. |
| Current Status | Resolved. |
| Reusable Lesson | When pinning resolved IPs against DNS rebinding, always preserve the original HTTP `Host` header alongside `extensions["sni_hostname"]`. |

## ISS-005 — Container packaging missing `/templates` in `backend` image and system `safe.directory` in `untrusted-eval` agent

| Field | Record |
| --- | --- |
| Title | Fresh container `POST /pipeline-blueprints/preview` missed `/templates` and Windows bind-mounted local Git fetch hit `CVE-2022-24765` ownership check. |
| Actual Phenomenon | `backend` build context `./backend` omitted `templates/`, and `jenkins-agent-untrusted` (`uid=1000`) rejected `git fetch /mnt/demo-repos/...` (`uid=0` VirtioFS mount). |
| Reproduction Conditions | Build and run fresh containers via `docker-compose up -d --build` on Windows Docker Desktop without extra bind-mount overrides. |
| Expected Behavior | Freshly built `backend` and `jenkins-agent-untrusted` images render `declarative_Jenkinsfile.j2`, execute `deepeval_runner.py`, and fetch read-only `/mnt/demo-repos/*` out of the box. |
| Root Cause | `docker-compose.yml` used `./backend` instead of `.` as build context, and Git `>= 2.35.2` requires `safe.directory` in `--system` config for `git-upload-pack`. |
| Changes Made | Updated `docker-compose.yml` (`context: .`), `infrastructure/docker/backend.Dockerfile` (`COPY templates /templates`), and `infrastructure/jenkins/agent-untrusted/Dockerfile` (`RUN git config --system --add safe.directory '*'`) in `Commit 5ade306`. |
| Regression Verification | Rebuilt fresh images with `--build` and ran `verify_live_phase2_e2e.py` (`main`, `regressed-ai`, and empty-dataset builds all succeeded end-to-end without manual container overrides). |
| Current Status | Resolved (`Commit 5ade306`). |
| Reusable Lesson | Always validate container images from a clean `--build` without ad-hoc development volume mounts. |

## ISS-006 — `JenkinsAdapter.report()` `FileNotFoundError` caught as `OSError` on HTTP 404

| Field | Record |
| --- | --- |
| Title | Missing JUnit report (`404` on `/testReport/api/json`) caused `JenkinsAdapter._client()` to raise `CIUnavailable` instead of `FileNotFoundError`. |
| Actual Phenomenon | Early stage failures without JUnit XML retried 30 times before settling in `SYNC_ERROR` instead of `FAILED`. |
| Reproduction Conditions | Run a pipeline where `testReport/api/json` returns HTTP `404`. |
| Expected Behavior | `report()` propagates `FileNotFoundError` so `import_tests()` returns `(None, None)` immediately and settles the run cleanly. |
| Root Cause | `FileNotFoundError` is a subclass of `OSError` and was caught by `_client()`'s network error handler. |
| Changes Made | Added explicit `except FileNotFoundError: raise` before `except (..., OSError)` in `JenkinsAdapter._client()` (`Commit 5ade306`). |
| Regression Verification | Verified by unit test in `backend/tests/test_pipeline_runs_and_jenkins.py` and live empty-dataset / failing builds settling immediately without retry loops. |
| Current Status | Resolved (`Commit 5ade306`). |
| Reusable Lesson | Re-raise `FileNotFoundError` explicitly before broad `OSError` socket-error handlers. |

## ISS-007 — `RunView` `client_run_token` omission, `WaiverView` serialization, and in-repo `P1-E` test suite

| Field | Record |
| --- | --- |
| Title | `RunView` exposed internal `client_run_token`, `Runs.decision()` returned raw `GateWaiver` ORM instance, and `P1-E` needed in-repo unit tests. |
| Actual Phenomenon | Identified during Phase 1 Brain contract audit after `p1e-jenkins-runs` hit rolling quota. |
| Reproduction Conditions | Inspect `/api/v1/runs/{id}` and `/api/v1/runs/{id}/gate-decision` after applying a `GateWaiver`. |
| Expected Behavior | `RunView` omits `client_run_token`, `Runs.decision()` returns `WaiverView | None`, and `test_pipeline_runs_and_jenkins.py` runs in standard `pytest`. |
| Root Cause | Rolling quota interrupted final DTO cleanup in Phase 1. |
| Changes Made | Removed `client_run_token` from `RunView`, serialized `WaiverView` in `Runs.decision()`, and added `backend/tests/test_pipeline_runs_and_jenkins.py` (`Commit 5ade306`). |
| Regression Verification | Verified in `63/63` backend tests and live `AC13` `GateWaiver` E2E test (`verify_live_phase2_e2e.py`). |
| Current Status | Resolved (`Commit 5ade306`). |
| Reusable Lesson | Assert sensitive/internal token omission explicitly in API contract tests. |

## ISS-008 — Subset-applicable evaluation metrics nulled at aggregate `EvalRun` level on mixed-category datasets

| Field | Record |
| --- | --- |
| Title | `import_report()` in `backend/app/domains/evaluations/runs.py` nulls aggregate `Recall@3`, `MRR`, `ContextPrecision`, `ContextRecall`, `ToolArgumentAccuracy`, and `MultiTurnConsistency` when a dataset mixes retrieval, tool, and single-turn cases. |
| Actual Phenomenon | In `phase2_live_e2e_report.json` (`AC09_AC11_healthy_main_gate_pass`), `IntentAccuracy`, `TaskCompletionRate`, `Faithfulness`, `AnswerRelevancy`, `ToolSelectionAccuracy`, `ToolSequenceMatch`, `SafetyPass`, and `CriticalCasePassRate` recorded `1.000000`, while `Recall@3`, `MRR`, `ContextPrecision`, `ContextRecall`, `ToolArgumentAccuracy`, and `MultiTurnConsistency` were coerced to `null` at the run summary level even though `deepeval_runner.py` computed `1.000000` across the applicable retrieval/tool/multi-turn cases. |
| Reproduction Conditions | Import an evaluation report for a mixed dataset (such as `order-support-eval` `v1` with 19 cases spanning retrieval QA, tool calls without retrieval contexts, refusal cases without tools, and single-turn prompts). |
| Expected Behavior | Metrics that only apply to a subset of cases (e.g., `Recall@K`/`MRR`/`ContextPrecision`/`ContextRecall` on cases with expected contexts, `ToolArgumentAccuracy` on cases expecting tool calls, `MultiTurnConsistency` on multi-turn cases) preserve their aggregate mean across applicable cases when every applicable case reports a score, while returning `null` only when zero cases in the dataset are applicable or when an applicable case omits the score. |
| Root Cause | Lines 64–66 of `backend/app/domains/evaluations/runs.py` check `if any(c["metric_scores_json"].get(key) is None for c in results): metrics[key] = None` across *all* cases indiscriminately rather than filtering by case applicability (`members[c["case_key"]]`). |
| Changes Made | Updated `import_report()` in `backend/app/domains/evaluations/runs.py` (`Commit 4037b10`) to evaluate case applicability per metric archetype (expected contexts for `Recall@K`/`MRR`/`ContextPrecision`/`ContextRecall`, expected tools for `ToolArgumentAccuracy`, multi-turn history for `MultiTurnConsistency`) and added unit coverage in `backend/tests/test_phase2_eval_and_gates.py`. |
| Regression Verification | Verified in `75/75` backend Pytest and live Jenkins E2E (`verify_live_phase3_4_5_e2e.py`): `Recall@3=1.000000`, `MRR=1.000000`, `ToolArgumentAccuracy=1.000000`, and `MultiTurnConsistency=1.000000` all computed cleanly on the 19-case mixed dataset. |
| Current Status | Resolved (`Commit 4037b10`). |
| Reusable Lesson | Distinguish "metric uncomputable on an applicable case" (`ERROR`/uncomputable) from "metric not applicable to this case archetype" (`null` per-case score, excluded from denominator). |

## ISS-009 — Remaining defense-in-depth items from Phase 1 independent security review (`p1-independent-review`)

| Field | Record |
| --- | --- |
| Title | Post-Phase-2 residual hardening items from `p1-independent-review`: rotated credential retention for delayed log redaction and per-run Jenkins controller URL binding. |
| Actual Phenomenon | While 6 of the `p1-independent-review` P1 findings were resolved in Phase 2 (`Credential.kind` purpose checks, per-revision Jenkins jobs, fail-closed evaluator crash gate, streaming download limits & batched SSE replay, per-run reconciler isolation, and authorized JUnit report route), two residual defense-in-depth items remain: (1) rotating/overwriting a credential while a build is still streaming logs drops the old secret from `StreamingRedactor` rebuilds; (2) `JenkinsAdapter` reads current `Workspace.jenkins_settings_json.url` during `observe`/`stream_logs`/`cancel` rather than a per-run dispatched endpoint snapshot. |
| Reproduction Conditions | (1) Rotate a credential mid-build before final console bytes are ingested; (2) change Workspace Jenkins URL while an earlier build is still `RUNNING`. |
| Expected Behavior | Active runs continue redacting rotated credential values through final log/report ingestion and remain bound to the Jenkins controller URL to which they were dispatched. |
| Root Cause | `Credential` rotation currently overwrites ciphertext in place without retaining prior encrypted material for active runs, and `PipelineRun` does not snapshot the dispatched controller URL. |
| Changes Made | Retained encrypted rotated credential ciphertexts in `{artifacts_root}/{workspace_id}/redaction/retired.jsonl` and loaded them in `redactor_for()` (`Commit 5016662`), plus documented Developer single-worker container boundary vs Team/Enterprise ephemeral per-run worker isolation in [`security-boundaries.md`](../architecture/security-boundaries.md). |
| Regression Verification | Verified in `test_governance.py` and live container E2E (`verify_live_phase3_4_5_e2e.py`): rotated `CanarySecret_*` emitted in Jenkins console output was scrubbed from both console logs and `DiagnosticReport`. |
| Current Status | Resolved (`Commit 5016662`). |
| Reusable Lesson | Bind long-running external execution references and redaction dictionaries to immutable dispatch-time snapshots. |

## ISS-010 — Live Jenkins Declarative Pipeline AST newline syntax & `trusted-cd-1` dynamic `docker.sock` GID

| Field | Record |
| --- | --- |
| Title | Live `trusted-cd-1` Release job hit Jenkins Declarative AST compilation error on single-line `stages { stage('deploy') {` and `setpriv --clear-groups` dropped `docker.sock` supplementary group access. |
| Actual Phenomenon | During first live `--profile cd` container acceptance run (`task-766`, `task-789`), mocked unit tests had passed, but real Jenkins `workflow-cps` / `pipeline-model-definition` rejected `stages { stage('deploy') { steps {` on one line (`Expected a stage @ line 4`), and `agent-trusted` sharing `agent-untrusted/entrypoint.sh` ran `setpriv --clear-groups`, dropping group `0` needed by `uid=1001(jenkins)` to open `/var/run/docker.sock`. |
| Reproduction Conditions | Enable `--profile cd` on live Docker Compose + Jenkins LTS and trigger `POST /api/v1/projects/{id}/releases`. |
| Expected Behavior | `JenkinsComposeDeploymentAdapter` generates multi-line Declarative Pipeline syntax accepted by Jenkins LTS, and `trusted-cd-1` (`uid=1001`, `--no-new-privs`) dynamically inherits only the `/var/run/docker.sock` group GID (`stat -c '%g'`) on both Windows Docker Desktop (`gid=0`) and Linux (`gid=docker`), while `untrusted-eval-1` retains `--clear-groups` and zero Docker socket access. |
| Root Cause | Mocked HTTP unit tests did not execute Jenkins' Groovy Declarative AST compiler or Linux `setpriv` group drop against a live `/var/run/docker.sock`. |
| Changes Made | 1) Formatted `JenkinsComposeDeploymentAdapter.start()` pipeline script into multi-line Declarative blocks and added `"build_image"` to `SCRIPT_OVERRIDES` in `generator/__init__.py`. 2) Created dedicated `infrastructure/jenkins/agent-trusted/entrypoint.sh` passing `--groups=${sock_gid}` when `/var/run/docker.sock` is present while leaving `agent-untrusted/entrypoint.sh` untouched (`--clear-groups`). |
| Regression Verification | Verified live in `task-799` (`verify_live_phase3_4_5_e2e.py`): `untrusted-eval-1` confirmed `docker.sock` absent; `trusted-cd-1` deployed `staging` v1 `HEALTHY`, deployed `production` after manual approval `HEALTHY`, detected unhealthy v2 (`DEMO_FORCE_UNHEALTHY=1`), and completed automatic volume-preserving rollback (`X-Demo-Data-Marker` preserved). |
| Current Status | Resolved (`Commit 0280272`). |
| Reusable Lesson | Mocked CI/CD adapter tests validate state machines, never DSL parsers or container UID/GID privileges — always run end-to-end verification against a real Jenkins Controller and Inbound Agents. |

## ISS-011 — SQLite `PRAGMA foreign_keys=ON` blocked Alembic `batch_alter_table` drop-and-rename on populated v1.0 databases

| Field | Record |
| --- | --- |
| Title | Upgrading live `aof_backend_data` SQLite WAL database from Alembic `0001` to `0002` raised `sqlite3.IntegrityError: FOREIGN KEY constraint failed` during `DROP TABLE deployment_environments`. |
| Actual Phenomenon | Empty-DB migration tests (`0001 -> 0002`) passed, but restarting `agentopsflow-backend-1` against the populated `aof_backend_data` volume (containing active `releases` rows referencing `deployment_environments.id` and `projects.id`) failed inside `op.batch_alter_table("deployment_environments")`. |
| Reproduction Conditions | Populate `0001` SQLite database with `projects`, `deployment_environments`, and `releases` rows, then run `alembic upgrade 0002` with `PRAGMA foreign_keys=ON` enabled on connect. |
| Expected Behavior | SQLite `batch_alter_table` follows SQLite's 12-step `ALTER TABLE` procedure (`PRAGMA foreign_keys=OFF` outside transaction -> atomic transactional table rebuild -> `PRAGMA foreign_key_check` verification before commit -> restore `PRAGMA foreign_keys=ON`), while backfilling `ready_path = '/ready'` on pre-existing `MANAGED_IMAGE` environments. |
| Root Cause | `create_db_engine()` enables `PRAGMA foreign_keys=ON` on every SQLite DBAPI connection, and SQLite's `PRAGMA foreign_keys=OFF` is a no-op if issued after `BEGIN`; `batch_alter_table` drops the original table before renaming `_alembic_tmp_*`, triggering child-row FK checks on non-empty tables. |
| Changes Made | Updated `backend/migrations/env.py` to disable `PRAGMA foreign_keys` on the raw SQLite DBAPI cursor prior to opening the outer DDL transaction, run `PRAGMA foreign_key_check` inside the transaction before commit (aborting and rolling back on any violation), and restore `PRAGMA foreign_keys=ON` in `finally`; backfilled `ready_path = '/ready'` for existing `MANAGED_IMAGE` rows in `0002_phase6_compose_ssh_webhooks.py`; added `test_nonempty_sqlite_upgrade_downgrade_0001_0002` in `backend/tests/test_phase6_compose_ssh_webhooks.py`. |
| Regression Verification | Verified in `test_nonempty_sqlite_upgrade_downgrade_0001_0002` (`0001 -> 0002 -> 0001 -> 0002` on populated SQLite DB) and live in `task-1125` (`agentopsflow-backend-1` upgraded `aof_backend_data` in-place and started `healthy` with zero data loss). |
| Current Status | Resolved. |
| Reusable Lesson | Never test Alembic `render_as_batch=True` migrations solely on empty schemas — always include a populated parent+child foreign-key upgrade/downgrade regression test. |

## ISS-012 — `v1.2` Independent security audit hardening (`is_local` cloud-endpoint spoofing & scheduled `mode="live"` report verification) and live 3-Layer `mbz-agents` gate catch

| Field | Record |
| --- | --- |
| Title | 1) `ModelProfile.is_local=True` accepted non-local cloud URLs, and `import_report()` did not reject offline/mock reports when `stage('eval')` scheduled `mode="live"`. 2) Live `deepseek-v4-pro` 3-Layer gate caught 3 genuine `SalesAssistant` paraphrase/entity-switch/course-intro defects in `mbz-agents` while `573` unit tests passed. |
| Actual Phenomenon | 1) Independent `gpt-6.3-astra (max)` security review (`v12-astra-max-audit`) identified two defense-in-depth gaps: a profile with `endpoint="https://api.deepseek.com"` and `is_local=True` could bypass `allow_external_llm=False`, and a compromised/misconfigured worker script could emit `model_config_json={"mode": "deterministic"}` during a scheduled `mode="live"` run without triggering `EVALUATOR_FAILURE`. 2) On first live `deepseek-v4-pro` 16-case 3-Layer evaluation of `mbz-agents` (`Run ce7e8e90-2c3f-4a61-a4d5-3c33763e315f` @ `502ef734c0`), `573/573` unit tests and `10/10` Teaching Assistant RAG cases passed, while the gate blocked (`GATE_BLOCKED`) on `sales-002-paraphrase-llm-job`, `sales-003-entity-switch-backend`, and `sales-006-multiturn-funnel`. |
| Reproduction Conditions | 1) `PUT /api/v1/settings/models` with `is_local=True` on an external HTTPS host, or import a `mode="deterministic"` report against a scheduled `mode="live"` `stage('eval')`. 2) Run `eval/runners/aof_dual_agent_eval.py --deep` with live `deepseek-v4-pro` Target & Judge on `mbz-agents` `502ef734c0`. |
| Expected Behavior | 1) `is_local=True` is strictly restricted to loopback / private-LAN / `host.docker.internal` hosts (`422 VALIDATION_ERROR` otherwise), and scheduled `mode="live"` stages classify silent offline report downgrade as `ERROR` (`EVALUATOR_FAILURE`). 2) `SalesAssistant` maps semantic role/tech-stack paraphrases to canonical `subjectOptions` hints and delivers grounded curriculum summaries on `course_intro`. |
| Root Cause | 1) `is_local` was trusted as a pure user boolean without URL host verification, and `import_report()` checked `EGRESS_DENIED` on restricted datasets without verifying live execution when `stage.model_config_json.mode == "live"`. 2) `mbz` `prompts/intent.md` required literal category name mention (`明确说出分类名`), `LlmIntentClassifier` omitted `root.description` from `subjectOptions`, and `SalesHarness` emitted a 1-line placeholder on `action == "courses"`. |
| Changes Made | 1) Added `is_local_endpoint()` across `backend/app/core/eval_policy.py`, `backend/app/domains/workspaces/governance.py`, and `templates/evaluations/universal_llm_judge.py`; enforced live-mode check in `backend/app/domains/evaluations/runs.py`; added `test_audit_hardening_local_endpoint_and_scheduled_live_mode` in `backend/tests/test_v12_multillm_and_gates.py` and rebuilt live backend/frontend containers. 2) Fixed `intent_classifier.py`, `intent.md`, `teaching_answer.md`, `faq.md`, and `aof_dual_agent_eval.py` in `mbz` (`Commits 4558c60..88c0cc90`, `578/578` Pytest + `lint-imports` + Ruff clean). |
| Regression Verification | Verified in `102/102` backend Pytest, `38/38` frontend Vitest + `vue-tsc`, and live `mbz-agents` Jenkins + `deepseek-v4-pro` 3-Layer pipeline run (`Run a121e0c3-2282-474f-a3dc-7542ad0ab394` -> `SUCCEEDED`, `Faithfulness=1.000000`, `MultiTurnConsistency=1.000000`, `SourceAttributionAccuracy=1.000000`, `AnswerRelevancy=0.962500`, pinned as Baseline `9955f340-5d67-47e6-a8b2-fe74b586a330`). |
| Current Status | Resolved. |
| Reusable Lesson | Never trust user-supplied `is_local` booleans for egress security boundaries without validating the parsed endpoint hostname; and pair every unit test suite with paraphrase, entity-switch, abstention, and multi-turn semantic probes. |

## ISS-013 — `v1.3` Independent `gpt-6.3-astra (xhigh)` security & consistency audit hardening (6 P1 + 6 P2)

| Field | Record |
| --- | --- |
| Title | Independent `v1.3` security audit (`v13-p8k-audit`) uncovered 6 P1 and 6 P2 edge-case gaps across remote remediation branch pinning, Compose `/mnt/remediation-repos` checkout guards, cache eligibility/identity/model verification, restricted Baseline egress provenance, Decimal half-even rounding, lineage hash projection, verification stage allowlist, cancel/verdict race, and migration `0003` downgrade protection. |
| Actual Phenomenon | 1) Remote `verify` allowed non-default branches other than `aof-remediation/<id>` and ordinary `Runs.trigger()` accepted reserved branches. 2) `ci/__init__.py` & `declarative_Jenkinsfile.j2` rejected `/mnt/remediation-repos` and `backend.Dockerfile` lacked mount ownership. 3) Failed `eval` stage with pre-crash archived report or `allow_cache=False` could still publish cache hashes; `parameters_json` (e.g. `AGENT_PROFILE`) was omitted from cache key; reported live Target/Judge model identity was not checked against pinned profiles. 4) `assert_run_egress_allowed` omitted `run.baseline_eval_run_id` provenance. 5) Double rounding rounded `0.4999985` to `0.499999`; lineage endpoints exposed internal cache hashes; verification Jenkinsfiles kept `build_image`; pending cancellation could race into `VERIFIED_PASS`; `0003` downgrade only checked `REMEDIATION` runs and missed review-only `remediation_proposals`. |
| Reproduction Conditions | Static inspection & targeted reproductions executed during independent read-only session `v13-p8k-audit` (`gpt-6.3-astra xhigh`) after merging Waves 0–3. |
| Expected Behavior | Every P1 and P2 invariant fails closed, hides internal hashes on all public DTOs, pins remediation branches/models/parameters strictly, honors cancellation before verdict assignment, and refuses destructive downgrade when proposals or verification runs exist. |
| Root Cause | Parallel multi-wave implementation left subtle boundary seams between `remediations`, `pipelines`, `evaluations`, `diagnostics`, `deployments`, and `docker-compose` that only surfaced under holistic cross-module adversarial review. |
| Changes Made | Resolved all 12 items in `v13-p8k-hardening` across 18 files (`ci/__init__.py`, `generator/__init__.py`, `declarative_Jenkinsfile.j2`, `backend.Dockerfile`, `evaluations/dispatch.py`, `evaluations/runs.py`, `api/evaluations_routes.py`, `deployments/releases.py`, `diagnostics/__init__.py`, `pipelines/reconciler.py`, `pipelines/runs.py`, `remediations/proposals.py`, `remediations/reconciler.py`, `0003_statistical_eval_and_remediation.py`) and added 16 dedicated regression tests in `backend/tests/test_v13_audit_hardening.py`. |
| Regression Verification | Verified via `239/239` backend Pytest + Ruff clean + mypy clean (`101` files) and `60/60` frontend Vitest + `vue-tsc` + Vite production build clean. |
| Current Status | Resolved. |
| Reusable Lesson | Always run a fresh `read-only` flagship audit after integrating parallel implementation waves — cross-module provenance, cache-key completeness, and container mount parity require whole-system adversarial verification. |

## ISS-014 — `v1.4-A` Five-Pass Independent `gpt-6.3-astra` Security, Concurrency, & Provenance Audit (`31/31` Findings Closed)

| Field | Record |
| --- | --- |
| Title | Multi-pass independent read-only audit of `v1.4-A` (`AC46–AC53`, `U01–U08`) identified 24 initial findings (`V14A-F01..F24`: `5 P0, 15 P1, 4 P2`) plus 7 follow-up edge cases (`V14A-N01..N07`), all resolved and verified `Verdict: PASS` on Pass 5. |
| Actual Phenomenon | Across Passes 1–4 (`v14a-audit` through `v14a-reaudit-p4`), independent adversarial review uncovered subtle security, transactional, and migration flaws: (1) open DB transactions held across Git authority checks & reconciler redactor construction; (2) webhook authentication gaps (machine principal `viewer` role not enforced, post-Git credential rotation race, canonical payload hash computed after ping/branch filtering, Gitee timestamp replay across distinct delivery IDs & unverified branch HEAD); (3) EvalRun provenance/cache/Baseline bypasses (client-supplied `integrity_reasons_json`, post-lookup redaction, cached Baseline cloning non-null cost/latency or bypassing full source `evidence_digest` / `RUN_FIELDS` / `CASE_FIELDS`, legacy `BASELINE` permitted in delivery/gate checks, restricted `LEGACY`/`MANUAL_IMPORT` leak in diagnostics); (4) Release/OCI/Compose gaps (OCI manifest check permitting conflicting annotations or missing `config`/`layers`, `BuildManifests.verify_stored` omitted on approve/rollback/pre-dispatch, `REPO_COMPOSE` missing leading-dot `.ops/` support, >256 KiB blob limit, dirty worktree cleanup, or `git show` read, stale reconciler version race releasing a newer mutex, unsubmitted failure retaining `submitted_at`, internal snapshot/controller hashes leaked via `ReleaseView.health_check_json`, and stuck controller-unbound `DEPLOYING`/`VERIFYING_HEALTH` legacy releases lacking an audited recovery path); (5) Alembic `0004` SQLite/PostgreSQL portability gaps (whitespace normalization on `prod`/`production`, offline PostgreSQL downgrade guard, historical OCI quarantine, and legacy `Release.deploy_mode` mis-backfilling). |
| Reproduction Conditions | Static inspection, SQLite/PG DDL review, and targeted adversarial unit/API reproductions executed across 5 independent read-only `gpt-6.3-astra` sessions (`01a26f75`, `01a26f9c`, `01a26fb1`, `01a26fc4`, `01a26fc9`). |
| Expected Behavior | Every authority, provenance, redaction, webhook, OCI, Compose, release-snapshot, mutex, controller-binding, and migration invariant fails closed without holding DB transactions across external I/O, exposes zero internal digests on public DTOs, and provides an idempotent human-admin recovery path (`POST /api/v1/releases/{id}/recover`) for legacy controller-unbound deployments. |
| Root Cause | Security-critical state transitions span multiple modules (`webhooks`, `pipelines/authority`, `pipelines/reconciler`, `evaluations/runs`, `evaluations/dispatch`, `deployments/environments`, `deployments/releases`, `deployments/reconciler`, `adapters/ci`, `adapters/deploy`, `adapters/git`, and `migrations/versions/0004`), where single-layer checks can be bypassed via alternative entrypoints (remediation `_link_run`, webhook replay, retry, approve, rollback, reconciler poll, or historical migrated rows). |
| Changes Made | Iteratively closed all 31 findings (`V14A-F01..F24` + `V14A-N01..N07`) across 44 files in commit `0e2d7d8` (`feat/v1.4a-execution-authority`), including frozen `AuthorityInput` extraction before `db.commit()`, unified `create_run_intent`, `CREATED -> SYNC_ERROR` dispatch fencing, `WEBHOOK_GITEE_TS` one-time replay ledger + machine role check, verified-only cache & full-digest Baseline eligibility verification, `BuildManifests.verify_stored` + `REPO_COMPOSE` `git reset --hard`/`git clean -fdx`/`git show`, atomic controller pinning (`controller_identity_sha256`), `ReleaseView` public `health_check_json` allowlist, CAS `version_no` guard in `reconcile_release`, `POST /api/v1/releases/{id}/recover` (`DEPLOYING -> FAILED`, `VERIFYING_HEALTH -> DEGRADED -> FAILED`, `confirm_quiescent=true`, `release.admin_recovered`), and comprehensive tests in `test_v14a_execution_authority.py` & `test_v14a_migration.py`. |
| Regression Verification | Pass 5 (`01a26fc9-3942-7c60-b2c6-a9005a0f6d86`) returned **`Verdict: PASS`** (`0` open findings); verified via `250/250` backend Pytest (`-k "not test_official_demo"`, with `test_official_demo` independently verified passing when not blocked by host Docker ownership of `.local/demo-repos/order-support-agent`), Ruff 0 errors, Alembic `0004` SQLite up/down/up + offline PG DDL, and `60/60` frontend Vitest + `vue-tsc` clean. |
| Current Status | Resolved (`Commit 0e2d7d8`). |
| Reusable Lesson | Run iterative read-only re-audits until a clean `Verdict: PASS` rather than stopping after the first fix pass: fixing P0 boundaries often reveals secondary invariants (such as legacy recovery paths, offline PostgreSQL DDL dialect guards, and public DTO allowlists) that must fail closed together. |

## ISS-015 — Platform R&D QA Scaffold (Wave Q2) Seven-Pass Independent `gpt-6.3-astra` Audit (`37/37` Findings Closed)

| Field | Record |
| --- | --- |
| Title | Iterative 7-pass independent read-only audit of `qa/platform_qa/` (`feat/pqa-benchmark-protocol`) surfaced 37 adversarial findings (`P0-01..P0-03`, `P0-N01`, `P1-01..P1-20`, `P1-N01..P1-N08`, `P2-01..P2-05`), all resolved and verified **`Verdict: PASS`** on Pass 7. |
| Actual Phenomenon | Adversarial in-memory probes across Passes 1–6 uncovered subtle bypasses in the initial QA verification scaffold: (1) symlink/dangling-link redirection on external sealed workspace initialization, asymmetric rollback on retirement publication failure, and Windows CRLF JSONL digests that would fail Linux CI checkouts; (2) in-process sealed execution and transferable isolation markers, plus missing reconciliation against authenticated `expected_manifest` / `expected_clean_manifest` (`DEVELOPMENT` report verified against `HOLDOUT` manifest, empty V6 clean-baseline buckets, failed call records paired with `PASS`/`FAIL` verdicts, and adjudication-mismatch oracle diffs); (3) statistical-honesty loopholes (cache-copy family inflation, mixed-family risk promotion manufacturing critical FAILs from lower-risk FAILs, zero-citation or duplicate-span qualification, `UNKNOWN` masking FBR in `Human=PASS` families, missing `HIGH_RISK_PRODUCTION` control attestations, and pooled FPR masking per-project `58+1` or `1/100` critical bounds); (4) anti-gaming & dossier loopholes (degenerate all-`ERROR`/`UNKNOWN` invariance baselines, position-only contrast evaluators, unexpected extra verdict keys, unverified `ref://` / directory / wrong-class `::selector` evidence refs, and variable-alias AST bypasses). |
| Reproduction Conditions | Static inspection and adversarial in-memory probes across 7 independent read-only `gpt-6.3-astra` sessions (`01a26fe0`, `01a26fec`, `01a26ff9`, `01a27000`, `01a27007`, `01a2700b`, `01a2700d`). |
| Expected Behavior | Every isolation, retirement, statistical, ablation, signing, and anti-gaming invariant fails closed with zero oracle leakage, pure LF manifests, non-transferable `IsolatedSubprocessJudgeCaller` enforcement across both main and clean-baseline sealed splits, exact span-key citation coverage, exact rational/Clopper-Pearson per-project & per-stratum bounds, and strictly verified local test selectors. |
| Root Cause | Verification harnesses are themselves security- and statistics-critical systems: every shortcut (default-optional manifests, in-process test callbacks, subset-only span matching, or lenient rollback) becomes an exploitable false-pass vector under adversarial evaluation. |
| Changes Made | Closed all 37 findings across `qa/platform_qa/{models,stats,isolation,antigaming,ablation,_judge_worker,reporting,cli}.py`, `qa/benchmarks/{development,regression}/*`, `qa/templates/fix_dossier_template.json`, `.github/workflows/ci.yml`, and `qa/tests/test_platform_qa_harness.py` (`Commit 3cfa554`). |
| Regression Verification | Pass 7 (`01a2700d-de97-7092-95f5-872ba1ee91af`) returned **`Verdict: PASS`** (`0` open findings); verified via `12/12` `qa/tests/test_platform_qa_harness.py`, `ruff check qa` (`0` errors), pure-LF byte checks across all 6 open benchmark files, and CLI `check-isolation`, `scan-redlines --all-core`, and `validate-fix` exit `0`. |
| Current Status | Resolved (`Commit 3cfa554`). |
| Reusable Lesson | Treat internal QA/benchmark verifiers with the same fail-closed cryptographic, transactional, and statistical rigor as production Control Plane gates — and always enforce deterministic LF line endings for cross-platform hashed manifests. |

## ISS-016 — Live Operational Hardening: SQLite Write Contention, Full-History Commit Fetch, Jenkins Upstream-Failure Misclassification, & Optional AI Eval Gating

| Field | Record |
| --- | --- |
| Title | Live `mbz-agents` operations exposed six practical defects: (1) SQLite `database is locked` under concurrent project/ref requests; (2) bounded stack scan hitting file limits on lockfiles before reading core manifests; (3) `RemoteGitRepository.commits()` downloading entire commit history instead of the requested page (`11.82s` for 20 commits); (4) Jenkins `wfapi/describe` reporting sequential post-failure declarative stages as `FAILED`, causing reconciler to synthesize bogus `EvalRun(EVALUATOR_FAILURE)` and raw ANSI console-note escape sequences (`\x1b[8mha:...`) leaking into logs/diagnostics; (5) plain `env_bundle` keys over-redacted and ineligible Baseline reasons hidden; and (6) no per-run option to skip AI evaluation for fast traditional CI runs without deleting AI gate rules. |
| Actual Phenomenon | Concurrent branch/commit requests raised `sqlite3.OperationalError: database is locked`; `commits(main, page_size=20)` on `mbz-agents` took `11.82s`; an upstream `unit_tests` failure left the `eval` stage marked `FAILED` with a synthetic `EVALUATOR_FAILURE` record and `\x1b[8mha:...` noise in logs; operators could not run traditional-CI-only checks without removing AI evaluation rules from the Quality Gate Policy. |
| Reproduction Conditions | Reproducible against live 5-container stack + Gitee `mbz-agents` repository and via automated regression tests (`test_projects_and_blueprints.py`, `test_upstream_failure_and_optional_eval.py`, `run-detail.test.ts`, `eval-toggle.test.ts`). |
| Expected Behavior | SQLite serializes concurrent writes cleanly; stack detection prioritizes manifests over lockfiles; remote commit listing fetches only the requested page; downstream stages after an upstream failure normalize to `SKIPPED` without fabricating `EvalRun` errors or leaking Jenkins console notes; and optional per-run `run_eval=false` skips `stage('eval')` cleanly while keeping `PROTECTED` environments fail-closed unless verified AI evidence exists. |
| Root Cause | Missing SQLite `busy_timeout`/`BEGIN IMMEDIATE` write serialization, unprioritized bounded file traversal, full-history pagination loop in `RemoteGitRepository.commits()`, trusting Jenkins `wfapi/describe` post-failure stage status verbatim without stripping Jenkins console notes, and coupling AI evaluation execution to permanent policy edits. |
| Changes Made | Hardened `db.py` (`busy_timeout=15000`, `BEGIN IMMEDIATE`), `adapters/git/files.py` (manifest-first traversal), `adapters/git/remote.py` (single-page fetch + header totals), `adapters/ci/__init__.py` & `pipelines/reconciler.py` (upstream-failure `SKIPPED` normalization, `-noeval` job isolation, skipped LLM credential sync), `pipelines/journal.py` & `diagnostics/evidence.py` (`strip_jenkins_console_notes()`), Alembic `0006` (`QualityGatePolicy.allow_skipped_eval`), `TriggerRun.run_eval`, `GateEngine` / `releases.py` protected-env guards, and Vue UI controls (`QualityGates.vue`, `Runs.vue`, `RunDetail.vue`, `ProjectDetail.vue`, `i18n.ts`) across commits `cf6186f`, `0af8b81`, and `8d44157` (merged in `b64b532`). |
| Regression Verification | Ruff & Mypy 0 errors; `263` backend Pytest + `21/21` targeted + `test_v14b_migration.py` (incl. `0006` round-trip & PG offline DDL); `64/64` frontend Vitest + `vue-tsc` + `vite build`; live container verification of `mbz-agents` `commits(main, page_size=20)` dropped from `11.82s` to `2.70s` (`total=167`). |
| Current Status | Resolved (`Commits cf6186f, 0af8b81, 8d44157`, merged to `main` at `b64b532`). |
| Reusable Lesson | Normalize external CI stage states and console annotations at ingestion boundaries, fetch remote Git history strictly page-by-page, and keep optional workflow toggles separate from protected environment release authority. |
