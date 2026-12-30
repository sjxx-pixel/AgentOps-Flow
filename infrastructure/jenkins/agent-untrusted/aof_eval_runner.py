#!/usr/bin/env python3
"""Platform-owned untrusted-eval worker runner for AgentOpsFlow Option B.

Responsibilities (Execution Plane only — never invoked inside FastAPI Control Plane):
1. Artifact-backed projected dataset fetch (folded from protected_eval_runner.py).
2. Sequential multi-engine execution (`deterministic`, `deepeval`, `promptfoo`)
   preserving the worker memory envelope (`mem_limit`).
3. Dual-track engine versioning:
   - Track 1 (default): pinned `deepeval` in `/opt/aof-pybase` and pinned `promptfoo`
     in `/opt/aof-nodebase`.
   - Track 2 (override): exact semver `X.Y.Z` via `uv run --with deepeval==X.Y.Z`
     or `npx --yes promptfoo@X.Y.Z` with strict `shell=False` list arguments.
4. Runtime version recording, disjoint per-case metric merging, optional `external_trace_id`
   capture, and single canonical composite `eval_report.json` output.
"""

from __future__ import annotations


from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import subprocess  # noqa: F401
import sys
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from aof_eval.common import (  # noqa: E402,F401
    DEEPEVAL_METRIC_ALIASES,
    DEEPEVAL_V2_COMPAT_CONSTRAINTS,
    DEFAULT_SUBPROCESS_TIMEOUT_S,
    HEX64_RE,
    MAX_EVIDENCE_TEXT,
    MAX_FETCH_BYTES,
    MAX_SSE_EVENTS,
    MAX_SUT_RESPONSE_BYTES,
    MAX_TURNS,
    PINNED_VERSIONS,
    SEMVER_RE,
    TRACE_ID_RE,
    UNIT,
    _ASSERTION_KEY,
    _BINARY_PROMPTFOO_METRICS,
    _DEFAULT_SSE_DELTA_EVENTS,
    _DEFAULT_SSE_DONE_EVENTS,
    _DEFAULT_SSE_DONE_SENTINEL,
    _DEFAULT_SSE_ERROR_EVENTS,
    _DOT_PATH_RE,
    _MAX_EXACT_NUMERIC,
    _MAX_INT32,
    _MISSING,
    _NoRedirectHandler,
    _PROMPTFOO_PLUGIN_TO_METRIC,
    _PROMPTFOO_SUITE_TO_METRIC,
    _PinnedHTTPHandler,
    _PinnedHTTPSHandler,
    _SECRET_FIELD_RE,
    _SESSION_FIELD_RE,
    _SSE_EVENT_NAME_RE,
    _STATUS_RANK,
    _SUT_PROTOCOLS,
    _SUT_SSE_KEYS,
    _configured_eval_concurrency,
    _deepeval_metric_skip_reason,
    _detect_package_version,
    _docker_host_alias,
    _engine_subprocess_env,
    _extract_messages_multiturn_plan,
    _extract_multiturn_plan,
    _extract_nonneg_decimal,
    _extract_nonneg_int,
    _extract_usage_telemetry,
    _has_non_system_messages,
    _is_expected_refusal_case,
    _is_local_llm_enabled,
    _is_multiturn_case_dict,
    _jail_output_path,
    _load_llm_config_from_env,
    _nearest_rank_percentile,
    _normalize_tool_calls,
    _resolve_dot_path,
    _truncate_text,
    _validate_sut_destination,
    build_deepeval_command,
    build_promptfoo_command,
    canonical_json,
    evaluate_aof_assertions,
    fetch_projected_inputs,
    materialize_dataset_from_env,
    read_dataset_cases,
    rewrite_docker_loopback_url,
    sha256_canonical,
    six_decimal,
    strict_json_equal,
    validate_semver,
)
from aof_eval.deepeval_engine import (  # noqa: E402,F401
    _DEEPEVAL_HELPER_SCRIPT,
    _canonical_deepeval_metric,
    _parse_deepeval_case_row,
    _run_deepeval_engine,
)
from aof_eval.deterministic_engine import (  # noqa: E402,F401
    _check_deterministic_tools,
    _evaluate_tool_trajectory,
    _match_tool_arguments_1to1,
    _run_deterministic_engine,
    _score_deterministic_observation,
    _tool_call_has_error,
)
from aof_eval.promptfoo_engine import (  # noqa: E402,F401
    _build_probe_payload,
    _build_promptfoo_config,
    _build_promptfoo_suite_tests,
    _build_promptfoo_transform_response,
    _is_promptfoo_runtime_error,
    _parse_promptfoo_named_score,
    _promptfoo_row_metadata,
    _run_promptfoo_engine,
    _score_promptfoo_case_rows,
)
from aof_eval.reporting import (  # noqa: E402,F401
    _merge_multitrial_engine_results,
    compose_composite_report,
    compose_multitrial_report,
)
from aof_eval.sse_stream import (  # noqa: E402,F401
    _SseStreamAccumulator,
    _iter_bounded_sse_lines,
    _normalize_sut_protocol_config,
    _read_and_parse_sse_response,
)
from aof_eval.sut_client import (  # noqa: E402,F401
    _ensure_sut_observation,
    _invoke_http_sut,
    _invoke_multiturn_sut,
    _parse_json_sut_response,
    _populate_sut_observations,
    _scoped_session_id,
)

