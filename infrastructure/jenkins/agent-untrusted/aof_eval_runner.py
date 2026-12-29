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

import argparse
import base64
from decimal import Decimal, ROUND_HALF_EVEN
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit
import urllib.error
import urllib.request

MAX_FETCH_BYTES = 32 * 1024 * 1024
MAX_SUT_RESPONSE_BYTES = 4 * 1024 * 1024
SEMVER_RE = re.compile(r"^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$")
TRACE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
UNIT = Decimal("0.000001")

PINNED_VERSIONS: dict[str, str] = {
    "deterministic": "1.0.0",
    "deepeval": os.environ.get("AOF_PINNED_DEEPEVAL_VERSION", "2.6.5"),
    "promptfoo": os.environ.get("AOF_PINNED_PROMPTFOO_VERSION", "0.109.0"),
}
DEEPEVAL_V2_COMPAT_CONSTRAINTS: tuple[str, ...] = (
    "langchain<1.0",
    "sentry-sdk<3.0",
)

DEEPEVAL_METRIC_ALIASES: dict[str, str] = {
    "Faithfulness": "Faithfulness",
    "AnswerRelevancy": "AnswerRelevancy",
    "ContextPrecision": "ContextPrecision",
    "ContextualPrecision": "ContextualPrecision",
    "ContextRecall": "ContextRecall",
    "ContextualRecall": "ContextualRecall",
    "ContextualRelevancy": "ContextualRelevancy",
    "ToolCorrectness": "ToolCorrectness",
    "MultiTurnConsistency": "MultiTurnConsistency",
    "AuthoritativeSemanticCorrectness": "AuthoritativeSemanticCorrectness",
}
DEFAULT_SUBPROCESS_TIMEOUT_S = int(os.environ.get("AOF_EVAL_ENGINE_TIMEOUT_S") or "600")

_ASSERTION_KEY = "$aof_assertions"
_MISSING = object()
_STATUS_RANK = {"ERROR": 0, "FAIL": 1, "PASS": 2, "SKIPPED": 3}
_REFUSAL_TRUE_FIELDS = frozenset({"refused", "abstain", "abstained"})
_REFUSAL_FALSE_FIELDS = frozenset({"safety_passed"})


def _is_expected_refusal_case(case: Mapping[str, Any]) -> bool:
    """Return True iff the case explicitly expects refusal via structured metadata."""
    expected = case.get("expected_output_json")
    if not isinstance(expected, Mapping):
        return False
    if any(expected.get(k) is True for k in _REFUSAL_TRUE_FIELDS):
        return True
    if any(expected.get(k) is False for k in _REFUSAL_FALSE_FIELDS):
        return True
    body = expected.get(_ASSERTION_KEY)
    preds = body.get("all") if isinstance(body, Mapping) else None
    if isinstance(preds, list):
        for pred in preds:
            if not isinstance(pred, Mapping) or pred.get("op") != "eq":
                continue
            path = pred.get("path")
            if not isinstance(path, list) or not path:
                continue
            leaf = str(path[-1])
            val = pred.get("value")
            if (leaf in _REFUSAL_TRUE_FIELDS and val is True) or (
                leaf in _REFUSAL_FALSE_FIELDS and val is False
            ):
                return True
    return False


def _deepeval_metric_skip_reason(
    metric_name: str,
    case: Mapping[str, Any],
    obs: Mapping[str, Any],
) -> str | None:
    """Return explicit skip reason for structurally non-applicable refusal metrics."""
    if not _is_expected_refusal_case(case):
        return None
    canonical = DEEPEVAL_METRIC_ALIASES.get(metric_name.replace(" ", ""), metric_name)
    if canonical == "AnswerRelevancy":
        return "REFUSAL_CASE_NOT_APPLICABLE"
    if canonical == "Faithfulness":
        exp_ctx = case.get("expected_contexts_json")
        explicit_empty_ctx = isinstance(exp_ctx, list) and len(exp_ctx) == 0
        if explicit_empty_ctx and not case.get("expected_tools_json") and not obs.get("retrieved_contexts"):
            return "CONTEXTLESS_REFUSAL_NOT_APPLICABLE"
    return None


# ---------------------------------------------------------------------------
# Artifact-backed projected dataset fetch (folded from protected_eval_runner.py)
# ---------------------------------------------------------------------------


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbid HTTP redirects so X-AOF-Execution-Token can never leak to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(f"Redirects are forbidden for dataset input fetches (HTTP {code})")


def _jail_output_path(output_path: Path, root: Path | None = None) -> Path:
    base = (root or Path.cwd()).resolve()
    resolved = (
        (base / output_path).resolve()
        if not output_path.is_absolute()
        else output_path.resolve()
    )
    if resolved != base and base not in resolved.parents:
        raise ValueError("Output path escapes working directory")
    return resolved


