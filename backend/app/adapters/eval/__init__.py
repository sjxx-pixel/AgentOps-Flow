"""Lean unified EvalProvider registry and single EvalReportIngestor exports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.adapters.protocols import EngineExecutionPlan, EvalEngineSpec, EvalProvider
from app.core.eval_policy import (
    EgressDenied as EgressDenied,
    EvalIngestionError as EvalIngestionError,
    normalize_stage_engines,
)
from app.domains.evaluations.metric_registry import validate_metric_ownership

from .deepeval_provider import DeepEvalProvider, PINNED_DEEPEVAL_VERSION
from .deterministic_provider import (
    DeterministicEvalProvider,
    HttpSUTTarget,
    PINNED_DETERMINISTIC_VERSION,
    SUTRawResponse,
    SUTTarget,
    compute_full_dataset_sha256,
    compute_projected_inputs_sha256,
    evaluate_tool_trajectory,
    project_sut_request,
    score_deterministic_case,
)
from .ingestor import (
    EvalReportIngestor,
    LIMIT,
    decode,
    quantities,
    validate_binary,
    validate_samples,
)
from .promptfoo_provider import PINNED_PROMPTFOO_VERSION, PromptfooProvider
from .sut_protocol import (
    ALLOWED_SUT_PROTOCOLS,
    ALLOWED_SUT_SSE_KEYS,
    SUT_PROTOCOL_CONFIG_KEYS,
    validate_sut_protocol_config,
)

PINNED_ENGINE_VERSIONS: dict[str, str] = {
    "deterministic": PINNED_DETERMINISTIC_VERSION,
    "deepeval": PINNED_DEEPEVAL_VERSION,
    "promptfoo": PINNED_PROMPTFOO_VERSION,
}


class EvalProviderRegistry:
    """Registry of Control Plane EvalProviders (plan, validate, normalize — never execute)."""

    def __init__(self, providers: Sequence[EvalProvider] | None = None):
        items = (
            tuple(providers)
            if providers is not None
            else (
                DeterministicEvalProvider(),
                DeepEvalProvider(),
                PromptfooProvider(),
            )
        )
        self._by_id: dict[str, EvalProvider] = {p.provider_id: p for p in items}

    def get(self, provider_id: str) -> EvalProvider:
        if provider_id not in self._by_id:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Unknown eval provider '{provider_id}'")
        return self._by_id[provider_id]

    def list_providers(self) -> tuple[EvalProvider, ...]:
        return tuple(self._by_id.values())

    def pinned_versions(self) -> dict[str, str]:
        return {pid: p.pinned_version for pid, p in self._by_id.items()}

    def plan_stage(
        self,
        stage_parameters: Mapping[str, Any],
        *,
        allow_external_llm: bool,
        has_local_llm: bool,
    ) -> tuple[EngineExecutionPlan, ...]:
        """Validate and compile enabled eval engine plans for a stage, enforcing disjoint metrics."""
        normalized = normalize_stage_engines(stage_parameters)
        plans: list[EngineExecutionPlan] = []
        ownership: dict[str, Sequence[str]] = {}
        for entry in normalized:
            if not entry.get("enabled", True):
                continue
            spec = EvalEngineSpec(
                provider=entry["provider"],
                enabled=True,
                version=entry.get("version"),
                metrics=tuple(entry.get("metrics") or ()),
                config=dict(entry.get("config") or {}),
            )
            provider = self.get(spec.provider)
            plan = provider.validate_and_plan(
                spec,
                allow_external_llm=allow_external_llm,
                has_local_llm=has_local_llm,
            )
            ownership[plan.provider] = plan.metrics
            plans.append(plan)
        if ownership:
            validate_metric_ownership(ownership)
        return tuple(plans)


DEFAULT_EVAL_PROVIDER_REGISTRY = EvalProviderRegistry()

__all__ = [
    "ALLOWED_SUT_PROTOCOLS",
    "ALLOWED_SUT_SSE_KEYS",
    "DEFAULT_EVAL_PROVIDER_REGISTRY",
    "DeepEvalProvider",
    "DeterministicEvalProvider",
    "EgressDenied",
    "EvalIngestionError",
    "EvalProviderRegistry",
    "EvalReportIngestor",
    "HttpSUTTarget",
    "LIMIT",
    "PINNED_DEEPEVAL_VERSION",
    "PINNED_DETERMINISTIC_VERSION",
    "PINNED_ENGINE_VERSIONS",
    "PINNED_PROMPTFOO_VERSION",
    "PromptfooProvider",
    "SUTRawResponse",
    "SUTTarget",
    "SUT_PROTOCOL_CONFIG_KEYS",
    "compute_full_dataset_sha256",
    "compute_projected_inputs_sha256",
    "decode",
    "evaluate_tool_trajectory",
    "project_sut_request",
    "quantities",
    "score_deterministic_case",
    "validate_binary",
    "validate_samples",
    "validate_sut_protocol_config",
]
