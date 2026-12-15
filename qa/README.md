# Platform Internal R&D QA & Independent Judge Verification (`qa/`)

> **Construction Target A** — Internal engineering quality assurance for AgentOpsFlow's generic evaluation components (`templates/evaluations/universal_llm_judge.py`, deterministic verifiers, and `backend/app/domains/quality_gates/engine.py`).
> Strictly separated from customer-facing Control Plane governance ([`ADR-0011`](../docs/decisions/0011-platform-independent-verification-and-anti-gaming.md), [`platform-qa-verification-contract.md`](../docs/testing/platform-qa-verification-contract.md)).

## Physical Isolation Rules (Mandatory)

1. **Open splits only inside this repository**:
   - `qa/benchmarks/development/` — Open Development Set for authoring Rubrics, parsers, and assertions.
   - `qa/benchmarks/regression/` — Open Regression Set for preserving historical fixes and retired sanitized fixtures.
2. **NEVER store sealed splits or signing keys inside this repository**:
   - `HOLDOUT`, `UNSEEN_PROJECT`, `ADVERSARIAL` cases/adjudications and Ed25519 private signing keys MUST live in an **external private repository / restricted host directory** outside the Coding Agent workspace.
   - Run `python -m qa.platform_qa init-sealed-workspace --target-dir <EXTERNAL_DIR>` from an independent QA principal environment (the CLI refuses any path inside the development repository).
3. **Zero customer release authority (`PQA-18`)**:
   - Signed Platform QA reports always carry `"certificate_scope": "PLATFORM_INTERNAL_QA_ONLY"` and `"grants_customer_project_release_authority": false`. Passing Platform QA never auto-qualifies any customer `Project` for protected production gates.

## CLI Quick Reference

```bash
# 1. Verify physical isolation & split disjointness (PQA-01, PQA-02)
python -m qa.platform_qa check-isolation --dev-repo . \
  --manifest qa/benchmarks/development/manifest.json \
  --manifest qa/benchmarks/regression/manifest.json

# 2. Scan all generic core files for anti-gaming redlines (PQA-04, PQA-15)
python -m qa.platform_qa scan-redlines --dev-repo . --all-core \
  --manifest qa/benchmarks/development/manifest.json \
  --manifest qa/benchmarks/regression/manifest.json

# 3. Validate a 10-root-cause & 6-point generalization fix dossier (PQA-07, PQA-08)
python -m qa.platform_qa validate-fix --dev-repo . --dossier qa/templates/fix_dossier_template.json

# 4. Initialize an external physically isolated sealed workspace (outside dev repo!)
python -m qa.platform_qa init-sealed-workspace --dev-repo . --target-dir /path/outside/repo/aof-sealed-qa

# 5. Retire a disclosed hidden family to public regression (PQA-03)
python -m qa.platform_qa retire-family \
  --sealed-manifest /path/outside/repo/aof-sealed-qa/holdout/manifest.json \
  --public-regression-dir qa/benchmarks/regression \
  --family-id <business_case_group_id> \
  --approver <qa_lead> --approval-id <ticket_id> --reason "<audit reason>" \
  --replenishment-cases /path/outside/repo/new_cases.jsonl \
  --replenishment-adjudications /path/outside/repo/new_adjs.jsonl

# 6. Independently verify an Ed25519-signed QA report & recompute metrics (PQA-18, PQA-20)
python -m qa.platform_qa verify-report \
  --report report.json --public-key /path/outside/repo/aof-sealed-qa/signing/pqa_signing_public.pem \
  --observations observations.json --manifest /path/outside/repo/aof-sealed-qa/holdout/manifest.json \
  --dev-repo . --preset STANDARD_PRODUCTION
```
