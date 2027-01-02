"""Canonical Wire v1 primitives, data models, and dataset loaders for the AgentOpsFlow Eval SDK."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import hashlib
import json
import math
from pathlib import Path
from typing import Any

SDK_VERSION = "0.9.3"
DETERMINISTIC_ENGINE_VERSION = "1.0.0"
UNIT_6 = Decimal("0.000001")
MAX_EXACT_NUMERIC = Decimal("999999.999999")
MAX_INT32 = 2147483647
STATUS_RANK = {"ERROR": 0, "FAIL": 1, "SKIPPED": 2, "PASS": 3}


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")


def sha256_canonical(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def to_finite_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return dec


def six_decimal(value: Decimal | int | float | str | None) -> str | None:
    dec = to_finite_decimal(value)
    if dec is None or dec < 0 or dec > MAX_EXACT_NUMERIC:
        return None
    return str(dec.quantize(UNIT_6, rounding=ROUND_HALF_EVEN))


def nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if type(value) is int and 0 <= value <= MAX_INT32:
        return value
    return None


def nearest_rank_percentile(samples: list[Decimal], pct: int) -> str | None:
    if not samples:
        return None
    ordered = sorted(samples)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return six_decimal(ordered[idx])


def strict_json_equal(left: Any, right: Any) -> bool:
    """Type-sensitive JSON equality rejecting bool==int coercion and non-finite floats."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and (left is right)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if isinstance(left, float) and not math.isfinite(left):
            return False
        if isinstance(right, float) and not math.isfinite(right):
            return False
        return Decimal(str(left)) == Decimal(str(right))
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            strict_json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, Mapping):
        return set(left.keys()) == set(right.keys()) and all(
            strict_json_equal(left[k], right[k]) for k in left
        )
    return left == right


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    result: Any = None

    def to_wire(self) -> dict[str, Any]:
        return {
            "name": str(self.name),
            "arguments": dict(self.arguments or {}),
            "result": self.result,
        }


def normalize_tool_calls(raw_tools: Any) -> list[dict[str, Any]] | None:
    if raw_tools is None:
        return None
    if not isinstance(raw_tools, list):
        raise ValueError("tools must be a list of ToolCall or dict items")
    normalized: list[dict[str, Any]] = []
    for item in raw_tools:
        if isinstance(item, ToolCall):
            normalized.append(item.to_wire())
            continue
        if not isinstance(item, Mapping):
            raise ValueError("Each tool call must be a ToolCall or mapping")
        fn = item.get("function")
        if isinstance(fn, Mapping):
            name = str(fn.get("name") or item.get("name") or "")
            raw_args = fn.get("arguments", {})
        else:
            name = str(item.get("name") or item.get("tool") or "")
            raw_args = item.get("arguments", item.get("args", item.get("tool_input", {})))
        if isinstance(raw_args, str):
            raw_args = json.loads(raw_args) if raw_args.strip() else {}
        if not name or not isinstance(raw_args, Mapping):
            raise ValueError("Tool call requires non-empty 'name' and object 'arguments'")
        normalized.append(
            {
                "name": name,
                "arguments": dict(raw_args),
                "result": item.get("result", item.get("output")),
            }
        )
    return normalized


@dataclass
class TaskOutput:
    output: Any
    tools: list[ToolCall | dict[str, Any]] | None = None
    contexts: list[str] | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: Decimal | float | str | None = None
    latency_ms: Decimal | float | str | None = None
    external_trace_id: str | None = None


