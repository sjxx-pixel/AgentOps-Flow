# AgentOpsFlow

AgentOpsFlow is a local-first, evolvable control plane for continuous integration, automated AI evaluation, quality gating, and controlled delivery of LLM, RAG, and Agent applications.

## Workspace & Governance

**Workspace**:
The top-level ownership scope to which every **Project**, **Credential**, **Eval Dataset**, **Pipeline Run**, **Release**, and **Audit Entry** belongs.
_Avoid_: Tenant, account, organization

**Principal**:
An authenticated human user or machine identity acting within a **Workspace**.
_Avoid_: Caller, client, session user

**Access Context**:
The verified combination of **Principal**, target **Workspace**, role permissions, and correlation identifier accompanying a single operation.
_Avoid_: Auth header, user context, session

**Credential**:
An encrypted secret reference owned by a **Workspace** used to authenticate against an external code host (`git`, `github`, `gitee`, `gitlab`, `gitea`, `git_ssh`), execution engine (`jenkins`), model provider (`model`/`llm`), remote SSH target (`ssh`), inbound webhook verifier (`webhook`), encrypted environment variable bundle (`env_bundle`), or planned read-only knowledge source (`knowledge_*`).
_Avoid_: Token row, raw secret, key config

**Git Network Policy**:
The Admin-governed, audited **Workspace** trust configuration (`allowed_hosts`, `allow_insecure_http_hosts`, shared OpenSSH `ssh_known_hosts`, and internal Root/leaf `ca_bundle_pem`) controlling which private/internal Git servers may be reached while strictly enforcing unconditional SSRF denylists (loopback, link-local, cloud metadata, own services, and management/infrastructure ports) and forbidding `GIT_SSL_NO_VERIFY`.
_Avoid_: Global proxy bypass, SSL ignore toggle

**Audit Entry**:
An immutable record of a security-relevant or state-mutating action performed by a **Principal** inside a **Workspace**.
_Avoid_: Activity log, history item

## Project & Pipeline

**Project**:
A tracked AI or software repository registered within a **Workspace**, linking source revisions (Git commits for `GIT_BOUND` projects, or immutable **Source Snapshot**s for `LOCAL_ONLY` projects) to builds, evaluations, gates, and deployments (and optionally upgrading a `LOCAL_ONLY` project via `Attach Git Repository` while preserving the same `project_id`).
_Avoid_: App, repo item, service

**Source Snapshot**:
An immutable, deterministically canonicalized, SHA-256 content-addressed source archive stored in `ArtifactStore` (captured via `aof-hostd` from an **Authorized Root** or uploaded directly as `.tar.gz`/`.zip`) that pins **Pipeline Run**s, **Eval Run**s, and **Release**s for `LOCAL_ONLY` projects through short-lived worker fetch grants without exposing local host filesystems to execution containers.
_Avoid_: Local folder mount, mutable workspace tarball

**Stack Profile**:
The structured inventory of languages, frameworks, package managers, test runners, container manifests, detected container port and Compose services, and evidence detected or confirmed for a **Project**.
_Avoid_: Scan result, tech tags

**Pipeline Blueprint**:
A versioned specification of enabled stages, execution parameters, and rendered pipeline definition for a **Project**.
_Avoid_: Workflow template, build script

**Pipeline Run**:
A single uniquely identified execution of a **Pipeline Blueprint** against a specific Git commit, progressing through a strict lifecycle state machine.
_Avoid_: Build job, task instance

**Stage Execution**:
One named step within a **Pipeline Run** with its own status, timing, logs, and produced artifacts.
_Avoid_: Step log, phase row

## AI Evaluation & Quality Gate

**Eval Dataset**:
A named collection of evaluation scenarios owned by a **Workspace**, carrying sensitivity rules that govern external model egress.
_Avoid_: Test bank, prompt list

**Dataset Version**:
An immutable, content-hashed snapshot of **Eval Case** records belonging to an **Eval Dataset**.
_Avoid_: Dataset snapshot, batch

