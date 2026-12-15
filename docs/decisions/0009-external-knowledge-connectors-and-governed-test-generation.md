# ADR 0009 — External knowledge connectors, authority tiers, and governed test generation

**Status:** Accepted scope, boundaries & MVP connector set (`v1.5`); specific driver libraries and optional synthesis worker packaging **Proposed** (pending ADR-0005 license review).
**Extends:** [ADR 0001](0001-modular-monolith-without-celery.md), [ADR 0003](0003-workspace-scoped-portable-persistence.md), [ADR 0005](0005-apache2-license-and-dependency-policy.md).

## Context

Enterprise RAG and Agent teams maintain business knowledge in existing document stores, REST services, Milvus vector indexes, and MySQL operational views, and cannot copy proprietary knowledge into GitHub/Gitee or accept unreviewed AI-generated test answers as production gate ground truth.

## Decision

1. **Unified Read-Only `KnowledgeConnector` Protocol**:
   - Isolate external knowledge access behind `backend/app/adapters/knowledge/` using 12 explicit capabilities (`TEST_CONNECTION`, `DISCOVER_SOURCES`, `READ_METADATA`, `LIST_DOCUMENTS`, `PAGINATE_DOCUMENTS`, `READ_DOCUMENT`, `SAMPLE_DOCUMENTS`, `SEARCH`, `RESOLVE_CHUNK_IDS`, `DETECT_VERSION`, `CONTENT_HASH`, `EGRESS_AND_SCOPE_ENFORCEMENT`).
   - Compute effective capability as `Adapter ∩ Source ∩ Credential ∩ Workspace ∩ Project ∩ RequestedOperation`; fail closed with `UNSUPPORTED_KNOWLEDGE_OPERATION` before dispatch.
   - Enforce dedicated read-only `Credential.kind` (`knowledge_*`), SSRF/DNS-pinned transport, object/path allowlists, and cumulative read budgets.
2. **Four MVP Read-Only Connectors (`v1.5`, Zero Forced Vector DB or Redis)**:
   - **Local Files & Directories** (standard library, jailed read-only roots)
   - **Generic Read-Only HTTP API** (`httpx` + DNS-pinned transport + endpoint/field allowlists)
   - **Milvus REST Read-Only** (lightweight HTTP REST against user-managed Milvus; no `pymilvus` or mandatory local Milvus container)
   - **MySQL Read-Only Views** (least-privilege read-only DB credential, explicit view/table & column allowlist, fixed parameterized bounded pagination, zero arbitrary or model-generated SQL; Python driver subject to ADR-0005 MIT/Apache-2.0 license verification)
3. **Immutable `KnowledgeSnapshot` & Five Authority Tiers (`T1–T5`)**:
   - Record snapshot version strength (`IMMUTABLE`, `CONSISTENT_SNAPSHOT`, `OBSERVED_HASH`, `WEAK`, `UNKNOWN`) and separate `T1` (original authoritative docs), `T2` (human-reviewed standards/FAQs), `T3` (ingested/indexed knowledge), `T4` (runtime retrieved context), and `T5` (final agent answer).
   - Never equate conditional faithfulness against `T4` with authoritative factual correctness against `T1`. Display honest limitation badges (`Runtime Groundedness Only`) and `null` coverage when full enumeration is unsupported.
   - Bind `reference_knowledge_sha256`, `runtime_knowledge_sha256`, and `retrieval_config_sha256` into Cache Key v2 so knowledge or index updates invalidate/bypass cached evaluations.
4. **Governed Test Generation & Mandatory Human Approval**:
   - Ship the lightweight native `UniversalLLMClient` 10-probe generator first (`HUMAN`, `NATIVE_TEMPLATE`, `NATIVE_LLM`), followed by optional isolated Execution-Plane `uv` workers for **Ragas `TestsetGenerator`** and **DeepEval `Synthesizer`** (never installed in the FastAPI Control Plane; subject to ADR-0005 transitive license audit).
   - Store drafts in `EvaluationCandidate` with all 11 provenance groups. Block unapproved generated answers from entering protected `DatasetVersion`s across every ingestion path (generation, import, bulk import, diagnostic suggestions, failure promotion, API).

## Consequences

- Delivers practical RAG knowledge verification and test generation while preserving `< 2 GiB` Developer Edition idle RAM and strict ground-truth governance.
