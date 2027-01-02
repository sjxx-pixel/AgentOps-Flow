# `@agentopsflow/eval-sdk` — Zero-Dependency TypeScript / Node.js Local Eval SDK

Lightweight, zero-external-dependency ES module SDK and `aof-eval` CLI for rapid local AI Agent evaluation against AgentOpsFlow ([`ADR-0019`](../../docs/decisions/0019-local-eval-sdk-and-self-reported-inner-loop.md)).

## Requirements

- Node.js `>= 20.0.0` (Node.js `22.6+` supports running `.ts` files directly via `--experimental-strip-types`).
- Zero third-party runtime dependencies.

## Quick Example

```ts
import {
  defineEval,
  scorer,
  structuredAssertions,
  toolTrajectory,
} from './sdk/typescript/src/index.mjs'

const hasAnswer = scorer('has_answer', ({ output }) =>
  typeof output?.answer === 'string' && output.answer.trim().length > 0 ? 1 : 0,
)

export default defineEval({
  name: 'refund-ts-inner-loop',
  project: 'demo-app',
  data: [
    {
      case_key: 'refund-45d',
      is_critical: true,
      input: { order_id: 'ORD-2048', order_age_days: 45 },
      expected_output: {
        $aof_assertions: {
          version: 1,
          all: [{ op: 'eq', path: ['decision'], value: 'REFUND_EXPIRED' }],
        },
      },
      expected_tools: [{ name: 'check_order', arguments: { order_id: 'ORD-2048' } }],
    },
  ],
  task: async (input) => ({
    output: { decision: 'REFUND_EXPIRED', answer: `Order ${input.order_id} exceeds 30 days.` },
    tools: [{ name: 'check_order', arguments: { order_id: input.order_id } }],
  }),
  scorers: [structuredAssertions(), toolTrajectory(), hasAnswer],
})
```

Run via `node` (or via `aof eval ./refund.eval.ts`, which delegates automatically):

```bash
# Local execution
node --experimental-strip-types sdk/typescript/src/cli.mjs ./refund.eval.ts

# Push Wire v1 results to local Control Plane (loopback HTTP or Desktop Named Pipe / UDS)
node --experimental-strip-types sdk/typescript/src/cli.mjs ./refund.eval.ts \
  --project demo-app --push --pipe auto --token aof_tok_...
```

## Testing

```bash
cd sdk/typescript
npm test
```

> **Trust Boundary (`ADR-0019`):** All pushed runs are tagged server-side as `origin="LOCAL_SDK"` and `trust_level="SELF_REPORTED"` for fast Side-by-Side Diff iteration only; protected Baselines and Releases always require an isolated CI Pipeline Run.