**Eval Case**:
A single evaluation scenario specifying input, category, criticality, and expected answer, tool calls, or retrieval relevance.
_Avoid_: Question, sample, row

**Eval Run**:
A commit-bound execution of an evaluator over one **Dataset Version**, recording environment configuration, cost, latency, and aggregate metrics.
_Avoid_: Benchmark, score report

**Case Result**:
The per-case outcome produced within an **Eval Run**, capturing actual output, metric scores, tool trajectory, failure evidence, and review state.
_Avoid_: Item score, detail row

**Baseline**:
A designated reference **Eval Run** against which candidate runs of the same **Project** are compared for capability, latency, or cost regression.
_Avoid_: Golden build, previous score

**Comparability**:
The classification (`DIRECT`, `LIMITED`, or `INCOMPATIBLE`) indicating whether two **Eval Run** records share compatible **Dataset Version** and evaluator settings.
_Avoid_: Diff validity, match flag

**Quality Gate Policy**:
A deterministic set of absolute and relative-to-**Baseline** rules governing whether a **Pipeline Run** may advance to protected delivery stages.
_Avoid_: Check config, threshold list

**Gate Decision**:
The immutable 5-state verdict (`PASS`, `FAIL`, `WARNING`, `SKIPPED`, or `ERROR`) and rule-by-rule evaluation record produced by applying a **Quality Gate Policy**.
_Avoid_: Gate flag, pass boolean

**Gate Waiver**:
An explicitly authorized, audited human override allowing a blocked **Pipeline Run** to proceed despite a `FAIL` or `WARNING` **Gate Decision**.
_Avoid_: Force pass, skip flag

## Delivery & Diagnostics

**Deployment Environment**:
A named, mutex-protected target runtime scope (such as `staging` or `production`, running either on `LOCAL_COMPOSE` or `REMOTE_SSH_COMPOSE` in `MANAGED_IMAGE` or `REPO_COMPOSE` mode with encrypted environment variables and host volume rules) configured for a **Project**.
_Avoid_: Cluster, server target

**Entry Service**:
The designated primary service within a multi-container `REPO_COMPOSE` stack whose configured `container_port` and health probes determine overall **Release** readiness.
_Avoid_: Main container, gateway pod

**Release**:
A versioned, immutable deployment of either a digest-pinned container image (`MANAGED_IMAGE`) or a commit-pinned repository Compose stack (`REPO_COMPOSE`) into a **Deployment Environment**, tracked through smoke and health verification.
_Avoid_: Deploy job, push record

**Rollback**:
A controlled **Release** operation that restores a **Deployment Environment** to its last verified healthy image or commit-pinned Compose snapshot without deleting persistent data or model volumes.
_Avoid_: Revert, reset

**Diagnostic Report**:
A structured failure analysis for a **Pipeline Run** or **Eval Run** that separates verified evidence from model hypotheses and recommends fixes and regression cases.
_Avoid_: AI chat summary, crash note

**Remediation Proposal**:
A workspace-scoped, human-governed candidate patch derived from a **Diagnostic Report**, restricted by deterministic path/diff guards and verified solely on isolated `REMEDIATION` runs carrying zero deployment or waiver authority.
_Avoid_: Auto-fix PR, self-deploy patch

## Trustworthy Evaluation, Calibration & Knowledge (`v1.4-B` / Planned `v1.6`)

**Execution Authority**:
The server-verified origin and admissibility of a **Pipeline Blueprint**, **Pipeline Run**, or **Eval Run** (distinguishing `LEGACY`, `MANUAL_IMPORT`, `LOCAL_SDK`, `REPOSITORY_RUNNER`, `PLATFORM_RUNNER`, and `CACHE` origins alongside orthogonal `UNVERIFIED`, `SELF_REPORTED`, `OBSERVED`, and `ATTESTED` trust levels).
_Avoid_: Trusted flag, self-claimed verified status

