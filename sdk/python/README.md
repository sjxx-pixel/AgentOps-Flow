# `aof-eval-sdk` — Zero-Dependency Python Local Eval SDK & CLI

Lightweight, zero-external-dependency Python SDK and CLI (`aof eval` & `aof import-failures`) for AgentOpsFlow ([`ADR-0019`](../../docs/decisions/0019-local-eval-sdk-and-self-reported-inner-loop.md), [`ADR-0020`](../../docs/decisions/0020-vendor-neutral-failure-trace-flywheel.md)).

## Install Locally

```bash
pip install -e sdk/python
```

*(Requires Python 3.11+ with zero third-party runtime packages.)*

## 1. Local Inner-Loop Evaluation (`aof eval`)

```python
from aof_eval_sdk import (
    Eval,
    EvalCase,
    TaskOutput,
    ToolCall,
    scorer,
    structured_assertions,
    tool_trajectory,
)

@scorer("non_empty_answer")
def non_empty_answer(ctx):
    answer = (ctx.output or {}).get("answer", "") if isinstance(ctx.output, dict) else ""
    return 1.0 if answer.strip() else 0.0

def run_agent(inp: dict) -> TaskOutput:
    return TaskOutput(
        output={"decision": "REFUND_EXPIRED", "answer": "Orders over 30 days are ineligible."},
        tools=[ToolCall(name="check_order", arguments={"order_id": inp["order_id"]})],
    )

suite = Eval(
    name="refund-local-inner-loop",
    project="demo-app",
    data=[
        EvalCase(
            case_key="refund-45d",
            is_critical=True,
            input={"order_id": "ORD-2048", "order_age_days": 45},
            expected_output={
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"path": ["decision"], "op": "eq", "value": "REFUND_EXPIRED"}],
                }
            },
            expected_tools=[{"name": "check_order", "arguments": {"order_id": "ORD-2048"}}],
        )
    ],
    task=run_agent,
    scorers=[structured_assertions(), tool_trajectory(), non_empty_answer],
)
```

Run locally or push to your local AgentOpsFlow Control Plane (`127.0.0.1` HTTP or zero-port Desktop Named Pipe / UDS):

```bash
# Offline local run only
aof eval ./eval_suite.py

# Push to Desktop zero-port Named Pipe (or loopback http://127.0.0.1:18000)
aof eval ./eval_suite.py --project demo-app --push --pipe auto --token aof_tok_...
```

> **Trust Boundary (`ADR-0019`):** Local SDK submissions receive server-assigned `origin="LOCAL_SDK"` and `trust_level="SELF_REPORTED"`. They render immediately in the Case-by-Case Side-by-Side Diff Workbench with a deterministic `POLICY_PREVIEW`, and can **never** pin a protected Baseline, populate CI cache, or authorize a Release.

## 2. Failure Log Data Flywheel (`aof import-failures`)

Normalize and stage OTLP JSON (`ExportTraceServiceRequest`), OpenInference spans, or JSONL failure logs directly as `DRAFT` `EvaluationCandidate`s (zero Langfuse or tracing server required):

```bash
# Preview normalized, redacted failure records (zero database writes)
aof import-failures ./otlp_failures.json --project demo-app --dataset online-regressions --dry-run --pipe auto

# Stage failed / low-score records as DRAFT candidates for Human Review & Oracle Anchoring
aof import-failures ./otlp_failures.json --project demo-app --dataset online-regressions --max-score 0.5 --pipe auto
```

> **Governance Boundary (`ADR-0020`):** Online outputs and retrieved chunks are stored strictly as `T4/T5` Observation Evidence (`provenance_json.historical_evidence`) with `expected_output_json = null`. Human operators must anchor an Authoritative Oracle or expected assertion in the Console before approving and publishing into an immutable `DatasetVersion`.