@dataclass
class EvalCase:
    case_key: str
    input: Any
    expected_output: Any = None
    expected_tools: list[dict[str, Any]] | None = None
    expected_contexts: list[str] | None = None
    category: str = "general"
    tags: list[str] = field(default_factory=list)
    is_critical: bool = False
    requires_authoritative_verification: bool = False
    evaluation_mode: str | None = None
    case_verification_spec: dict[str, Any] | None = None

    def to_dataset_case(self) -> dict[str, Any]:
        expected_tools = None
        if self.expected_tools is not None:
            expected_tools = [
                {"name": str(t["name"]), "arguments": dict(t.get("arguments") or {})}
                for t in self.expected_tools
            ]
        doc: dict[str, Any] = {
            "case_key": self.case_key.strip(),
            "category": self.category.strip() or "general",
            "tags_json": list(dict.fromkeys(str(t) for t in self.tags)),
            "is_critical": bool(self.is_critical),
            "requires_authoritative_verification": bool(self.requires_authoritative_verification),
            "input_json": self.input,
            "expected_output_json": self.expected_output,
            "expected_tools_json": expected_tools,
            "expected_contexts_json": (
                [str(c) for c in self.expected_contexts]
                if self.expected_contexts is not None
                else None
            ),
        }
        if self.evaluation_mode is not None:
            doc["evaluation_mode"] = self.evaluation_mode
        if self.case_verification_spec is not None:
            doc["case_verification_spec_json"] = dict(self.case_verification_spec)
        return doc

    @classmethod
    def from_raw(cls, raw: EvalCase | Mapping[str, Any], index: int = 1) -> EvalCase:
        if isinstance(raw, EvalCase):
            return raw
        if not isinstance(raw, Mapping):
            raise TypeError(f"Case #{index} must be an EvalCase or mapping")
        key = str(raw.get("case_key") or f"case-{index}").strip()
        inp = raw["input_json"] if "input_json" in raw else raw.get("input")
        if inp is None:
            raise ValueError(f"Case '{key}' requires 'input' (or 'input_json')")
        exp_out = (
            raw["expected_output_json"]
            if "expected_output_json" in raw
            else raw.get("expected_output", raw.get("expected"))
        )
        exp_tools = (
            raw["expected_tools_json"]
            if "expected_tools_json" in raw
            else raw.get("expected_tools")
        )
        exp_ctx = (
            raw["expected_contexts_json"]
            if "expected_contexts_json" in raw
            else raw.get("expected_contexts")
        )
        tags = raw["tags_json"] if "tags_json" in raw else (raw.get("tags") or [])
        spec = (
            raw["case_verification_spec_json"]
            if "case_verification_spec_json" in raw
            else raw.get("case_verification_spec")
        )
        return cls(
            case_key=key,
            input=inp,
            expected_output=exp_out,
            expected_tools=list(exp_tools) if exp_tools is not None else None,
            expected_contexts=list(exp_ctx) if exp_ctx is not None else None,
            category=str(raw.get("category") or "general"),
            tags=[str(t) for t in tags],
            is_critical=bool(raw.get("is_critical", False)),
            requires_authoritative_verification=bool(
                raw.get("requires_authoritative_verification", False)
            ),
            evaluation_mode=raw.get("evaluation_mode"),
            case_verification_spec=dict(spec) if isinstance(spec, Mapping) else None,
        )


@dataclass
class Score:
    value: Decimal | float | int | bool
    name: str | None = None
    passed: bool | None = None
    reason: str | None = None
    metadata: dict[str, Any] | None = None


@dataclass
class DatasetSource:
    cases: list[EvalCase] | None = None
    path: Path | None = None
    dataset_version_id: str | None = None
    dataset_ref: str | None = None
    version_tag: str | None = None

    @classmethod
    def from_jsonl(cls, path: str | Path, *, version_tag: str | None = None) -> DatasetSource:
        return cls(path=Path(path), version_tag=version_tag)

    @classmethod
    def from_control_plane(
        cls,
        *,
        dataset_version_id: str | None = None,
        dataset: str | None = None,
        version: str | None = None,
    ) -> DatasetSource:
        if not dataset_version_id and not (dataset and version):
            raise ValueError("Provide either dataset_version_id or both dataset and version")
        return cls(
            dataset_version_id=dataset_version_id,
            dataset_ref=dataset,
            version_tag=version,
        )


def load_cases_from_path(path: Path) -> list[EvalCase]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"Dataset file '{path}' is empty")
    if path.suffix.lower() == ".json":
        parsed = json.loads(text)
        items = parsed.get("cases", parsed) if isinstance(parsed, Mapping) else parsed
        if not isinstance(items, list):
            raise ValueError(f"JSON dataset '{path}' must contain a list of cases")
        return [EvalCase.from_raw(item, idx) for idx, item in enumerate(items, 1)]
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    return [EvalCase.from_raw(row, idx) for idx, row in enumerate(rows, 1)]


def resolve_local_cases(
    data: Iterable[EvalCase | Mapping[str, Any]] | DatasetSource | str | Path | Callable[[], Any],
) -> tuple[list[EvalCase], str | None, str | None]:
    if callable(data):
        data = data()
    if isinstance(data, (str, Path)):
        return load_cases_from_path(Path(data)), None, None
    if isinstance(data, DatasetSource):
        if data.cases is not None:
            return [EvalCase.from_raw(c, idx) for idx, c in enumerate(data.cases, 1)], data.dataset_version_id, data.version_tag
        if data.path is not None:
            return load_cases_from_path(data.path), data.dataset_version_id, data.version_tag
        raise ValueError(
            "Remote Control Plane DatasetSource requires a ControlPlaneClient (`run_eval(..., client=...)` or `aof eval --push`)"
        )
    return [EvalCase.from_raw(c, idx) for idx, c in enumerate(data, 1)], None, None


@dataclass
class EvalSuiteResult:
    suite_name: str
    project: str | None
    cases: list[EvalCase]
    report: dict[str, Any]
    dataset_version_id: str | None = None
    version_tag: str | None = None
    submission: dict[str, Any] | None = None

    @property
    def passed(self) -> bool:
        if self.report["run"]["status"] != "COMPLETED":
            return False
        return all(c["status"] == "PASS" for c in self.report["cases"])
