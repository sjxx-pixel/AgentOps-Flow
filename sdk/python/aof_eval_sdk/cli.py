"""`aof eval` local developer inner-loop CLI for Python and TypeScript evaluation suites."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, TextIO

from .models import EvalSuiteResult
from .runner import Eval, run_eval
from .transport import ControlPlaneClient, ControlPlaneError

_HEX_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_JS_TS_SUFFIXES = frozenset({".ts", ".mts", ".cts", ".js", ".mjs", ".cjs"})


def _configure_utf8(stream: TextIO) -> TextIO:
    reconf = getattr(stream, "reconfigure", None)
    if callable(reconf):
        try:
            reconf(encoding="utf-8", errors="replace")
        except (OSError, ValueError, AttributeError):
            pass
    return stream


def _detect_git_revision(cwd: Path) -> tuple[str, str | None]:
    branch = "local"
    sha: str | None = None
    try:
        br_out = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        ).strip()
        if br_out and br_out != "HEAD":
            branch = br_out[:255]
        sha_out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        ).strip()
        if _HEX_SHA_RE.fullmatch(sha_out):
            sha = sha_out
    except (OSError, subprocess.SubprocessError):
        pass
    return branch, sha


def load_python_eval_suites(script_path: Path, suite_filter: str | None = None) -> list[Eval]:
    if not script_path.is_file():
        raise FileNotFoundError(f"Evaluation script not found: {script_path}")
    mod_name = f"_aof_user_eval_{script_path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Unable to load Python module from '{script_path}'")
    module = importlib.util.module_from_spec(spec)
    parent_str = str(script_path.parent.resolve())
    added_path = False
    if parent_str not in sys.path:
        sys.path.insert(0, parent_str)
        added_path = True
    try:
        spec.loader.exec_module(module)
    finally:
        if added_path and parent_str in sys.path:
            sys.path.remove(parent_str)

    found: list[Eval] = []
    seen_ids: set[int] = set()
    for attr_name in dir(module):
        if attr_name.startswith("_"):
            continue
        val = getattr(module, attr_name)
        if isinstance(val, Eval) and id(val) not in seen_ids:
            seen_ids.add(id(val))
            found.append(val)
        elif isinstance(val, (list, tuple)):
            for item in val:
                if isinstance(item, Eval) and id(item) not in seen_ids:
                    seen_ids.add(id(item))
                    found.append(item)

    if suite_filter:
        found = [s for s in found if s.name == suite_filter]
    if not found:
        raise ValueError(
            f"No `Eval(...)` suite found in '{script_path}'"
            + (f" matching --suite '{suite_filter}'" if suite_filter else "")
        )
    return found


def _format_suite_summary(
    res: EvalSuiteResult,
    *,
    console_url: str,
) -> str:
    run_doc = res.report["run"]
    cases = res.report["cases"]
    pass_cnt = sum(1 for c in cases if c["status"] == "PASS")
    fail_cnt = sum(1 for c in cases if c["status"] == "FAIL")
    err_cnt = sum(1 for c in cases if c["status"] == "ERROR")
    lines = [
        f"=== AgentOpsFlow Local Eval: {res.suite_name} [SELF_REPORTED / LOCAL_SDK] ===",
        f"Cases: {pass_cnt}/{len(cases)} PASS | {fail_cnt} FAIL | {err_cnt} ERROR (trials={run_doc['total_trials']})",
    ]
    metrics = run_doc.get("metrics_json") or {}
    if metrics:
        m_parts = [f"{k}={v}" for k, v in sorted(metrics.items()) if v is not None]
        lines.append("Metrics: " + ("  ".join(m_parts) if m_parts else "none"))
    res_parts: list[str] = []
    if run_doc.get("p50_latency_ms") is not None:
        res_parts.append(f"p50={run_doc['p50_latency_ms']}ms")
    if run_doc.get("p95_latency_ms") is not None:
        res_parts.append(f"p95={run_doc['p95_latency_ms']}ms")
    if run_doc.get("prompt_tokens") is not None and run_doc.get("completion_tokens") is not None:
        res_parts.append(
            f"tokens={run_doc['prompt_tokens'] + run_doc['completion_tokens']}"
        )
    if run_doc.get("estimated_cost_usd") is not None:
        res_parts.append(f"cost=${run_doc['estimated_cost_usd']}")
    if res_parts:
        lines.append("Telemetry: " + " | ".join(res_parts))

    for c in cases:
        if c["status"] != "PASS":
            lines.append(f"  [{c['status']}] {c['case_key']}: {c.get('failure_reason') or ''}")

    if res.submission:
        sub = res.submission
        ev = sub.get("eval_run") or {}
        gp = sub.get("gate_preview") or {}
        verdict = gp.get("verdict") or "NONE"
        comp = sub.get("comparability") or "NO_BASELINE"
        lines.append(
            f"Control Plane: run_id={ev.get('id')} origin={ev.get('origin')} trust={ev.get('trust_level')}"
        )
        lines.append(f"Gate Preview: {verdict} (comparability={comp})")
        wb_path = str(sub.get("workbench_path") or "")
        if wb_path:
            base = console_url.rstrip("/")
            lines.append(f"Workbench: {base}{wb_path}" if base else f"Workbench Path: {wb_path}")
        lines.append(
            "Note: LOCAL_SDK runs are SELF_REPORTED inner-loop evidence and cannot pin protected Baselines or authorize Releases."
        )
    return "\n".join(lines)


def _delegate_ts_eval(target: Path, raw_eval_argv: list[str], stdout: TextIO, stderr: TextIO) -> int:
    repo_cli = Path(__file__).resolve().parents[2] / "typescript" / "src" / "cli.mjs"
    cmd = ["node"]
    if target.suffix.lower() in (".ts", ".mts", ".cts"):
        cmd.append("--experimental-strip-types")
    if repo_cli.is_file():
        cmd.extend([str(repo_cli), *raw_eval_argv])
    else:
        cmd = ["npx", "--no-install", "aof-eval", *raw_eval_argv]
    proc = subprocess.run(cmd, shell=False, capture_output=True, text=True, encoding="utf-8")
    if proc.stdout:
        stdout.write(proc.stdout)
    if proc.stderr:
        stderr.write(proc.stderr)
    return proc.returncode


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aof",
        description="AgentOpsFlow local developer inner-loop CLI",
    )
    sub = parser.add_subparsers(dest="command")
    ev = sub.add_parser("eval", help="Execute a local Python or TypeScript Eval suite")
    ev.add_argument("target", help="Path to Python (.py) or TypeScript/JS (.ts/.mjs/.js) eval file")
    ev.add_argument("--suite", default=None, help="Run only the named Eval suite")
    ev.add_argument(
        "--project",
        default=os.environ.get("AOF_PROJECT") or None,
        help="Target Project slug or UUID (overrides suite.project)",
    )
    ev.add_argument("--push", action="store_true", help="Push Wire v1 report to local Control Plane")
    ev.add_argument(
        "--pipe",
        default=None,
        help="Zero-port Desktop IPC Named Pipe / UDS path (or 'auto')",
    )
    ev.add_argument(
        "--api-url",
        default=None,
        help="Loopback Control Plane URL (default http://127.0.0.1:18000)",
    )
    ev.add_argument("--token", default=None, help="Bearer token (aof_tok_... or JWT; defaults to AOF_API_TOKEN)")
    ev.add_argument("--workspace-id", default=None, help="Workspace UUID (auto-discovered when single workspace)")
    ev.add_argument(
        "--console-url",
        default=os.environ.get("AOF_CONSOLE_URL", "http://127.0.0.1:5173"),
        help="Base Console URL for printable Workbench deep-links",
    )
    ev.add_argument("--output", default=None, help="Write Wire v1 JSON report to file")
    ev.add_argument("--trials", type=int, default=None, help="Override trial count (1..5)")
    ev.add_argument("--concurrency", type=int, default=None, help="Override max concurrency (1..16)")
    ev.add_argument("--branch", default=None, help="Override branch name (auto-detected from Git)")
    ev.add_argument("--commit-sha", default=None, help="Override 40/64-hex Git commit SHA")
    ev.add_argument("--base-run-id", default=None, help="Explicit Base EvalRun UUID for comparison preview")
    ev.add_argument(
        "--allow-remote-control-plane",
        action="store_true",
        help="Explicitly permit pushing to a non-loopback Control Plane URL",
    )
    ev.add_argument(
        "--no-fail-on-gate",
        action="store_true",
        help="Do not return exit code 1 when Gate Preview verdict is FAIL or ERROR",
    )

    imp = sub.add_parser(
        "import-failures",
        help="Normalize and stage OTLP JSON, OpenInference, or JSONL failure logs as DRAFT candidates",
    )
    imp.add_argument("source", help="Path to .json (OTLP / OpenInference / array) or .jsonl failure log file")
    imp.add_argument(
        "--project",
        default=os.environ.get("AOF_PROJECT") or None,
        required=not bool(os.environ.get("AOF_PROJECT")),
        help="Target Project slug or UUID",
    )
    imp.add_argument("--dataset", required=True, help="Target Eval Dataset name or UUID")
    imp.add_argument(
        "--format",
        dest="format_hint",
        choices=("auto", "otlp_json", "openinference_json", "jsonl"),
        default="auto",
        help="Log format hint (default: auto)",
    )
    imp.add_argument("--tag", default=None, help="Filter records by tag")
    imp.add_argument("--max-score", default=None, help="Decimal score threshold in [0, 1] (e.g. 0.5)")
    imp.add_argument("--limit", type=int, default=100, help="Maximum records to preview or stage (1..200)")
    imp.add_argument(
        "--include-ok",
        action="store_true",
        help="Include records without explicit failure or low-score markers",
    )
    imp.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview normalized & redacted failure records without writing DRAFT candidates",
    )
    imp.add_argument("--pipe", default=None, help="Zero-port Desktop IPC Named Pipe / UDS path (or 'auto')")
    imp.add_argument("--api-url", default=None, help="Loopback Control Plane URL (default http://127.0.0.1:18000)")
    imp.add_argument("--token", default=None, help="Bearer token (aof_tok_... or JWT; defaults to AOF_API_TOKEN)")
    imp.add_argument("--workspace-id", default=None, help="Workspace UUID")
    imp.add_argument(
        "--allow-remote-control-plane",
        action="store_true",
        help="Explicitly permit pushing to a non-loopback Control Plane URL",
    )
    return parser


def _run_eval_subcommand(
    args: argparse.Namespace,
    raw_eval_argv: list[str],
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    target_path = Path(args.target)
    if target_path.suffix.lower() in _JS_TS_SUFFIXES:
        return _delegate_ts_eval(target_path, raw_eval_argv, stdout, stderr)

    suites = load_python_eval_suites(target_path, suite_filter=args.suite)
    det_branch, det_sha = _detect_git_revision(target_path.parent.resolve())
    branch = args.branch or det_branch
    commit_sha = args.commit_sha if args.commit_sha is not None else det_sha

    client: ControlPlaneClient | None = None
    if args.push or args.pipe or args.api_url:
        client = ControlPlaneClient(
            api_url=args.api_url,
            pipe=args.pipe,
            token=args.token,
            workspace_id=args.workspace_id,
            allow_remote=bool(args.allow_remote_control_plane),
        )

    results: list[EvalSuiteResult] = []
    any_failed = False
    for suite in suites:
        res = run_eval(
            suite,
            client=client,
            project=args.project,
            trials=args.trials,
            max_concurrency=args.concurrency,
            commit_sha=commit_sha,
        )
        if args.push:
            assert client is not None
            sub = client.submit_local_eval(
                res,
                project_ref=args.project,
                branch=branch,
                commit_sha=commit_sha,
                base_eval_run_id=args.base_run_id,
            )
            verdict = (sub.get("gate_preview") or {}).get("verdict")
            if not args.no_fail_on_gate and verdict in ("FAIL", "ERROR"):
                any_failed = True
        if not res.passed:
            any_failed = True
        results.append(res)
        stdout.write(_format_suite_summary(res, console_url=args.console_url) + "\n")

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload: Any = (
            results[0].report
            if len(results) == 1
            else [r.report for r in results]
        )
        out_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return 1 if any_failed else 0


def _run_import_failures_subcommand(
    args: argparse.Namespace,
    stdout: TextIO,
) -> int:
    src_path = Path(args.source)
    if not src_path.is_file():
        raise FileNotFoundError(f"Failure log file not found: {src_path}")
    raw_text = src_path.read_text(encoding="utf-8")
    if not args.project:
        raise ValueError("Target --project slug or UUID is required")

    client = ControlPlaneClient(
        api_url=args.api_url,
        pipe=args.pipe,
        token=args.token,
        workspace_id=args.workspace_id,
        allow_remote=bool(args.allow_remote_control_plane),
    )
    failed_only = not bool(args.include_ok)
    if args.dry_run:
        res = client.parse_failure_logs(
            project_ref=args.project,
            dataset_ref=args.dataset,
            payload=raw_text,
            format_hint=args.format_hint,
            failed_only=failed_only,
            tag=args.tag,
            max_score=args.max_score,
            limit=args.limit,
        )
        stdout.write(
            f"=== AgentOpsFlow Failure Log Preview ({res.get('detected_format')}) ===\n"
            f"Parsed: {res.get('total_parsed')} | Failed/Low-Score: {res.get('failed_count')} | Matched: {res.get('matched_count')}\n"
        )
        for rec in res.get("records") or ():
            skip = f" [SKIP: {rec['skip_reason']}]" if rec.get("skip_reason") else ""
            stdout.write(
                f"  [{rec.get('status')}] {rec.get('record_id')}: {rec.get('failure_summary') or rec.get('name') or 'ready'}{skip}\n"
            )
        return 0

    staged = client.import_failure_logs(
        project_ref=args.project,
        dataset_ref=args.dataset,
        payload=raw_text,
        format_hint=args.format_hint,
        failed_only=failed_only,
        tag=args.tag,
        max_score=args.max_score,
        limit=args.limit,
    )
    cands = staged.get("candidates") or []
    rejected = staged.get("rejected") or []
    stdout.write(
        f"=== AgentOpsFlow Failure Flywheel: Staged {len(cands)} DRAFT Candidate(s) | Rejected {len(rejected)} ===\n"
    )
    for c in cands:
        stdout.write(f"  [DRAFT] {c.get('case_key')} (id={c.get('id')})\n")
    for r in rejected:
        stdout.write(f"  [SKIP]  {r.get('case_key')}: {r.get('reason')}\n")
    stdout.write(
        "Note: Online outputs are stored strictly as T4/T5 Observation Evidence. "
        "Anchor an Authoritative Oracle and complete Human Review in Console before publishing.\n"
    )
    return 0


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out_s = _configure_utf8(sys.stdout if stdout is None else stdout)
    err_s = _configure_utf8(sys.stderr if stderr is None else stderr)
    raw_args = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()
    if not raw_args:
        parser.print_help(out_s)
        return 0
    args = parser.parse_args(raw_args)
    try:
        if args.command == "eval":
            return _run_eval_subcommand(args, raw_args[1:], out_s, err_s)
        if args.command == "import-failures":
            return _run_import_failures_subcommand(args, out_s)
        parser.print_help(out_s)
        return 2
    except (ControlPlaneError, FileNotFoundError, ValueError, OSError) as exc:
        err_s.write(f"[aof {args.command or 'cli'}] {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