**Local Eval Suite**:
A developer-authored local evaluation definition executed directly on a workstation without CI scheduling and submitted to the Control Plane with `LOCAL_SDK` origin and `SELF_REPORTED` trust level for rapid inner-loop inspection and side-by-side comparison, carrying zero authority to pin a protected **Baseline** or authorize a **Release**.
_Avoid_: Local gate pass, trusted local benchmark

**Judge Calibration**:
A two-level statistical qualification process—**Platform-level Calibration** (internal cross-project engineering verification) and **Project-level Calibration** (enterprise model/prompt/Rubric/knowledge qualification)—that measures Agreement, exact one-sided 95% confidence upper bounds on FPR (`#(Human=FAIL, Judge=PASS) / #(Human=FAIL)`), FBR, `UNKNOWN` rate, and citation metrics against versioned risk presets (`DEV_EXPLORATORY`, `STANDARD_PRODUCTION`, `HIGH_RISK_PRODUCTION`).
_Avoid_: Judge accuracy score, single-run pass check

**Citation Verification Triplet**:
Three strictly separate evidence citation measurements that must never be conflated: **Citation Existence** (referenced evidence ID and span exist in scope), **Citation Integrity** (exact UTF-8 byte match against immutable source), and **Citation Conclusion Support** (whether the quoted passage actually entails the evaluated claim).
_Avoid_: Combined citation score, keyword quote match

**Knowledge Connector**:
A read-only adapter behind the `KnowledgeConnector` `Protocol` with explicit 12-capability negotiation and cumulative read budgets, enabling authorized access to external business knowledge without copying customer knowledge bases into Git.
_Avoid_: Knowledge crawler, forced vector sync

**Knowledge Snapshot**:
An immutable, content-hashed manifest of authorized documents/chunks observed from a **Knowledge Connector** at a point in time, classified by **Authority Tier (`T1–T5`)** (`T1` original authoritative documents, `T2` human-reviewed standards/FAQs, `T3` ingested/indexed store, `T4` runtime retrieved context, `T5` final agent answer).
_Avoid_: Live KB reference, unversioned index

**Evaluation Candidate**:
A draft test case generated by native probes, synthesis workers, historical evaluation failures, or imported failure traces/logs carrying full 11-group provenance and evidence spans; it cannot enter a protected **Dataset Version** without explicit human approval bound to its content hash.
_Avoid_: Auto-generated golden case, unreviewed eval case

## Local Dev Workspace & Agent Workflow Roles (Planned `v1.5–v1.7`)

**Development Host**:
A paired native execution host running the optional outbound companion (`aof-hostd`), scoped to a **Workspace** via revocable device identity and carrying zero access to Control Plane secrets or deployment credentials.
_Avoid_: Host agent container, root daemon

**Authorized Root**:
A revocable local directory grant explicitly registered by a human user on a **Development Host** for bounded static discovery; never implies whole-disk scanning or automatic code execution consent.
_Avoid_: Scan root, disk mount

**Local Project Binding**:
The association linking a **Workspace** **Project** (`LOCAL_ONLY` or `GIT_BOUND`) to a specific scoped working directory on a **Development Host**, storing local discovery evidence separately from commit-pinned **Stack Profile**s.
_Avoid_: Repo clone, local project copy

**Development Service**:
A human-confirmed runnable component (such as frontend, backend, or worker) within a **Local Project Binding**, carrying a relative working directory, typed launch profile (`shell=False`), host port preference, and loopback health probe.
_Avoid_: Release target, arbitrary shell command

**Development Runtime**:
A single managed local execution attempt of a **Development Service**, tracked by `client_run_token`, OS ownership identity (`PID` + creation time + Win32 Job Object / POSIX PGID / cgroup), lifecycle state, and separate health status; strictly distinct from a **Release**.
_Avoid_: Local release, background script

**Port Lease**:
An exclusive host-scoped reservation on `(host_id, bind_address, port, protocol)` preventing concurrent local services (including across **Workspace**s on the same physical host) from colliding or terminating unrelated host processes.
_Avoid_: Port lock file, auto-kill rule

