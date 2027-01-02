# ADR 0020 — Vendor-Neutral Failure Log / OTLP / OpenInference Data Flywheel and `T4/T5` Oracle Anchoring Boundary

**Status:** Accepted (`feat/generic-trace-failure-flywheel`)  
**Extends:** [ADR 0007](0007-protected-evaluation-execution-and-evidence-authority.md), [ADR 0009](0009-read-only-knowledge-connectors-and-test-asset-provenance.md), [ADR 0014](0014-scoped-agent-integration-boundary.md), [ADR 0017](0017-unified-oss-eval-engines-and-observability.md), [ADR 0019](0019-local-eval-sdk-and-self-reported-inner-loop.md).

## Context

Turning online Agent failures into reproducible regression tests (`线上日志 → 测试集`) is one of the highest-leverage inner-to-outer-loop feedback paths in AI DevOps. Prior to this decision, AgentOpsFlow supported staging failed Langfuse traces (`POST /api/v1/datasets/{id}/candidates/import-langfuse-traces` per [ADR 0017](0017-unified-oss-eval-engines-and-observability.md)), **but** that path required a live external Langfuse deployment (`langfuseImportEnabled`), lacked interactive pre-staging preview and row-level selection, and did not ingest vendor-neutral OpenTelemetry (`OTLP JSON ExportTraceServiceRequest`), OpenInference spans, or structured JSONL/JSON failure logs directly.

At the same time, two hard architectural redlines constrain how online failure telemetry enters AgentOpsFlow:

1. **No High-Throughput Tracing Backend (`< 2 GiB` Single-Node Budget):** AgentOpsFlow is an evaluation, quality-gating, and controlled-delivery Control Plane—not a ClickHouse/Kafka/Redis observability warehouse. Persisting unbounded raw production spans inside the Control Plane relational schema would violate the single-node resource budget and duplicate dedicated observability stacks.
2. **Anti-Circularity Between `T4/T5` Runtime Observations and `T1/T2` Authoritative Oracles:** Online Agent outputs (`T5`) and runtime retrieved chunks (`T4`) are **Observation Evidence**—the exact behavior that failed or degraded. Auto-populating `observed_output` into `expected_output_json` or allowing 1-click blind promotion directly into an immutable **Dataset Version** would turn historical hallucinations and failures into self-certified ground truth.

## Decision

1. **Zero-Dependency Vendor-Neutral Normalizer (`backend/app/adapters/observability/trace_import.py`) & Zero New Tables:**
   - Normalize three standard telemetry shapes into bounded, redacted `NormalizedFailureRecord` observations without third-party SDKs or additional database tables (reusing `EvaluationCandidate` + 11-group `provenance_json`):
     - **OTLP JSON (`ExportTraceServiceRequest` / `resourceSpans`):** Groups multi-span traces by `traceId`, selects the root workflow/agent span, aggregates child `TOOL` and `RETRIEVER` spans, computes nanosecond span latency, and classifies `STATUS_CODE_ERROR` (`code=2`), `exception` events, HTTP `>= 400`, and low evaluation scores.
     - **OpenInference & OTel GenAI Semantic Conventions:** Extracts `openinference.span.kind`, `input.value` / `output.value`, flattened indexed `llm.input_messages.*`, `llm.output_messages.*.tool_calls.*`, `retrieval.documents.*`, and `gen_ai.*` prompt/completion/tool attributes.
     - **Generic JSONL / JSON Failure Logs:** Parses newline-delimited `.jsonl` or JSON arrays/wrappers while explicitly ignoring any raw `expected_output*` keys so untrusted logs can never smuggle unreviewed ground truth.
   - Enforce `<= 4 MiB` raw payload cap (`413 TOO_LARGE`), `<= 2,000` spans/records per batch (`422`), SSRF-safe `http(s)` external trace URL validation, and full Workspace Vault `Redactor` scrubbing **before** string truncation or persistence.

2. **Two-Step Interactive Preview + 1-Click `DRAFT` Staging & Direct HTTP/CLI Ingestion:**
   - Expose read-only `POST /api/v1/datasets/{id}/candidates/parse-failure-logs` (returning detected format, failure classification, redacted I/O preview, and per-record `EMPTY_TRACE_INPUT` / `DUPLICATE_CANDIDATE` eligibility) and mutating `POST /api/v1/datasets/{id}/candidates/import-failure-logs` (staging checked `selected_record_ids` or filtered batches strictly as `DRAFT` `EvaluationCandidate` rows, deduplicating across `failure_record_id`, `trace_id`, `langfuse_trace_id`, and normalized `input_json` digests).
   - Provide `aof import-failures` (`aof-sidecar import-failures`, `--dry-run` preview or `DRAFT` staging over `127.0.0.1` HTTP and zero-port Desktop Named Pipe / UDS) and an always-available Console dialog (`FailureLogImportDialog.vue`) requiring zero Langfuse configuration.

3. **Hard `T4/T5` Isolation & Mandatory Oracle Anchoring (`422 ORACLE_ANCHOR_REQUIRED`):**
   - Store `observed_output`, `observed_tools`, `retrieved_contexts`, `failure_summary`, `score`, and trace metadata exclusively under `provenance_json["historical_evidence"]` (`evidence_tier = "T4_T5_OBSERVATION"`), initializing `expected_output_json`, `expected_tools_json`, and `expected_contexts_json` to `None`.
   - Reject `POST /api/v1/candidates/{id}/review` (`decision = "APPROVED"`) on `failure_log_import` candidates with `422 ORACLE_ANCHOR_REQUIRED` until a human reviewer anchors an expected outcome (`expected_output_json` / `$aof_assertions`, `expected_tools_json`, `expected_contexts_json`, `binary_rubrics`, or `trajectory_policy`) or an explicit **Authoritative Oracle** (`oracle_note_ids` referencing approved `T2` `ProjectContextNote` entries, `T1/T2` `KnowledgeSnapshot` spans, or `human_adjudication_note`), propagating any cited note's egress restrictions into `provenance_json["governance"]`.
   - Preserve machine-principal bans (`AgentApiToken`s may stage `DRAFT` failure candidates via `SdkContext`, but remain blocked with `403` from editing, approving, or publishing `DatasetVersion`s).

## Consequences

- **Positive:** Closes the online-failure-to-regression-dataset flywheel in 2 clicks from any OTel/OpenInference/JSONL source or 1 CLI command (`aof import-failures`) with zero Langfuse/ClickHouse operational dependency and zero schema table growth.
- **Positive:** Eliminates dataset poisoning by making `T4/T5` failure observations visible right inside the reviewer's `Edit & Anchor Oracle` workbench while blocking blind unanchored approvals at both the UI and domain seams.
- **Trade-off:** Staged failure records require one explicit human Oracle-anchoring + content-hash-bound approval step before entering an immutable `DatasetVersion`—an intentional governance checkpoint keeping regression suites authoritative.
