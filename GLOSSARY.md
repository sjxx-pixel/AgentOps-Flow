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
An encrypted secret reference owned by a **Workspace** used to authenticate against an external code host (`git`), execution engine (`jenkins`), model provider (`model`/`llm`), remote SSH target (`ssh`), inbound webhook verifier (`webhook`), encrypted environment variable bundle (`env_bundle`), or planned read-only knowledge source (`knowledge_*`).
_Avoid_: Token row, raw secret, key config

**Audit Entry**:
An immutable record of a security-relevant or state-mutating action performed by a **Principal** inside a **Workspace**.
_Avoid_: Activity log, history item

## Project & Pipeline

**Project**:
A tracked AI or software repository registered within a **Workspace**, linking source revisions to builds, evaluations, gates, and deployments.
_Avoid_: App, repo item, service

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

## Trustworthy Evaluation, Calibration & Knowledge (Planned `v1.4–v1.5`)

**Execution Authority**:
The server-verified origin and admissibility of a **Pipeline Blueprint**, **Pipeline Run**, or **Eval Run** (distinguishing `LEGACY`, `MANUAL_IMPORT`, `REPOSITORY_RUNNER`, `PLATFORM_RUNNER`, and `CACHE` origins alongside orthogonal `UNVERIFIED`, `SELF_REPORTED`, `OBSERVED`, and `ATTESTED` trust levels).
_Avoid_: Trusted flag, self-claimed verified status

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
A draft test case generated by native probes or optional synthesis workers carrying full 11-group provenance and evidence spans; it cannot enter a protected **Dataset Version** without explicit human approval bound to its content hash.
_Avoid_: Auto-generated golden case, unreviewed eval case
