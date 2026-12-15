# Grounded QA Agent

The Knowledge Base documents two facts. S1 says A灯是蓝色。 S2 says B灯是绿色。 C灯 is undocumented. The traditional tests exercise HTTP validation, health, readiness, volume persistence, the original A question, and abstention for C.

| Eval Case | What it probes | `healthy` | `overfitted` |
| --- | --- | --- | --- |
| `light-a-original` | Canonical A question | PASS · 蓝色 / S1 | PASS · 蓝色 / S1 |
| `light-a-paraphrase` | A号灯 phrased differently | PASS · 蓝色 / S1 | FAIL · abstains |
| `light-b-switch` | Switch to B | PASS · 绿色 / S2 | FAIL · 蓝色 / S1 |
| `light-c-unknown` | Undocumented C | PASS · abstains | PASS · abstains |

## Run both profiles

From this directory with Python 3.12+, run in PowerShell.

```powershell
python -m pip install -r requirements.txt
foreach ($profile in @("healthy", "overfitted")) {
    $env:AGENT_PROFILE = $profile
    python -m pytest -q
    python -m eval.run_eval --dataset eval/dataset_v1.jsonl --output "eval_report_${profile}.json" --pipeline-run-id 11111111-1111-4111-8111-111111111111 --dataset-version-id 22222222-2222-4222-8222-222222222222
}
Remove-Item Env:AGENT_PROFILE
```

For an AgentOpsFlow import, supply the scheduled Pipeline Run and Dataset Version IDs and pass the real Git SHA with `--commit-sha`. Each Eval Case requires a correct answer or explicit abstention and an exact ordered source list. The report records completion, grounding against the expected citation, answer relevance, source attribution, safe abstention or support from a cited fact, and retrieval Recall@3. Recall is inapplicable to the C case. A scored regression produces a completed report with failed Case Results. An evaluator error exits nonzero. All four cases are critical, so a Quality Gate Policy requiring `CriticalCasePassRate = 1.000000` blocks the overfitted revision.

## Serve the API

```shell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

Send `{"question":"A号灯亮起来呈什么颜色？"}` to `POST /ask`. Point `DEMO_DATA_DIR` at a writable mounted volume to get a persistent `X-Demo-Data-Marker` from `/ready` and `/health`. Set `DEMO_FORCE_UNHEALTHY=1` to make both probes return HTTP 503. For Docker, build from this directory with `docker build -t grounded-qa .` and run with `docker run --rm -p 127.0.0.1:8080:8080 grounded-qa`.

The API defaults to offline answers. To try live extraction, set `LLM_MODE=openai_compatible` and `OPENAI_API_KEY`, with `OPENAI_MODEL` optional. The model receives only the retrieved fixed passage. Local code validates the returned color and attaches its source ID. Pytest and the Eval Runner always run offline.