def load_engines_plan(plan_arg: str | None) -> list[dict[str, Any]]:
    raw = plan_arg or os.environ.get("AOF_EVAL_ENGINES_PLAN_B64") or os.environ.get("AOF_EVAL_ENGINES_PLAN")
    if not raw:
        return [{"provider": "deterministic", "enabled": True, "version": None, "metrics": [], "config": {}}]
    text = raw.strip()
    if not text.startswith("[") and not text.startswith("{"):
        text = base64.b64decode(text.encode("ascii")).decode("utf-8")
    parsed = json.loads(text)
    if isinstance(parsed, dict) and isinstance(parsed.get("engines"), list):
        parsed = parsed["engines"]
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("Invalid engines plan")
    return [p for p in parsed if p.get("enabled", True)]


def run_engines_sequentially(
    plans: list[dict[str, Any]],
    cases: list[dict[str, Any]],
    *,
    allow_external_llm: bool,
    pipeline_run_id: str = "",
    trial_index: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Execute enabled engines strictly sequentially to bound container RSS."""
    sut_observations: dict[str, dict[str, Any]] = {}
    engine_blocks: list[dict[str, Any]] = []
    per_engine_cases: dict[str, dict[str, dict[str, Any]]] = {}

    for plan in plans:
        provider = str(plan["provider"])
        if provider == "deterministic":
            block, results = _run_deterministic_engine(
                plan,
                cases,
                sut_observations,
                allow_external_llm=allow_external_llm,
                pipeline_run_id=pipeline_run_id,
                trial_index=trial_index,
            )
        elif provider == "deepeval":
            block, results = _run_deepeval_engine(
                plan,
                cases,
                sut_observations,
                allow_external_llm=allow_external_llm,
                pipeline_run_id=pipeline_run_id,
                trial_index=trial_index,
                detect_version_fn=_detect_package_version,
            )
        elif provider == "promptfoo":
            block, results = _run_promptfoo_engine(
                plan,
                cases,
                allow_external_llm=allow_external_llm,
                detect_version_fn=_detect_package_version,
            )
        else:
            block = {
                "provider": provider,
                "version": "0.0.0",
                "version_source": "pinned_default",
                "status": "ERROR",
                "config_sha256": sha256_canonical(plan),
                "failure_reason": f"ENGINE_SCHEMA_MISMATCH:unknown_provider:{provider}",
            }
            results = {}
        engine_blocks.append(block)
        per_engine_cases[provider] = results
    return engine_blocks, per_engine_cases, sut_observations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentOpsFlow unified untrusted-eval runner")
    parser.add_argument("--fetch-inputs-only", action="store_true")
    parser.add_argument("--dataset", type=Path, default=Path(".aof_dataset.jsonl"))
    parser.add_argument("--output", type=Path, default=Path("eval_report.json"))
    parser.add_argument("--pipeline-run-id", default=os.environ.get("AOF_PIPELINE_RUN_ID", ""))
    parser.add_argument("--dataset-version-id", default=os.environ.get("AOF_DATASET_VERSION_ID", ""))
    parser.add_argument("--commit-sha", default=os.environ.get("GIT_COMMIT_SHA") or None)
    parser.add_argument("--engines-plan", default=None)
    args = parser.parse_args(argv)

    if args.fetch_inputs_only:
        out = Path(os.environ.get("AOF_DATASET_INPUTS_PATH", str(args.dataset)))
        materialize_dataset_from_env(out)
        return 0

    if not args.dataset.is_file():
        materialize_dataset_from_env(args.dataset)
    cases = read_dataset_cases(args.dataset)
    plans = load_engines_plan(args.engines_plan)
    allow_external = os.environ.get("AOF_ALLOW_EXTERNAL_LLM", "false").lower() == "true"
    total_trials = max(1, int(os.environ.get("AOF_EVAL_TRIALS") or "1"))
    eval_concurrency = max(1, min(16, int(os.environ.get("AOF_EVAL_CONCURRENCY") or "1")))

    if total_trials > 1:
        trial_reports = []
        for t_idx in range(1, total_trials + 1):
            blocks, per_engine_cases, observations = run_engines_sequentially(
                plans,
                cases,
                allow_external_llm=allow_external,
                pipeline_run_id=args.pipeline_run_id,
                trial_index=t_idx,
            )
            trial_reports.append(
                compose_composite_report(
                    pipeline_run_id=args.pipeline_run_id,
                    dataset_version_id=args.dataset_version_id,
                    commit_sha=args.commit_sha,
                    cases=cases,
                    engine_blocks=blocks,
                    per_engine_case_results=per_engine_cases,
                    sut_observations=observations,
                    trial_index=t_idx,
                    total_trials=1,
                )
            )
        report = compose_multitrial_report(trial_reports, eval_concurrency=eval_concurrency)
    else:
        trial_index = int(os.environ.get("AOF_TRIAL_INDEX") or "1")
        blocks, per_engine_cases, observations = run_engines_sequentially(
            plans,
            cases,
            allow_external_llm=allow_external,
            pipeline_run_id=args.pipeline_run_id,
            trial_index=trial_index,
        )
        report = compose_composite_report(
            pipeline_run_id=args.pipeline_run_id,
            dataset_version_id=args.dataset_version_id,
            commit_sha=args.commit_sha,
            cases=cases,
            engine_blocks=blocks,
            per_engine_case_results=per_engine_cases,
            sut_observations=observations,
            trial_index=trial_index,
            total_trials=1,
        )
    target = _jail_output_path(args.output)
    target.write_text(
        json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return int(report["run"]["status"] == "ERROR")


if __name__ == "__main__":
    raise SystemExit(main())
