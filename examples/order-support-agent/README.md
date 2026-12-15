# Order Support Agent

This is AgentOpsFlow's local demo Project for Pytest and JUnit import, Eval Dataset replay, Quality Gate comparison, and staging Release health checks. The FastAPI Agent pairs a small policy knowledge base with deterministic intent routing and in-memory order tools. The demo trusts the supplied `user_id` as a fixture identity. Use only synthetic data.

From the AgentOpsFlow root, run `python scripts/init_demo_repo.py`. The seeder prints the path and three commit SHAs. Register that independent local Git repository in AgentOpsFlow and select a branch. Leave `AGENT_PROFILE` unset when exercising seeded revisions.

| Branch | Pytest | Evaluation behavior |
| --- | --- | --- |
| `main` | Passes | Healthy routing, retrieval and refund normalization |
| `regressed-ai` | Passes | Reduced retrieval depth and incorrect refund arguments fail critical Eval Cases |
| `failing-unit-test` | Fails | A readiness HTTP 503 produces a JUnit failure |

## Run with staged dependencies

Use Python 3.12+ with the packages in `requirements.txt` available. From the example or seeded repository root:

```sh
python -m pytest -q --junitxml=junit.xml
python -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

Send `{"query":"Where is ORD-1001?","user_id":"alice"}` to `POST /chat`. Add `conversation_history` with user and assistant messages to exercise follow-ups. `GET /health` and `GET /ready` report the version and behavior profile.

The default mock mode uses no external model. Optional interactive classification uses the fixed OpenAI-compatible chat completions endpoint when both `LLM_MODE=openai_compatible` and `OPENAI_API_KEY` are set. `OPENAI_MODEL` selects the model. The offline evaluator always requests mock execution.

## Run the Eval Dataset

```sh
python -m eval.run_eval --dataset eval/dataset_v1.jsonl --output eval_report.json --pipeline-run-id 11111111-1111-4111-8111-111111111111 --dataset-version-id 22222222-2222-4222-8222-222222222222
```

Use the scheduled Pipeline Run and Dataset Version IDs when importing into AgentOpsFlow. Pass the selected full SHA via `--commit-sha`. Set `AGENT_PROFILE=regressed` locally to compare profiles without switching branches, or pass `--base-url http://127.0.0.1:8080` to evaluate a running mock Agent. For other HTTP targets, configure mock execution on that service before submitting the dataset. The report includes exact decimal scores and per-case evidence. Rubric failures remain in the report for the Quality Gate and yield a successful evaluator exit. Execution errors yield an ERROR report and a nonzero exit.

## Exercise health failure and Rollback

The Dockerfile runs the Agent as UID 10001 on port 8080. For an offline BuildKit build, stage the base image locally and place Linux Python 3.12 wheels for the dependencies in a `wheelhouse/` directory in the build context. Build with `docker build --network=none -t order-support-agent .`. If publishing a port for local testing, bind it to loopback.

Mount a writable volume at `/var/lib/order-support` and set `DEMO_DATA_DIR` to that path. The first successful probe creates `order-support.marker` and returns its SHA-256 in the `X-Demo-Data-Marker` header. Set `DEMO_FORCE_UNHEALTHY=1` on the candidate Release to make both probes return HTTP 503. Once the healthy image is restored without that setting, compare the marker header with the original healthy probe to verify that the volume survived.
