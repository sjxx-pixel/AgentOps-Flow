"""Isolated Test Agent NATIVE_LLM adapter wrapper honoring per-request max_tokens & timeout_seconds.

Threads candidate-generation parameters ONLY into NATIVE_LLM candidate generation calls
without mutating shared `app.state.llm` (`ModelProviders`) or altering diagnostics,
remediation, or Judge inference defaults.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.adapters.llm import ModelConfig, ModelProviders
from app.adapters.protocols import (
    CandidateGenerationOutput,
    CandidateGenerationRequest,
    CandidateGenerator,
    EgressPolicy,
)
from app.core.context import AccessContext
from app.core.redaction import Redactor
from app.schemas.evaluations import (
    NATIVE_LLM_DEFAULT_MAX_TOKENS,
    NATIVE_LLM_DEFAULT_TIMEOUT_SECONDS,
    NATIVE_LLM_MAX_MAX_TOKENS,
    NATIVE_LLM_MAX_TIMEOUT_SECONDS,
    NATIVE_LLM_MIN_MAX_TOKENS,
    NATIVE_LLM_MIN_TIMEOUT_SECONDS,
)


def _validated_max_tokens(raw: int | None, default: int) -> int:
    value = default if raw is None else raw
    if (
        type(value) is not int
        or not NATIVE_LLM_MIN_MAX_TOKENS <= value <= NATIVE_LLM_MAX_MAX_TOKENS
    ):
        raise ValueError(
            f"Candidate generation max_tokens must be between {NATIVE_LLM_MIN_MAX_TOKENS} and {NATIVE_LLM_MAX_MAX_TOKENS}"
        )
    return value


def _validated_timeout_seconds(raw: int | None, default: int) -> float:
    value = default if raw is None else raw
    if (
        type(value) is not int
        or not NATIVE_LLM_MIN_TIMEOUT_SECONDS <= value <= NATIVE_LLM_MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"Candidate generation timeout_seconds must be between {NATIVE_LLM_MIN_TIMEOUT_SECONDS} and {NATIVE_LLM_MAX_TIMEOUT_SECONDS}"
        )
    return float(value)


@dataclass(frozen=True)
class ScopedCandidateGenerator:
    """CandidateGenerator delegating to an isolated per-call ModelProviders without touching shared defaults."""

    base_providers: ModelProviders
    config: ModelConfig
    redactor: Redactor
    default_max_tokens: int = NATIVE_LLM_DEFAULT_MAX_TOKENS
    default_timeout_seconds: int = NATIVE_LLM_DEFAULT_TIMEOUT_SECONDS

    def generate(
        self,
        ctx: AccessContext,
        request: CandidateGenerationRequest,
        policy: EgressPolicy,
    ) -> CandidateGenerationOutput:
        max_tokens = _validated_max_tokens(request.max_tokens, self.default_max_tokens)
        timeout_seconds = _validated_timeout_seconds(
            request.timeout_seconds, self.default_timeout_seconds
        )
        scoped_providers = ModelProviders(
            transport=self.base_providers.transport,
            connect_timeout_seconds=self.base_providers.connect_timeout_seconds,
            diagnose_timeout_seconds=timeout_seconds,
            remediation_timeout_seconds=self.base_providers.remediation_timeout_seconds,
            diagnose_max_tokens=max_tokens,
        )
        adapter = scoped_providers.configured(self.config, self.redactor)
        return adapter.generate(ctx, request, policy)


def build_candidate_generator(
    base_providers: Any,
    config: ModelConfig,
    redactor: Redactor,
    *,
    max_tokens: int | None = None,
    timeout_seconds: int | None = None,
) -> CandidateGenerator:
    """Return a CandidateGenerator honoring NATIVE_LLM max_tokens & timeout_seconds without mutating base_providers."""
    if isinstance(base_providers, ModelProviders):
        resolved_tokens = _validated_max_tokens(max_tokens, NATIVE_LLM_DEFAULT_MAX_TOKENS)
        resolved_timeout = int(
            _validated_timeout_seconds(timeout_seconds, NATIVE_LLM_DEFAULT_TIMEOUT_SECONDS)
        )
        return ScopedCandidateGenerator(
            base_providers=base_providers,
            config=config,
            redactor=redactor,
            default_max_tokens=resolved_tokens,
            default_timeout_seconds=resolved_timeout,
        )
    return base_providers.configured(config, redactor)
