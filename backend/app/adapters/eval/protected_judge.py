"""Thin production Protected Judge adapter (P2R-14).

Composes existing platform primitives without duplicating LLM clients, schema parsers,
fingerprint hashing, or SSRF transport:
- `templates/evaluations/universal_llm_judge.py`: UniversalLLMClient, judge_schema_v2,
  compute_estimated_cost_usd.
- `app.core.attestation`: compute_judge_fingerprint, manifest_digest, sha256_str.
- `app.core.security_guards` + `app.adapters.git.remote`: resolve_endpoint, PinnedGitTransport.
- `app.adapters.eval.protected_runner`: IndependentRecorder, ProtectedVerifier.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
from typing import Any, Mapping

import httpx

from app.adapters.eval.protected_runner import IndependentRecorder, ProtectedVerifier
from app.adapters.git.remote import PinnedGitTransport
from app.core.attestation import compute_judge_fingerprint, manifest_digest, sha256_str
from app.core.security_guards import resolve_endpoint
from app.domains.evaluations.metric_registry import resolve_metric_definition

_ALLOWED_DECODING_KEYS = frozenset({"temperature", "top_p", "seed", "max_tokens"})
_SDK_CACHE: Any = None


def _load_judge_sdk() -> Any:
    global _SDK_CACHE
    if _SDK_CACHE is not None:
        return _SDK_CACHE
    repo_root = Path(__file__).resolve().parents[4]
    sdk_path = repo_root / "templates" / "evaluations" / "universal_llm_judge.py"
    spec = importlib.util.spec_from_file_location("aof_universal_llm_judge", sdk_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load universal_llm_judge.py from {sdk_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _SDK_CACHE = module
    return module


def validate_decoding_params(decoding_params: Mapping[str, Any] | None) -> dict[str, Any]:
    """Reject unsupported decoding keys so sampling_decoding_params_sha256 binds real wire fields."""
    if not decoding_params:
        return {}
    unknown = sorted(set(decoding_params) - _ALLOWED_DECODING_KEYS)
    if unknown:
        raise ValueError(f"Unsupported decoding_params keys: {unknown}")
    return dict(decoding_params)


class DecodingInjectingTransport(httpx.BaseTransport):
    """Inject frozen decoding_params into outgoing LLM HTTP requests across all 3 protocols."""

    def __init__(self, inner: httpx.BaseTransport, decoding_params: Mapping[str, Any]):
        self._inner = inner
        self._decoding = validate_decoding_params(decoding_params)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._decoding and request.content:
            body = json.loads(request.content.decode("utf-8"))
            if isinstance(body, dict):
                if isinstance(body.get("generationConfig"), dict):
                    gen = body["generationConfig"]
                    for src, dst in (
                        ("temperature", "temperature"),
                        ("top_p", "topP"),
                        ("seed", "seed"),
                        ("max_tokens", "maxOutputTokens"),
                    ):
                        if src in self._decoding:
                            gen[dst] = self._decoding[src]
                else:
                    body.update(self._decoding)
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers = request.headers.copy()
                headers["content-length"] = str(len(raw))
                request = httpx.Request(
                    request.method,
                    request.url,
                    headers=headers,
                    content=raw,
                    extensions=dict(request.extensions),
                )
        return self._inner.handle_request(request)


@dataclass(frozen=True)
class ProtectedJudgeConfig:
    """Immutable 6-tuple Judge identity and provider profile for protected verification."""

    profile: Mapping[str, Any]
    resolved_model_revision: str
    scoring_prompt: str
    rubric: str
    calibration_dataset_version_id: str
    decoding_params: Mapping[str, Any] = field(default_factory=dict)
    evidence_dependency_sha256: str | None = None
    score_metric: str = "Faithfulness"

    def __post_init__(self) -> None:
        defn = resolve_metric_definition(self.score_metric)
        if defn is None or not defn.requires_judge_calibration:
            raise ValueError(
                f"ProtectedJudgeConfig.score_metric must be a Judge-dependent metric, got {self.score_metric!r}"
            )

    @property
    def judge_model(self) -> str:
        return str(self.profile["model"]).strip()

    @property
    def validated_decoding(self) -> dict[str, Any]:
        return validate_decoding_params(self.decoding_params)

    @property
    def judge_config_dict(self) -> dict[str, Any]:
        return {
            "judge_model": self.judge_model,
            "resolved_model_revision": self.resolved_model_revision.strip(),
            "scoring_prompt_sha256": sha256_str(self.scoring_prompt),
            "rubric_sha256": sha256_str(self.rubric),
            "sampling_decoding_params_sha256": manifest_digest(self.validated_decoding),
            "calibration_dataset_version_id": str(self.calibration_dataset_version_id),
            "evidence_dependency_sha256": self.evidence_dependency_sha256,
        }

    @property
    def fingerprint_sha256(self) -> str:
        cfg = self.judge_config_dict
        return compute_judge_fingerprint(
            judge_model=cfg["judge_model"],
            resolved_model_revision=cfg["resolved_model_revision"],
            scoring_prompt_sha256=cfg["scoring_prompt_sha256"],
            rubric_sha256=cfg["rubric_sha256"],
            sampling_decoding_params_sha256=cfg["sampling_decoding_params_sha256"],
            calibration_dataset_version_id=cfg["calibration_dataset_version_id"],
            evidence_dependency_sha256=cfg["evidence_dependency_sha256"],
        )

    def build_model_config_json(
        self, target_profile: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        judge_id = self.profile.get("profile_id") or self.profile.get("id")
        cfg: dict[str, Any] = {
            "mode": "live",
            "judge": {
                "profile_id": judge_id,
                "model": self.judge_model,
                "resolved_model_revision": self.resolved_model_revision.strip(),
                "protocol": self.profile.get("protocol", "openai_compatible"),
            },
        }
        if judge_id:
            cfg["judge_profile_id"] = judge_id
        if target_profile is not None:
            target_id = target_profile.get("profile_id") or target_profile.get("id")
            cfg["target"] = {
                "profile_id": target_id,
                "model": target_profile.get("model"),
                "protocol": target_profile.get("protocol", "openai_compatible"),
            }
            if target_id:
                cfg["target_profile_id"] = target_id
        return cfg


def _trusted_sources_from_observation(
    obs: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    contexts_independently_observed: bool = False,
) -> dict[str, str]:
    """Assemble authorized source map solely from server-owned inputs and independently observed contexts."""
    sources: dict[str, str] = {}
    inp = expected.get("input_json")
    if isinstance(inp, Mapping) and isinstance(inp.get("authorized_sources"), Mapping):
        for k, v in inp["authorized_sources"].items():
            if isinstance(k, str) and isinstance(v, str) and v.strip():
                sources[k] = v
    if contexts_independently_observed:
        obs_ctxs = obs.get("retrieved_contexts")
        if isinstance(obs_ctxs, list):
            existing_bodies = set(sources.values())
            for idx, body in enumerate(obs_ctxs, 1):
                if isinstance(body, str) and body.strip() and body not in existing_bodies:
                    sources[f"obs-context-{idx}"] = body
                    existing_bodies.add(body)
    return sources


def _format_latency(raw: Any) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    return f"{Decimal(str(raw)):.6f}"


class ProtectedJudgeEvaluator:
    """Production Judge evaluator plugging directly into ProtectedVerifier.build_signed_report."""

    def __init__(
        self,
        config: ProtectedJudgeConfig,
        *,
        api_key: str | None = None,
        allow_external_llm: bool = False,
        transport: httpx.BaseTransport | None = None,
    ):
        self.config = config
        self._api_key = api_key
        self._allow_external_llm = allow_external_llm
        self._transport = transport

    def _effective_transport(self) -> httpx.BaseTransport:
        if self._transport is not None:
            base = self._transport
        else:
            endpoint = str(self.config.profile["endpoint"])
            pinned_ip = resolve_endpoint(
                endpoint, allow_operator_local=bool(self.config.profile.get("is_local"))
            )
            base = PinnedGitTransport(pinned_ip)
        decoding = self.config.validated_decoding
        return DecodingInjectingTransport(base, decoding) if decoding else base

    def _build_call_record(
        self,
        sdk: Any,
        usage: list[dict[str, Any]],
        *,
        status_override: str | None = None,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        last = usage[-1] if usage else {}
        cost = sdk.compute_estimated_cost_usd(usage) if usage else None
        return {
            "call_role": "JUDGE",
            "model_profile_id": self.config.profile.get("profile_id")
            or self.config.profile.get("id"),
            "model_name": self.config.judge_model,
            "resolved_model_revision": last.get("resolved_model_revision"),
            "protocol": self.config.profile.get("protocol", "openai_compatible"),
            "status": status_override or str(last.get("status") or "ERROR"),
            "latency_ms": _format_latency(last.get("latency_ms")),
            "prompt_tokens": last.get("prompt_tokens"),
            "completion_tokens": last.get("completion_tokens"),
            "cost_usd": cost,
            "error_code": error_code or last.get("error_code"),
        }

    def __call__(
        self,
        obs: dict[str, Any],
        expected: dict[str, Any],
        det_scores: dict[str, Any],
    ) -> dict[str, Any]:
        sdk = _load_judge_sdk()
        indep_ctx = bool(obs.get("_contexts_independently_observed", False))
        trusted_sources = _trusted_sources_from_observation(
            obs, expected, contexts_independently_observed=indep_ctx
        )
        usage: list[dict[str, Any]] = []
        client = sdk.UniversalLLMClient(
            dict(self.config.profile),
            api_key=self._api_key,
            role="judge",
            transport=self._effective_transport(),
            usage_records=usage,
            allow_external_llm=self._allow_external_llm,
        )
        rubric_text = f"{self.config.scoring_prompt}\n\n{self.config.rubric}".strip()
        evidence_payload = {
            "input": expected.get("input_json"),
            "actual_output": obs.get("actual_output"),
            "retrieved_contexts": obs.get("retrieved_contexts"),
            "authorized_sources": trusted_sources,
            "deterministic_scores": det_scores,
        }
        try:
            judge_v2 = sdk.judge_schema_v2(
                client, rubric=rubric_text, evidence=evidence_payload
            )
        except Exception as exc:
            err_status = "TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "ERROR"
            return {
                "judge_v2": {
                    "schema_version": 2,
                    "verdict": "ERROR",
                    "confidence": None,
                    "claims": [],
                    "rationale": f"JUDGE_EXECUTION_ERROR:{type(exc).__name__}",
                },
                "scores": {self.config.score_metric: None},
                "authorized_sources": trusted_sources,
                "call_records": [
                    self._build_call_record(
                        sdk, usage, status_override=err_status, error_code=type(exc).__name__
                    )
                ],
            }

        actual_rev = usage[-1].get("resolved_model_revision") if usage else None
        expected_rev = self.config.resolved_model_revision.strip()
        if actual_rev != expected_rev:
            return {
                "judge_v2": {
                    "schema_version": 2,
                    "verdict": "ERROR",
                    "confidence": None,
                    "claims": [],
                    "rationale": f"MODEL_REVISION_MISMATCH:{actual_rev}!={expected_rev}",
                },
                "scores": {self.config.score_metric: None},
                "authorized_sources": trusted_sources,
                "call_records": [
                    self._build_call_record(
                        sdk,
                        usage,
                        status_override="ERROR",
                        error_code="MODEL_REVISION_MISMATCH",
                    )
                ],
            }

        verdict = judge_v2.get("verdict")
        metric_score = (
            "1.000000" if verdict == "PASS" else ("0.000000" if verdict == "FAIL" else None)
        )
        return {
            "judge_v2": judge_v2,
            "scores": {self.config.score_metric: metric_score},
            "authorized_sources": trusted_sources,
            "call_records": [self._build_call_record(sdk, usage)],
        }


def run_protected_judge_evaluation(
    *,
    recorder: IndependentRecorder,
    verifier: ProtectedVerifier,
    judge_evaluator: ProtectedJudgeEvaluator,
    projected_cases: list[dict[str, Any]],
    expected_cases: dict[str, dict[str, Any]],
    execution_id: str,
    challenge: str,
    pipeline_run_id: str,
    dataset_version_id: str,
    authoritative_config_sha256: str,
    sut_artifact_sha256: str,
    commit_sha: str | None = None,
    trial_index: int = 1,
    total_trials: int = 1,
    eval_config_hash: str | None = None,
    target_profile: Mapping[str, Any] | None = None,
    target_call_records: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> bytes:
    """End-to-end production helper wiring IndependentRecorder -> ProtectedJudgeEvaluator -> ProtectedVerifier."""
    bundle = recorder.run(
        projected_cases,
        execution_id=execution_id,
        challenge=challenge,
        authoritative_config_sha256=authoritative_config_sha256,
        commit_sha=commit_sha,
        sut_artifact_sha256=sut_artifact_sha256,
        total_trials=total_trials,
    )
    cfg = judge_evaluator.config
    return verifier.build_signed_report(
        bundle=bundle,
        expected_cases=expected_cases,
        execution_id=execution_id,
        challenge=challenge,
        pipeline_run_id=pipeline_run_id,
        dataset_version_id=dataset_version_id,
        authoritative_config_sha256=authoritative_config_sha256,
        commit_sha=commit_sha,
        trial_index=trial_index,
        total_trials=total_trials,
        eval_config_hash=eval_config_hash,
        model_config_json=cfg.build_model_config_json(target_profile=target_profile),
        sut_artifact_sha256=sut_artifact_sha256,
        judge_config=cfg.judge_config_dict,
        judge_fingerprint_sha256=cfg.fingerprint_sha256,
        judge_evaluator=judge_evaluator,
        call_records=target_call_records,
    )