**Project Context**:
A role-scoped, read-only cross-domain projection (`(projection, provenance, effective_egress)`) assembled at the application boundary (`ProjectContextReader`) from authorized domain views—never a duplicate database or unrestricted dump of secrets/hidden labels.
_Avoid_: Global agent memory dump, raw repo prompt

**Deterministic Supervisor**:
The non-LLM orchestration workflow role (reusing `pipelines`, `quality_gates`, `deployments`, and composition-root `reconciliation.py`) responsible for state transitions, authorization, attempt budgets, dispatch, and policy routing.
_Avoid_: Master LLM agent, autonomous router

**Evaluation Playbook** *(Planned `v1.6-A`)*:
An immutable, source-attributed, versioned static methodology artifact (`templates/evaluations/playbooks/` or Workspace-approved Artifact Store digest) codifying public Agent/software evaluation practices (Evals-Driven Development, trace Error Analysis, HLP, deterministic-first grader selection, ISTQB boundary/equivalence/state techniques) for **Test Agent** guidance. A *Skill* may serve as a packaging format of the same versioned **Evaluation Playbook** without creating a second registry; Playbooks never grant execution authority or supply project business truth.
_Avoid_: Dynamic plugin, unversioned prompt pack, Playbook domain

**Authoritative Oracle** *(Planned `v1.6-A`)*:
An independently governed ground-truth source (`T1` original specification, `T2` human-reviewed standard/FAQ, or explicit human adjudication) authorized to derive expected evaluation outcomes; strictly distinct from **Observation Evidence**.
_Avoid_: SUT self-description, unreviewed LLM expectation

**Observation Evidence** *(Planned `v1.6-A`)*:
Captured runtime facts produced by or retrieved for the system under test (`T4` retrieved context, `T5` SUT output, SUT README/prompts/code, `DiagnosticReport`, OTLP / OpenInference execution traces, and structured failure logs); used to evaluate behavior and discover failure modes, never to self-certify authoritative expected answers.
_Avoid_: Ground truth, authoritative oracle

**Frozen Evaluation Plan** *(Planned `v1.6-A`)*:
The immutable pre-execution binding of commit SHA, **Pipeline Blueprint** revision, approved **Dataset Version** hash, declarative assertion specifications, selected graders/Rubrics, **Evaluation Playbook** & **Knowledge Snapshot** digests, and **Quality Gate Policy** revision locked prior to isolated CI/evaluation execution.
_Avoid_: Mutable run prompt, dynamic mid-run test list

**Test Agent**:
The methodology-driven pre-execution workflow role (`v1.5` context → `v1.6-A` **Evaluation Playbooks** & governed generation) that reads **Project Context**, authorized **Knowledge Snapshot**s, and historical failure evidence to prepare **Evaluation Candidate**s (prioritizing safe deterministic assertions over Judge grading and never deriving **Authoritative Oracle**s from SUT self-claims) prior to **Frozen Evaluation Plan** lock and delegates actual execution to isolated runners.
_Avoid_: Dynamic mid-CI test mutator, test_assets domain

**Judge Agent**:
The single-pass semantic assessment workflow role (`evaluations`, `universal_llm_judge.py`, and `v1.6-B` `ProtectedJudgeEvaluator`) that evaluates approved semantic Rubrics against independently observed evidence and outputs structured verdicts, citations, and `UNKNOWN` while leaving deterministic metrics programmatic, final pass/fail authority to **Quality Gate Policy**, and broader causal failure attribution to **Diagnostic Report** (`diagnostics`).
_Avoid_: Multi-judge debate council, gate authority, diagnostics owner

**Repair Agent**:
The optional, disabled-by-default controlled remediation workflow role (`diagnostics`, `remediations`, `pipelines`) that proposes at most one bounded patch per authorized failure lineage (optionally via a sandboxed external Coding Agent adapter in `v1.7`) and verifies it solely via a separate `REMEDIATION` **Pipeline Run**; strictly forbidden from modifying frozen acceptance datasets, **Evaluation Playbook**s, Rubrics, or gate policies.
_Avoid_: Self-healing loop, autonomous deployer