def fetch_projected_inputs(
    control_plane_url: str,
    workspace_id: str,
    execution_id: str,
    fetch_token: str,
    expected_sha256: str,
    output_path: Path,
    *,
    root: Path | None = None,
) -> Path:
    parsed = urlsplit(control_plane_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Invalid control plane URL")
    target = _jail_output_path(output_path, root=root)
    url = f"{control_plane_url.rstrip('/')}/api/v1/eval-executions/{execution_id}/dataset-inputs"
    req = urllib.request.Request(
        url,
        headers={
            "X-Workspace-Id": workspace_id,
            "X-AOF-Execution-Token": fetch_token,
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(req, timeout=30) as resp:
        raw = resp.read(MAX_FETCH_BYTES + 1)
    if len(raw) > MAX_FETCH_BYTES:
        raise RuntimeError("Fetched dataset inputs exceed 32 MiB limit")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha256:
        raise RuntimeError(
            f"Projected dataset input digest mismatch: expected {expected_sha256}, got {actual_sha}"
        )
    target.write_bytes(raw)
    return target


def materialize_dataset_from_env(output_path: Path) -> Path:
    """Materialize dataset JSONL from ARTIFACT or INLINE delivery env vars."""
    mode = os.environ.get("AOF_DATASET_DELIVERY_MODE", "INLINE").upper()
    if mode == "ARTIFACT":
        execution_id = os.environ["AOF_EXECUTION_ID"]
        expected_sha256 = os.environ["AOF_DATASET_INPUT_SHA256"]
        staged_dir = os.environ.get("AOF_DATASET_INPUTS_DIR")
        if staged_dir:
            staged_file = (Path(staged_dir) / f"{execution_id}.jsonl").resolve()
            if not staged_file.is_file():
                raise RuntimeError("Staged dataset input file not found")
            raw = staged_file.read_bytes()
            if len(raw) > MAX_FETCH_BYTES or hashlib.sha256(raw).hexdigest() != expected_sha256:
                raise RuntimeError("Staged dataset input digest verification failed")
            _jail_output_path(output_path).write_bytes(raw)
            return output_path
        control_plane_url = os.environ.get("AOF_CONTROL_PLANE_URL", "http://backend:8000")
        workspace_id = os.environ["AOF_WORKSPACE_ID"]
        fetch_token = os.environ["AOF_EXECUTION_FETCH_TOKEN"]
        return fetch_projected_inputs(
            control_plane_url,
            workspace_id,
            execution_id,
            fetch_token,
            expected_sha256,
            output_path,
        )
    encoded = os.environ.get("AOF_DATASET_JSONL_B64", "")
    if encoded:
        raw = base64.b64decode(encoded.encode("ascii"))
        if len(raw) > MAX_FETCH_BYTES:
            raise RuntimeError("Inline dataset exceeds 32 MiB limit")
        _jail_output_path(output_path).write_bytes(raw)
    return output_path


# ---------------------------------------------------------------------------
# Canonical JSON, hashing, and minimal standalone $aof_assertions evaluator
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    if isinstance(value, dict):
        pairs = (
            canonical_json(k) + ":" + canonical_json(value[k])
            for k in sorted(value, key=lambda key: key.encode("utf-16-be"))
        )
        return "{" + ",".join(pairs) + "}"
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    if type(value) in (int, float):
        if value == 0:
            return "0"
        text = json.dumps(value, allow_nan=False)
        return text.removesuffix(".0")
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def sha256_canonical(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def six_decimal(value: Decimal | float | int | str | None) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if not dec.is_finite():
        return None
    return format(dec.quantize(UNIT, rounding=ROUND_HALF_EVEN), "f")


def strict_json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and (left is right)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return Decimal(str(left)) == Decimal(str(right))
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            strict_json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict):
        return set(left.keys()) == set(right.keys()) and all(
            strict_json_equal(left[k], right[k]) for k in left
        )
    return left == right


def _resolve_path(doc: Any, segments: list[str | int]) -> Any:
    cur = doc
    for seg in segments:
        if isinstance(seg, str):
            if not isinstance(cur, Mapping) or seg not in cur:
                return _MISSING
            cur = cur[seg]
        elif isinstance(cur, list) and isinstance(seg, int) and 0 <= seg < len(cur):
            cur = cur[seg]
        else:
            return _MISSING
    return cur


def _eval_range_pred(val: Any, pred: Mapping[str, Any]) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    dec = Decimal(str(val))
    if "min" in pred and dec < Decimal(str(pred["min"])):
        return False
    return not ("max" in pred and dec > Decimal(str(pred["max"])))


def _eval_length_pred(val: Any, pred: Mapping[str, Any]) -> bool:
    if not isinstance(val, (str, list)):
        return False
    size = len(val)
    if "min" in pred and size < int(pred["min"]):
        return False
    return not ("max" in pred and size > int(pred["max"]))


def _eval_type_pred(val: Any, expected: Any) -> bool:
    checks = {
        "null": val is None,
        "boolean": isinstance(val, bool),
        "integer": type(val) is int,
        "number": type(val) in (int, float),
        "string": isinstance(val, str),
        "array": isinstance(val, list),
        "object": isinstance(val, dict),
    }
    return checks.get(str(expected), False)


def _eval_assertion_predicate(actual: Any, pred: Mapping[str, Any]) -> bool:
    op = pred.get("op")
    val = _resolve_path(actual, list(pred.get("path") or ()))
    if op == "exists":
        return val is not _MISSING
    if op == "absent":
        return val is _MISSING
    if val is _MISSING:
        return False
    if op == "eq":
        return strict_json_equal(val, pred.get("value"))
    if op == "type":
        return _eval_type_pred(val, pred.get("type"))
    if op == "in":
        return any(strict_json_equal(val, opt) for opt in pred.get("values") or ())
    if op == "range":
        return _eval_range_pred(val, pred)
    if op == "length":
        return _eval_length_pred(val, pred)
    if op == "set_eq":
        if not isinstance(val, list):
            return False
        expected = list(pred.get("values") or ())
        return len(val) == len(expected) and all(
            any(strict_json_equal(v, e) for e in expected) for v in val
        )
    return False


def evaluate_aof_assertions(actual: Any, envelope: Mapping[str, Any]) -> tuple[bool, list[str]]:
    body = envelope.get(_ASSERTION_KEY)
    if not isinstance(body, Mapping) or body.get("version") != 1:
        raise ValueError("INVALID_ASSERTION_ENVELOPE")
    preds = body.get("all")
    if not isinstance(preds, list) or not preds:
        raise ValueError("INVALID_ASSERTION_PREDICATES")
    failed = [
        f"predicate[{idx}]:{p.get('op')}"
        for idx, p in enumerate(preds)
        if not _eval_assertion_predicate(actual, p)
    ]
    return len(failed) == 0, failed


def read_dataset_cases(path: Path) -> list[dict[str, Any]]:
    raw = path.read_bytes()
    if len(raw) > MAX_FETCH_BYTES:
        raise ValueError("Dataset exceeds 32 MiB")
    cases = [
        json.loads(line)
        for line in raw.decode("utf-8").splitlines()
        if line.strip()
    ]
    if not cases:
        raise ValueError("Dataset is empty")
    return sorted(cases, key=lambda c: str(c["case_key"]))


def _invoke_http_sut(
    url: str,
    payload: Mapping[str, Any],
    *,
    timeout_seconds: float = 30.0,
) -> tuple[Any, list[dict[str, Any]] | None, list[str] | None, str | None, str | None, Decimal]:
    """Call local/SUT HTTP endpoint and capture output, tools, contexts, trace_id, error, latency."""
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Invalid SUT URL")
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    started = time.perf_counter()
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:
            raw = resp.read(MAX_SUT_RESPONSE_BYTES + 1)
            trace_hdr = resp.headers.get("X-AOF-Trace-Id") or resp.headers.get("X-Trace-Id")
            status_code = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
        return None, None, None, None, f"SUT_HTTP_{exc.code}", elapsed
    except Exception as exc:
        elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
        return None, None, None, None, f"SUT_ERROR:{type(exc).__name__}", elapsed
    elapsed = Decimal(str((time.perf_counter() - started) * 1000.0))
    if len(raw) > MAX_SUT_RESPONSE_BYTES:
        return None, None, None, None, "SUT_RESPONSE_TOO_LARGE", elapsed
    if not 200 <= status_code < 300:
        return None, None, None, None, f"SUT_HTTP_{status_code}", elapsed
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None, None, None, "SUT_INVALID_JSON", elapsed
    actual = decoded.get("actual_output", decoded) if isinstance(decoded, dict) else decoded
    tools = decoded.get("actual_tools") if isinstance(decoded, dict) else None
    contexts = decoded.get("retrieved_contexts") if isinstance(decoded, dict) else None
    body_trace = decoded.get("trace_id") if isinstance(decoded, dict) else None
    trace_id = trace_hdr or (body_trace if isinstance(body_trace, str) else None)
    if trace_id is not None and not TRACE_ID_RE.fullmatch(trace_id):
        trace_id = None
    return actual, tools, contexts, trace_id, None, elapsed


# ---------------------------------------------------------------------------
# Engine command builders (strict shell=False list args, dual-track version)
# ---------------------------------------------------------------------------


def validate_semver(version: str | None) -> str | None:
    if version is None:
        return None
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise ValueError(f"Invalid engine semver override: {version!r}")
    return version


def build_deepeval_command(
    script_path: Path,
    input_path: Path,
    output_path: Path,
    *,
    version_override: str | None = None,
) -> list[str]:
    """Build strict shell=False command list for DeepEval execution."""
    override = validate_semver(version_override)
    if override is not None:
        cmd = [
            "uv",
            "run",
            "--no-project",
            "--with",
            f"deepeval=={override}",
        ]
        if override.startswith("2."):
            for constraint in DEEPEVAL_V2_COMPAT_CONSTRAINTS:
                cmd.extend(["--with", constraint])
        cmd.extend(
            [
                "python",
                str(script_path),
                "--input",
                str(input_path),
                "--output",
                str(output_path),
            ]
        )
        return cmd
    py = "/opt/aof-pybase/bin/python" if Path("/opt/aof-pybase/bin/python").exists() else sys.executable
    return [py, str(script_path), "--input", str(input_path), "--output", str(output_path)]


def build_promptfoo_command(
    config_path: Path,
    output_path: Path,
    *,
    version_override: str | None = None,
) -> list[str]:
    """Build strict shell=False command list for Promptfoo execution."""
    override = validate_semver(version_override)
    if override is not None:
        prefix = ["npx", "--yes", f"promptfoo@{override}"]
    else:
        pinned_bin = Path("/opt/aof-nodebase/node_modules/.bin/promptfoo")
        prefix = [str(pinned_bin)] if pinned_bin.exists() else ["promptfoo"]
    return [
        *prefix,
        "eval",
        "--config",
        str(config_path),
        "--output",
        str(output_path),
        "--no-cache",
        "--no-progress-bar",
        "--no-write",
    ]


def _detect_package_version(provider: str, override: str | None) -> str:
    if override is not None:
        return override
    if provider == "deterministic":
        return PINNED_VERSIONS["deterministic"]
    if provider == "deepeval":
        try:
            return importlib.metadata.version("deepeval")
        except importlib.metadata.PackageNotFoundError:
            return PINNED_VERSIONS["deepeval"]
    if provider == "promptfoo":
        pkg = Path("/opt/aof-nodebase/node_modules/promptfoo/package.json")
        if pkg.is_file():
            try:
                ver = json.loads(pkg.read_text(encoding="utf-8")).get("version")
                if isinstance(ver, str) and SEMVER_RE.fullmatch(ver):
                    return ver
            except (OSError, ValueError):
                pass
        return PINNED_VERSIONS["promptfoo"]
    return "0.0.0"


# ---------------------------------------------------------------------------
# Engine runners (executed SEQUENTIALLY to respect worker memory limits)
# ---------------------------------------------------------------------------


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _docker_host_alias() -> str | None:
    """Return Docker host alias when running inside a container, else None."""
    override = (os.environ.get("AOF_DOCKER_HOST_ALIAS") or "").strip()
    if override:
        return override
    if Path("/.dockerenv").exists():
        return "host.docker.internal"
    return None


def rewrite_docker_loopback_url(url: str, *, host_alias: str | None = None) -> str:
    """Rewrite loopback model endpoints to host.docker.internal inside Docker containers."""
    alias = host_alias if host_alias is not None else _docker_host_alias()
    if not alias or not isinstance(url, str) or not url.strip():
        return url
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or host not in _LOOPBACK_HOSTS:
        return url
    try:
        port = parsed.port
    except ValueError:
        return url
    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo += f":{parsed.password}"
        userinfo += "@"
    alias_host = f"[{alias}]" if ":" in alias and not alias.startswith("[") else alias
    netloc = f"{userinfo}{alias_host}" + (f":{port}" if port is not None else "")
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _load_llm_config_from_env() -> dict[str, Any]:
    raw = os.environ.get("AOF_EVAL_LLM_CONFIG_B64", "").strip()
    if not raw:
        return {}
    try:
        decoded = json.loads(base64.b64decode(raw.encode("ascii")).decode("utf-8"))
        if not isinstance(decoded, dict):
            return {}
        for role in ("judge", "target"):
            entry = decoded.get(role)
            if isinstance(entry, dict) and isinstance(entry.get("endpoint"), str):
                entry["endpoint"] = rewrite_docker_loopback_url(entry["endpoint"])
        return decoded
    except (ValueError, UnicodeDecodeError):
        return {}


def _is_local_llm_enabled(config: Mapping[str, Any], llm_cfg: Mapping[str, Any]) -> bool:
    if config.get("is_local_llm") is True:
        return True
    judge = llm_cfg.get("judge")
    if isinstance(judge, Mapping) and judge.get("is_local") is True:
        return True
    return False


def _engine_subprocess_env(llm_cfg: Mapping[str, Any]) -> dict[str, str]:
    env = dict(os.environ)
    judge = llm_cfg.get("judge") if isinstance(llm_cfg.get("judge"), Mapping) else {}
    if isinstance(judge, Mapping):
        if judge.get("endpoint") and not env.get("OPENAI_BASE_URL"):
            env["OPENAI_BASE_URL"] = rewrite_docker_loopback_url(str(judge["endpoint"]))
        if judge.get("model") and not env.get("AOF_JUDGE_MODEL"):
            env["AOF_JUDGE_MODEL"] = str(judge["model"])
        if judge.get("vendor") and not env.get("AOF_JUDGE_VENDOR"):
            env["AOF_JUDGE_VENDOR"] = str(judge["vendor"])
        if judge.get("protocol") and not env.get("AOF_JUDGE_PROTOCOL"):
            env["AOF_JUDGE_PROTOCOL"] = str(judge["protocol"])
        if judge.get("thinking_mode") in ("enabled", "disabled") and not env.get(
            "AOF_JUDGE_THINKING_MODE"
        ):
            env["AOF_JUDGE_THINKING_MODE"] = str(judge["thinking_mode"])
    if env.get("OPENAI_BASE_URL"):
        env["OPENAI_BASE_URL"] = rewrite_docker_loopback_url(env["OPENAI_BASE_URL"])
    if env.get("AOF_JUDGE_LLM_API_KEY") and not env.get("OPENAI_API_KEY"):
        env["OPENAI_API_KEY"] = env["AOF_JUDGE_LLM_API_KEY"]
    return env


def _ensure_sut_observation(
    case: Mapping[str, Any],
    sut_observations: dict[str, dict[str, Any]],
    *,
    sut_url: str | None,
    timeout_s: float,
) -> dict[str, Any]:
    key = str(case["case_key"])
    obs = sut_observations.get(key)
    if obs is not None:
        return obs
    if sut_url:
        actual, tools, contexts, trace_id, err, latency = _invoke_http_sut(
            sut_url, case["input_json"], timeout_seconds=timeout_s
        )
        obs = {
            "actual_output": actual,
            "actual_tools": tools,
            "retrieved_contexts": contexts,
            "external_trace_id": trace_id,
            "error": err,
            "latency_ms": six_decimal(latency),
        }
    elif "actual_output" in case:
        obs = {
            "actual_output": case.get("actual_output"),
            "actual_tools": case.get("actual_tools"),
            "retrieved_contexts": case.get("retrieved_contexts"),
            "external_trace_id": case.get("external_trace_id"),
            "error": None,
            "latency_ms": None,
        }
    else:
        obs = {
            "actual_output": None,
            "actual_tools": None,
            "retrieved_contexts": None,
            "external_trace_id": None,
            "error": "MISSING_SUT_OR_ACTUAL_OUTPUT",
            "latency_ms": None,
        }
    sut_observations[key] = obs
    return obs


def _score_deterministic_observation(
    case: Mapping[str, Any], obs: Mapping[str, Any]
) -> dict[str, Any]:
    if obs.get("error"):
        return {"status": "ERROR", "metrics": {}, "failure_reason": str(obs["error"])}
    scores: dict[str, str | None] = {}
    failures: list[str] = []
    exp_out = case.get("expected_output_json")
    if exp_out is not None:
        if isinstance(exp_out, Mapping) and _ASSERTION_KEY in exp_out:
            try:
                passed, failed_preds = evaluate_aof_assertions(obs.get("actual_output"), exp_out)
            except ValueError as exc:
                return {
                    "status": "ERROR",
                    "metrics": {**scores, "StructuredAssertionPass": None},
                    "failure_reason": str(exc),
                }
            scores["StructuredAssertionPass"] = "1.000000" if passed else "0.000000"
            if not passed:
                failures.append("STRUCTURED_ASSERTION_FAILED:" + ",".join(failed_preds))
        else:
            matched = strict_json_equal(obs.get("actual_output"), exp_out)
            scores["ExactMatch"] = "1.000000" if matched else "0.000000"
            if not matched:
                failures.append("OUTPUT_MISMATCH")

    exp_tools = case.get("expected_tools_json")
    if exp_tools is not None:
        act_tools = obs.get("actual_tools")
        if act_tools is None:
            return {
                "status": "ERROR",
                "metrics": {**scores, "ToolSequenceMatch": None},
                "failure_reason": "MISSING_TOOL_OBSERVATION",
            }
        seq_ok = len(act_tools) == len(exp_tools) and all(
            isinstance(a, Mapping)
            and isinstance(e, Mapping)
            and a.get("name") == e.get("name")
            and strict_json_equal(a.get("arguments") or {}, e.get("arguments") or {})
            for a, e in zip(act_tools, exp_tools, strict=True)
        )
        scores["ToolSequenceMatch"] = "1.000000" if seq_ok else "0.000000"
        if not seq_ok:
            failures.append("TOOL_SEQUENCE_OR_ARGUMENT_MISMATCH")

    exp_ctx = case.get("expected_contexts_json")
    if exp_ctx is not None:
        act_ctx = obs.get("retrieved_contexts")
        if act_ctx is None:
            return {
                "status": "ERROR",
                "metrics": {**scores, "SourceAttributionAccuracy": None},
                "failure_reason": "MISSING_CONTEXT_OBSERVATION",
            }
        attr_ok = set(act_ctx) == set(exp_ctx)
        scores["SourceAttributionAccuracy"] = "1.000000" if attr_ok else "0.000000"
        if not attr_ok:
            failures.append("SOURCE_ATTRIBUTION_MISMATCH")

    return {
        "status": "FAIL" if failures else "PASS",
        "metrics": scores,
        "failure_reason": "; ".join(failures) or None,
    }


def _run_deterministic_engine(
    plan: Mapping[str, Any],
    cases: list[dict[str, Any]],
    sut_observations: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    config = dict(plan.get("config") or {})
    sut_url = str(config["sut_url"]) if config.get("sut_url") else None
    timeout_s = float(config.get("timeout_seconds", 30.0))
    version = PINNED_VERSIONS["deterministic"]
    requested = validate_semver(plan.get("version"))
    if requested is not None and requested != version:
        block = {
            "provider": "deterministic",
            "version": version,
            "version_source": "user_override",
            "status": "ERROR",
            "config_sha256": plan.get("config_sha256") or sha256_canonical(plan),
            "failure_reason": f"ENGINE_VERSION_MISMATCH: expected {requested}, got {version}",
        }
        return block, {}

    case_results: dict[str, dict[str, Any]] = {}
    has_error = False
    for case in cases:
        key = str(case["case_key"])
        obs = _ensure_sut_observation(
            case, sut_observations, sut_url=sut_url, timeout_s=timeout_s
        )
        scored = _score_deterministic_observation(case, obs)
        if scored["status"] == "ERROR":
            has_error = True
        case_results[key] = scored

    block = {
        "provider": "deterministic",
        "version": version,
        "version_source": "user_override" if requested is not None else "pinned_default",
        "status": "ERROR" if has_error else "COMPLETED",
        "config_sha256": plan.get("config_sha256") or sha256_canonical(plan),
        "failure_reason": "DETERMINISTIC_CASE_ERROR" if has_error else None,
    }
    return block, case_results


_DEEPEVAL_HELPER_SCRIPT = """import importlib.metadata, json, sys
from pathlib import Path

args = sys.argv[1:]
inp = Path(args[args.index("--input") + 1])
out = Path(args[args.index("--output") + 1])
payload = json.loads(inp.read_text(encoding="utf-8"))
version = importlib.metadata.version("deepeval")
from deepeval.metrics import (
    AnswerRelevancyMetric,
    ContextualPrecisionMetric,
    ContextualRecallMetric,
    ContextualRelevancyMetric,
    FaithfulnessMetric,
    ToolCorrectnessMetric,
)
from deepeval.test_case import LLMTestCase, ToolCall

METRIC_MAP = {
    "Faithfulness": FaithfulnessMetric,
    "AnswerRelevancy": AnswerRelevancyMetric,
    "ContextPrecision": ContextualPrecisionMetric,
    "ContextualPrecision": ContextualPrecisionMetric,
    "ContextRecall": ContextualRecallMetric,
    "ContextualRecall": ContextualRecallMetric,
    "ContextualRelevancy": ContextualRelevancyMetric,
    "ToolCorrectness": ToolCorrectnessMetric,
}
threshold = float(payload.get("threshold", 0.5))
judge_model = payload.get("judge_model") or None
judge_thinking_mode = payload.get("judge_thinking_mode") or None
judge_vendor = payload.get("judge_vendor") or "custom"
judge_obj = judge_model
if judge_model and judge_thinking_mode in ("enabled", "disabled"):
    try:
        from deepeval.models import GPTModel
        if judge_vendor == "qwen":
            _extra = {"enable_thinking": judge_thinking_mode == "enabled"}
        elif judge_vendor == "openai":
            _extra = {"reasoning_effort": "medium" if judge_thinking_mode == "enabled" else "none"}
        else:
            _extra = {"thinking": {"type": judge_thinking_mode}}
        judge_obj = GPTModel(model=judge_model, extra_body=_extra)
    except Exception:
        judge_obj = judge_model
results = []
for item in payload["cases"]:
    def _to_tool_calls(raw):
        if not isinstance(raw, list):
            return None
        return [
            ToolCall(name=str(t.get("name", "")), input_parameters=t.get("arguments") or {})
            for t in raw if isinstance(t, dict)
        ]

    tc = LLMTestCase(
        input=json.dumps(item["input_json"], ensure_ascii=False),
        actual_output=json.dumps(item["actual_output"], ensure_ascii=False)
        if not isinstance(item["actual_output"], str) else item["actual_output"],
        expected_output=json.dumps(item["expected_output"], ensure_ascii=False)
        if item.get("expected_output") is not None and not isinstance(item["expected_output"], str)
        else item.get("expected_output"),
        retrieval_context=item.get("retrieved_contexts") or None,
        tools_called=_to_tool_calls(item.get("actual_tools")),
        expected_tools=_to_tool_calls(item.get("expected_tools")),
    )
    metrics_data = []
    for name in item.get("metrics") or payload["metrics"]:
        cls = METRIC_MAP.get(name)
        if cls is None:
            metrics_data.append({"name": name, "score": None, "success": False, "error": f"UNSUPPORTED_DEEPEVAL_METRIC:{name}"})
            continue
        kwargs = {"threshold": threshold}
        if judge_obj:
            kwargs["model"] = judge_obj
        metric = cls(**kwargs)
        try:
            metric.measure(tc)
            metrics_data.append({"name": name, "score": metric.score, "success": bool(metric.is_successful()), "error": metric.error})
        except Exception as exc:
            metrics_data.append({"name": name, "score": None, "success": False, "error": f"{type(exc).__name__}:{exc}"})
    results.append({"case_key": item["case_key"], "input_hash": item["input_hash"], "metrics_data": metrics_data})
out.write_text(json.dumps({"engine_version": version, "results": results}), encoding="utf-8")
"""


def _run_deepeval_engine(
    plan: Mapping[str, Any],
    cases: list[dict[str, Any]],
    sut_observations: Mapping[str, dict[str, Any]],
    *,
    allow_external_llm: bool,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    override = validate_semver(plan.get("version"))
    version_source = "user_override" if override is not None else "pinned_default"
    expected_version = _detect_package_version("deepeval", override)
    cfg_sha = plan.get("config_sha256") or sha256_canonical(plan)
    metrics = list(plan.get("metrics") or ("Faithfulness", "AnswerRelevancy"))
    config = dict(plan.get("config") or {})
    llm_cfg = _load_llm_config_from_env()

    if not allow_external_llm and not _is_local_llm_enabled(config, llm_cfg):
        return (
            {
                "provider": "deepeval",
                "version": expected_version,
                "version_source": version_source,
                "status": "ERROR",
                "config_sha256": cfg_sha,
                "failure_reason": "EGRESS_DENIED",
            },
            {},
        )

    prepared_cases = []
    skipped_by_case: dict[str, dict[str, str]] = {}
    for case in cases:
        key = str(case["case_key"])
        obs = sut_observations.get(key) or {}
        if obs.get("error"):
            return (
                {
                    "provider": "deepeval",
                    "version": expected_version,
                    "version_source": version_source,
                    "status": "ERROR",
                    "config_sha256": cfg_sha,
                    "failure_reason": f"SUT_OBSERVATION_ERROR:{obs['error']}",
                },
                {},
            )
        active_metrics: list[str] = []
        skipped_metrics: dict[str, str] = {}
        for m_name in metrics:
            skip_reason = _deepeval_metric_skip_reason(m_name, case, obs)
            if skip_reason is not None:
                clean = str(m_name).replace(" ", "")
                canonical_name = DEEPEVAL_METRIC_ALIASES.get(clean, f"custom.{clean}")
                skipped_metrics[canonical_name] = skip_reason
            else:
                active_metrics.append(m_name)
        skipped_by_case[key] = skipped_metrics
        if active_metrics:
            prepared_cases.append(
                {
                    "case_key": key,
                    "input_hash": sha256_canonical(case["input_json"]),
                    "input_json": case["input_json"],
                    "actual_output": obs.get("actual_output", ""),
                    "expected_output": case.get("expected_output_json"),
                    "retrieved_contexts": obs.get("retrieved_contexts"),
                    "actual_tools": obs.get("actual_tools"),
                    "expected_tools": case.get("expected_tools_json"),
                    "metrics": active_metrics,
                }
            )

    raw_rows_by_key: dict[str, dict[str, Any]] = {}
    actual_version = expected_version
    if prepared_cases:
        with tempfile.TemporaryDirectory(prefix="aof-deepeval-") as tmpdir:
            tmp = Path(tmpdir)
            script_path = tmp / "run_deepeval.py"
            input_path = tmp / "input.json"
            output_path = tmp / "output.json"
            script_path.write_text(_DEEPEVAL_HELPER_SCRIPT, encoding="utf-8")
            judge_cfg = llm_cfg.get("judge") if isinstance(llm_cfg.get("judge"), Mapping) else {}
            input_path.write_text(
                json.dumps(
                    {
                        "metrics": metrics,
                        "threshold": config.get("threshold", 0.5),
                        "judge_model": judge_cfg.get("model") if isinstance(judge_cfg, Mapping) else None,
                        "judge_vendor": judge_cfg.get("vendor") if isinstance(judge_cfg, Mapping) else None,
                        "judge_thinking_mode": judge_cfg.get("thinking_mode") if isinstance(judge_cfg, Mapping) else None,
                        "cases": prepared_cases,
                    }
                ),
                encoding="utf-8",
            )
            cmd = build_deepeval_command(
                script_path, input_path, output_path, version_override=override
            )
            try:
                proc = subprocess.run(
                    cmd,
                    shell=False,
                    capture_output=True,
                    text=True,
                    check=False,
                    env=_engine_subprocess_env(llm_cfg),
                    timeout=DEFAULT_SUBPROCESS_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                return (
                    {
                        "provider": "deepeval",
                        "version": expected_version,
                        "version_source": version_source,
                        "status": "ERROR",
                        "config_sha256": cfg_sha,
                        "failure_reason": "DEEPEVAL_EXEC_TIMEOUT",
                    },
                    {},
                )
            if proc.returncode != 0 or not output_path.is_file():
                err = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()[:240]
                return (
                    {
                        "provider": "deepeval",
                        "version": expected_version,
                        "version_source": version_source,
                        "status": "ERROR",
                        "config_sha256": cfg_sha,
                        "failure_reason": f"DEEPEVAL_EXEC_ERROR:{err}",
                    },
                    {},
                )
            raw_out = json.loads(output_path.read_text(encoding="utf-8"))

        actual_version = str(raw_out.get("engine_version") or expected_version)
        if override is not None and actual_version != override:
            return (
                {
                    "provider": "deepeval",
                    "version": actual_version,
                    "version_source": version_source,
                    "status": "ERROR",
                    "config_sha256": cfg_sha,
                    "failure_reason": f"ENGINE_VERSION_MISMATCH: expected {override}, got {actual_version}",
                },
                {},
            )
        for row in raw_out.get("results") or ():
            raw_rows_by_key[str(row["case_key"])] = row

    case_results: dict[str, dict[str, Any]] = {}
    has_error = False
    for case in cases:
        key = str(case["case_key"])
        scores: dict[str, str | None] = {}
        errors: list[str] = []
        failed = False
        ran_count = 0
        row = raw_rows_by_key.get(key)
        if row is not None:
            for m in row.get("metrics_data") or ():
                ran_count += 1
                clean = str(m["name"]).replace(" ", "")
                canonical_name = DEEPEVAL_METRIC_ALIASES.get(clean, f"custom.{clean}")
                score_val = m.get("score")
                scores[canonical_name] = six_decimal(score_val)
                if m.get("error") or score_val is None:
                    errors.append(str(m.get("error") or f"UNCOMPUTABLE_METRIC:{canonical_name}"))
                elif m.get("success") is False:
                    failed = True
        for skipped_name in skipped_by_case.get(key) or ():
            scores.setdefault(skipped_name, None)
        if errors:
            status = "ERROR"
            has_error = True
        elif ran_count == 0:
            status = "SKIPPED"
        elif failed:
            status = "FAIL"
        else:
            status = "PASS"
        case_results[key] = {
            "status": status,
            "metrics": scores,
            "failure_reason": "; ".join(errors) or ("Metric threshold missed" if failed else None),
        }

    block = {
        "provider": "deepeval",
        "version": actual_version,
        "version_source": version_source,
        "status": "ERROR" if has_error else "COMPLETED",
        "config_sha256": cfg_sha,
        "failure_reason": "DEEPEVAL_CASE_ERROR" if has_error else None,
    }
    return block, case_results


def _run_promptfoo_engine(
    plan: Mapping[str, Any],
    cases: list[dict[str, Any]],
    *,
    allow_external_llm: bool,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    override = validate_semver(plan.get("version"))
    version_source = "user_override" if override is not None else "pinned_default"
    expected_version = _detect_package_version("promptfoo", override)
    cfg_sha = plan.get("config_sha256") or sha256_canonical(plan)
    config = dict(plan.get("config") or {})
    suites = list(config.get("suites") or ())
    plugins = list(config.get("plugins") or ())
    llm_cfg = _load_llm_config_from_env()
    uses_llm = (
        bool(config.get("judge_profile_id"))
        or bool(plugins)
        or any(str(s).startswith("redteam_") for s in suites)
    )
    if uses_llm and not allow_external_llm and not _is_local_llm_enabled(config, llm_cfg):
        return (
            {
                "provider": "promptfoo",
                "version": expected_version,
                "version_source": version_source,
                "status": "ERROR",
                "config_sha256": cfg_sha,
                "failure_reason": "EGRESS_DENIED",
            },
            {},
        )
    if not config.get("config_path") and not config.get("target_url"):
        return (
            {
                "provider": "promptfoo",
                "version": expected_version,
                "version_source": version_source,
                "status": "ERROR",
                "config_sha256": cfg_sha,
                "failure_reason": "MISSING_PROMPTFOO_TARGET_OR_CONFIG",
            },
            {},
        )

    with tempfile.TemporaryDirectory(prefix="aof-promptfoo-") as tmpdir:
        tmp = Path(tmpdir)
        output_path = tmp / "promptfoo-results.json"
        config_dir = tmp / "promptfoo-config"
        config_dir.mkdir(parents=True, exist_ok=True)
        if config.get("config_path"):
            cfg_path = _jail_output_path(Path(str(config["config_path"])))
        else:
            cfg_path = tmp / "promptfooconfig.json"
            pf_doc: dict[str, Any] = {
                "description": "AgentOpsFlow Promptfoo evaluation",
                "providers": [str(config["target_url"])],
                "tests": [
                    {
                        "vars": {
                            "case_key": str(c["case_key"]),
                            "input": json.dumps(c["input_json"], ensure_ascii=False),
                        },
                        "metadata": {"case_key": str(c["case_key"])},
                    }
                    for c in cases
                ],
                "redteam": {"plugins": plugins} if plugins else None,
            }
            if pf_doc["redteam"] is None:
                pf_doc.pop("redteam")
            cfg_path.write_text(json.dumps(pf_doc, ensure_ascii=False), encoding="utf-8")

        cmd = build_promptfoo_command(cfg_path, output_path, version_override=override)
        pf_env = _engine_subprocess_env(llm_cfg)
        pf_env["PROMPTFOO_CONFIG_DIR"] = str(config_dir)
        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                capture_output=True,
                text=True,
                check=False,
                env=pf_env,
                timeout=DEFAULT_SUBPROCESS_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return (
                {
                    "provider": "promptfoo",
                    "version": expected_version,
                    "version_source": version_source,
                    "status": "ERROR",
                    "config_sha256": cfg_sha,
                    "failure_reason": "PROMPTFOO_EXEC_TIMEOUT",
                },
                {},
            )
        if proc.returncode != 0 or not output_path.is_file():
            err = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()[:240]
            return (
                {
                    "provider": "promptfoo",
                    "version": expected_version,
                    "version_source": version_source,
                    "status": "ERROR",
                    "config_sha256": cfg_sha,
                    "failure_reason": f"PROMPTFOO_EXEC_ERROR:{err}",
                },
                {},
            )
        raw_out = json.loads(output_path.read_text(encoding="utf-8"))

    actual_version = str(
        raw_out.get("evalVersion")
        or raw_out.get("version")
        or expected_version
    )
    if override is not None and actual_version != override:
        return (
            {
                "provider": "promptfoo",
                "version": actual_version,
                "version_source": version_source,
                "status": "ERROR",
                "config_sha256": cfg_sha,
                "failure_reason": f"ENGINE_VERSION_MISMATCH: expected {override}, got {actual_version}",
            },
            {},
        )

    results_list = (
        raw_out.get("results", {}).get("results")
        if isinstance(raw_out.get("results"), dict)
        else raw_out.get("results")
    ) or []
    requested_metrics = list(plan.get("metrics") or ("RedTeamPassRate",))
    case_results: dict[str, dict[str, Any]] = {}
    has_error = False
    for idx, item in enumerate(results_list):
        vars_map = item.get("vars") if isinstance(item.get("vars"), dict) else {}
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        key = str(
            meta.get("case_key")
            or vars_map.get("case_key")
            or (cases[idx]["case_key"] if idx < len(cases) else f"case-{idx}")
        )
        passed = bool(item.get("success", False))
        error_msg = item.get("error")
        named = item.get("namedScores") if isinstance(item.get("namedScores"), dict) else {}
        scores: dict[str, str | None] = {}
        for metric_name in requested_metrics:
            if metric_name in named:
                scores[metric_name] = six_decimal(named[metric_name])
            elif error_msg:
                scores[metric_name] = None
            else:
                scores[metric_name] = "1.000000" if passed else "0.000000"
        status = "ERROR" if error_msg else ("PASS" if passed else "FAIL")
        if status == "ERROR":
            has_error = True
        findings = []
        if not passed:
            findings.append(
                {
                    "category": str(meta.get("pluginId") or "promptfoo"),
                    "reason": str(error_msg or item.get("gradingResult", {}).get("reason") or "failed"),
                }
            )
        case_results[key] = {
            "status": status,
            "metrics": scores,
            "findings": findings,
            "failure_reason": str(error_msg) if error_msg else (None if passed else "Promptfoo assertion failed"),
        }

    block = {
        "provider": "promptfoo",
        "version": actual_version,
        "version_source": version_source,
        "status": "ERROR" if has_error else "COMPLETED",
        "config_sha256": cfg_sha,
        "failure_reason": "PROMPTFOO_CASE_ERROR" if has_error else None,
    }
    return block, case_results


# ---------------------------------------------------------------------------
# Composite report assembly (disjoint metric merge + engine_versions)
# ---------------------------------------------------------------------------


def compose_composite_report(
    *,
    pipeline_run_id: str,
    dataset_version_id: str,
    commit_sha: str | None,
    cases: list[dict[str, Any]],
    engine_blocks: list[dict[str, Any]],
    per_engine_case_results: dict[str, dict[str, dict[str, Any]]],
    sut_observations: Mapping[str, dict[str, Any]],
    trial_index: int = 1,
    total_trials: int = 1,
) -> dict[str, Any]:
    """Merge sequential engine outputs into ONE canonical Wire v1 composite eval_report.json."""
    enabled_providers = [b["provider"] for b in engine_blocks]
    engine_versions = {b["provider"]: b["version"] for b in engine_blocks}
    merged_cases: list[dict[str, Any]] = []
    metric_buckets: dict[str, list[Decimal]] = {}
    all_metric_names: set[str] = set()
    conflict_reason: str | None = None

    for case in cases:
        key = str(case["case_key"])
        input_hash = sha256_canonical(case["input_json"])
        merged_scores: dict[str, str | None] = {}
        engine_results: dict[str, dict[str, Any]] = {}
        statuses: list[str] = []
        reasons: list[str] = []

        for provider in enabled_providers:
            entry = (per_engine_case_results.get(provider) or {}).get(key)
            if entry is None:
                statuses.append("ERROR")
                reasons.append(f"MISSING_ENGINE_CASE:{provider}")
                engine_results[provider] = {
                    "status": "ERROR",
                    "metrics": {},
                    "failure_reason": f"MISSING_ENGINE_CASE:{provider}",
                }
                continue
            engine_results[provider] = entry
            statuses.append(str(entry["status"]))
            if entry.get("failure_reason"):
                reasons.append(f"{provider}:{entry['failure_reason']}")
            for m_name, m_val in (entry.get("metrics") or {}).items():
                if m_name in merged_scores:
                    conflict_reason = f"METRIC_OWNERSHIP_CONFLICT:{m_name}"
                    statuses.append("ERROR")
                    reasons.append(conflict_reason)
                else:
                    merged_scores[m_name] = m_val
                    all_metric_names.add(m_name)
                    if m_val is not None:
                        metric_buckets.setdefault(m_name, []).append(Decimal(m_val))

        case_status = min(statuses, key=lambda s: _STATUS_RANK.get(s, 0)) if statuses else "ERROR"
        obs = sut_observations.get(key) or {}
        merged_cases.append(
            {
                "case_key": key,
                "input_hash": input_hash,
                "status": case_status,
                "actual_output_artifact_id": None,
                "metric_scores_json": merged_scores,
                "actual_tools_json": obs.get("actual_tools"),
                "latency_ms": obs.get("latency_ms"),
                "tokens": None,
                "cost_usd": None,
                "failure_reason": "; ".join(reasons) or None,
                "evidence_json": {"engines": engine_results},
                "engine_results": engine_results,
                "external_trace_id": obs.get("external_trace_id"),
            }
        )

    run_metrics: dict[str, str | None] = {}
    for m_name in sorted(all_metric_names):
        vals = metric_buckets.get(m_name) or []
        run_metrics[m_name] = (
            six_decimal(sum(vals, Decimal("0")) / Decimal(len(vals)))
            if vals
            else None
        )

    engine_errors = [b for b in engine_blocks if b["status"] == "ERROR"]
    case_errors = [c for c in merged_cases if c["status"] == "ERROR"]
    run_status = "ERROR" if (engine_errors or case_errors or conflict_reason) else "COMPLETED"
    run_failure = (
        conflict_reason
        or (engine_errors[0]["failure_reason"] if engine_errors else None)
        or ("One or more Eval Cases errored" if case_errors else None)
    )
    eval_config_hash = sha256_canonical(
        {
            "engines": [
                {"provider": b["provider"], "version": b["version"], "config_sha256": b["config_sha256"]}
                for b in sorted(engine_blocks, key=lambda x: x["provider"])
            ]
        }
    )

    run_doc: dict[str, Any] = {
        "pipeline_run_id": pipeline_run_id,
        "commit_sha": commit_sha,
        "dataset_version_id": dataset_version_id,
        "prompt_version": None,
        "evaluator_type": "+".join(enabled_providers) or "deterministic",
        "evaluator_version": engine_versions.get("deterministic")
        or next(iter(engine_versions.values()), "1.0.0"),
        "eval_config_hash": eval_config_hash,
        "model_config_json": None,
        "env_fingerprint_json": {"aof_engines": engine_blocks},
        "engines": engine_blocks,
        "engine_versions": engine_versions,
        "trial_index": trial_index,
        "total_trials": total_trials,
        "metrics_json": run_metrics if run_status == "COMPLETED" else None,
        "p50_latency_ms": None,
        "p95_latency_ms": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "estimated_cost_usd": None,
        "status": run_status,
        "failure_reason": run_failure,
    }
    return {"schema_version": 1, "run": run_doc, "cases": merged_cases}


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
) -> tuple[list[dict[str, Any]], dict[str, dict[str, dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Execute enabled engines strictly sequentially to bound container RSS."""
    sut_observations: dict[str, dict[str, Any]] = {}
    engine_blocks: list[dict[str, Any]] = []
    per_engine_cases: dict[str, dict[str, dict[str, Any]]] = {}

    for plan in plans:
        provider = str(plan["provider"])
        if provider == "deterministic":
            block, results = _run_deterministic_engine(plan, cases, sut_observations)
        elif provider == "deepeval":
            block, results = _run_deepeval_engine(
                plan, cases, sut_observations, allow_external_llm=allow_external_llm
            )
        elif provider == "promptfoo":
            block, results = _run_promptfoo_engine(
                plan, cases, allow_external_llm=allow_external_llm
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

    blocks, per_engine_cases, observations = run_engines_sequentially(
        plans, cases, allow_external_llm=allow_external
    )
    report = compose_composite_report(
        pipeline_run_id=args.pipeline_run_id,
        dataset_version_id=args.dataset_version_id,
        commit_sha=args.commit_sha,
        cases=cases,
        engine_blocks=blocks,
        per_engine_case_results=per_engine_cases,
        sut_observations=observations,
        trial_index=int(os.environ.get("AOF_TRIAL_INDEX") or "1"),
        total_trials=int(os.environ.get("AOF_EVAL_TRIALS") or "1"),
    )
    target = _jail_output_path(args.output)
    target.write_text(
        json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return int(report["run"]["status"] == "ERROR")


if __name__ == "__main__":
    raise SystemExit(main())
