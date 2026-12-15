"""Isolated candidate Judge subprocess worker (P0-03, P1-13, P1-14).

Receives ONLY sanitized per-case prompt/payload, Judge profile, and explicit decoding
parameters over stdin JSON. Has ZERO access to adjudications, sealed split paths, or
Ed25519 signing keys. Reuses `universal_llm_judge._score` directly for V2.
"""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any

import httpx

_ALLOWED_DECODING_KEYS = frozenset({"temperature", "top_p", "seed", "max_tokens"})


def validate_decoding_params(decoding_params: dict[str, Any]) -> dict[str, Any]:
    """Reject unsupported decoding parameters rather than silently ignoring them (P1-13)."""
    unknown = sorted(set(decoding_params) - _ALLOWED_DECODING_KEYS)
    if unknown:
        raise ValueError(f"Unsupported decoding_params keys: {unknown}")
    return dict(decoding_params)


class _DecodingInjectingTransport(httpx.BaseTransport):
    """Wraps a transport to inject frozen decoding_params into outgoing LLM request JSON (P1-13)."""

    def __init__(self, inner: httpx.BaseTransport, decoding_params: dict[str, Any]):
        self._inner = inner
        self._decoding = validate_decoding_params(decoding_params)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._decoding and request.content:
            body = json.loads(request.content.decode("utf-8"))
            if isinstance(body, dict):
                if "generationConfig" in body and isinstance(body["generationConfig"], dict):
                    if "temperature" in self._decoding:
                        body["generationConfig"]["temperature"] = self._decoding["temperature"]
                    if "top_p" in self._decoding:
                        body["generationConfig"]["topP"] = self._decoding["top_p"]
                    if "seed" in self._decoding:
                        body["generationConfig"]["seed"] = self._decoding["seed"]
                    if "max_tokens" in self._decoding:
                        body["generationConfig"]["maxOutputTokens"] = self._decoding["max_tokens"]
                else:
                    body.update(self._decoding)
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers = dict(request.headers)
                headers["content-length"] = str(len(raw))
                request = httpx.Request(
                    request.method, request.url, headers=headers, content=raw
                )
        return self._inner.handle_request(request)


_ALLOWED_NON_V2_VERDICTS = frozenset({"PASS", "FAIL", "UNKNOWN"})


def _load_universal_llm_judge() -> Any:
    repo_root = Path(__file__).resolve().parents[2]
    templates_eval_dir = str(repo_root / "templates" / "evaluations")
    if templates_eval_dir not in sys.path:
        sys.path.insert(0, templates_eval_dir)
    import universal_llm_judge as ulj  # type: ignore[import-not-found]

    return ulj


def _parse_non_v2_judge_response(
    text: str,
    unfence: Any,
    pass_threshold: Decimal,
) -> tuple[str, str | None]:
    parsed = json.loads(unfence(text), parse_float=Decimal, parse_int=Decimal)
    if not isinstance(parsed, dict):
        raise ValueError("Invalid judge JSON object")
    score_raw = parsed.get("score")
    score_dec: Decimal | None = None
    if score_raw is not None:
        score_dec = Decimal(str(score_raw))
        if not score_dec.is_finite() or not (Decimal("0") <= score_dec <= Decimal("1")):
            raise ValueError("Invalid judge score")
    verdict_raw = parsed.get("verdict")
    if verdict_raw is not None:
        verdict = str(verdict_raw)
        if verdict not in _ALLOWED_NON_V2_VERDICTS:
            raise ValueError(f"Unsupported verdict: {verdict!r}")
    elif score_dec is not None:
        verdict = "PASS" if score_dec >= pass_threshold else "FAIL"
    else:
        raise ValueError("Missing verdict and score")
    raw_score = (
        format(score_dec.quantize(Decimal("0.000001")), "f")
        if score_dec is not None
        else None
    )
    return verdict, raw_score


def _fill_missing_usage(
    usage: list[dict[str, Any]],
    prompt_tokens: int | None,
    completion_tokens: int | None,
    latency_ms: int | None,
) -> tuple[int | None, int | None, int | None]:
    if not usage:
        return prompt_tokens, completion_tokens, latency_ms
    last = usage[-1]
    return (
        last.get("prompt_tokens") if prompt_tokens is None else prompt_tokens,
        last.get("completion_tokens") if completion_tokens is None else completion_tokens,
        last.get("latency_ms") if latency_ms is None else latency_ms,
    )


def execute_judge_call(
    *,
    variant: str,
    profile: dict[str, Any],
    system: str,
    payload: dict[str, Any],
    decoding_params: dict[str, Any],
    pass_threshold: Decimal = Decimal("0.5"),
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Execute one candidate Judge call via universal_llm_judge with frozen decoding params."""
    validated_decoding = validate_decoding_params(decoding_params)
    ulj = _load_universal_llm_judge()

    usage: list[dict[str, Any]] = []
    base_transport = transport if transport is not None else httpx.HTTPTransport()
    eff_transport: httpx.BaseTransport | None = (
        _DecodingInjectingTransport(base_transport, validated_decoding)
        if validated_decoding
        else transport
    )
    client = ulj.UniversalLLMClient(
        dict(profile),
        api_key=api_key,
        role="judge",
        transport=eff_transport,
        usage_records=usage,
    )
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    latency_ms: int | None = None
    try:
        if variant == "V2":
            # P1-14: Reuse production universal_llm_judge._score directly (zero duplicated parser/rounding!).
            score = ulj._score(
                client,
                "Assess how directly and completely the answer addresses the question.",
                question=payload["question"],
                answer=payload["answer"],
            )
            verdict = "PASS" if score >= pass_threshold else "FAIL"
            raw_score: str | None = format(score, "f")
            prompt_tokens, completion_tokens, latency_ms = _fill_missing_usage(
                usage, prompt_tokens, completion_tokens, latency_ms
            )
        else:
            user_text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            text, prompt_tokens, completion_tokens, latency_ms = client.complete(
                system, user_text, json_mode=True
            )
            verdict, raw_score = _parse_non_v2_judge_response(
                text, ulj._unfence, pass_threshold
            )
        return {
            "verdict": verdict,
            "raw_score": raw_score,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "latency_ms": latency_ms,
            "succeeded": True,
            "error_code": None,
            "failure_reason": None,
        }
    except Exception as exc:
        prompt_tokens, completion_tokens, latency_ms = _fill_missing_usage(
            usage, prompt_tokens, completion_tokens, latency_ms
        )
        return {
            "verdict": "ERROR",
            "raw_score": None,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "latency_ms": latency_ms,
            "succeeded": False,
            "error_code": type(exc).__name__,
            "failure_reason": str(exc),
        }


def _run_once(request: dict[str, Any]) -> dict[str, Any]:
    return execute_judge_call(
        variant=str(request["variant"]),
        profile=dict(request["profile"]),
        system=str(request["system"]),
        payload=request["payload"],
        decoding_params=dict(request.get("decoding_params") or {}),
        pass_threshold=Decimal(str(request.get("pass_threshold", "0.5"))),
    )


def main() -> int:
    raw = sys.stdin.read()
    req = json.loads(raw)
    resp = _run_once(req)
    sys.stdout.write(json.dumps(resp, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
