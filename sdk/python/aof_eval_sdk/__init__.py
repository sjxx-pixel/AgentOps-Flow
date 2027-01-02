"""AgentOpsFlow lightweight local inner-loop Evaluation SDK (`aof_eval_sdk`)."""

from __future__ import annotations

from .models import (
    DETERMINISTIC_ENGINE_VERSION,
    SDK_VERSION,
    DatasetSource,
    EvalCase,
    EvalSuiteResult,
    Score,
    TaskOutput,
    ToolCall,
    sha256_canonical,
    six_decimal,
    strict_json_equal,
)
from .runner import Eval, http_task, run_eval, run_eval_async
from .scorers import (
    ScorerOutcome,
    ScorerSpec,
    default_scorers,
    evaluate_aof_assertions,
    exact_match,
    scorer,
    source_attribution,
    structured_assertions,
    tool_trajectory,
)
from .transport import ControlPlaneClient, ControlPlaneError, resolve_default_pipe_path

__all__ = [
    "DETERMINISTIC_ENGINE_VERSION",
    "SDK_VERSION",
    "ControlPlaneClient",
    "ControlPlaneError",
    "DatasetSource",
    "Eval",
    "EvalCase",
    "EvalSuiteResult",
    "Score",
    "ScorerOutcome",
    "ScorerSpec",
    "TaskOutput",
    "ToolCall",
    "default_scorers",
    "evaluate_aof_assertions",
    "exact_match",
    "http_task",
    "resolve_default_pipe_path",
    "run_eval",
    "run_eval_async",
    "scorer",
    "sha256_canonical",
    "six_decimal",
    "source_attribution",
    "strict_json_equal",
    "structured_assertions",
    "tool_trajectory",
]
