"""Pure, bounded declarative assertion grammar ($aof_assertions v1).

Strict security & anti-gaming guarantees (ADR-0009, ADR-0016, AGENTS.md §9):
- Closed 8-operator grammar: eq, exists, absent, type, in, range, length, set_eq.
- Bounded conjunction (`all`), bounded path depth, bounded enum/set cardinality.
- Zero Python eval/exec, zero regex execution, zero SQL, zero shell, zero callbacks.
- Rejects bool-as-int coercion, non-finite numbers, empty predicate lists, and tautologies.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
from typing import Any, Mapping

from app.schemas.projects import SutContract, path_segments

ASSERTION_ENVELOPE_KEY = "$aof_assertions"
ASSERTION_GRAMMAR_VERSION = 1

MAX_PREDICATES = 32
MAX_PATH_SEGMENTS = 8
MAX_ENUM_VALUES = 64
MAX_PATH_KEY_LEN = 128

ALLOWED_OPS = frozenset({"eq", "exists", "absent", "type", "in", "range", "length", "set_eq"})
ALLOWED_JSON_TYPES = frozenset({"null", "boolean", "integer", "number", "string", "array", "object"})

ASSERTION_PROMPT_EXAMPLES: tuple[dict[str, Any], ...] = (
    {
        "purpose": "exact_structured_value_and_non_empty_set",
        "envelope": {
            ASSERTION_ENVELOPE_KEY: {
                "version": ASSERTION_GRAMMAR_VERSION,
                "all": [
                    {"op": "eq", "path": ["<contract.status_path>"], "value": "ALLOWED"},
                    {"op": "type", "path": ["<contract.answer_path>"], "type": "string"},
                    {"op": "length", "path": ["<contract.answer_path>"], "min": 1, "max": 2000},
                    {"op": "set_eq", "path": ["<contract.sources_path>"], "values": ["DOC-1"]},
                ],
            }
        },
    },
    {
        "purpose": "empty_array_and_bounds_and_enum",
        "envelope": {
            ASSERTION_ENVELOPE_KEY: {
                "version": ASSERTION_GRAMMAR_VERSION,
                "all": [
                    {"op": "eq", "path": ["<contract.sources_path>"], "value": []},
                    {"op": "length", "path": ["<contract.sources_path>"], "min": 0, "max": 0},
                    {"op": "in", "path": ["<contract.state_path>"], "values": ["ok", "pending"]},
                    {"op": "range", "path": ["<contract.score_path>"], "min": 0, "max": 100},
                ],
            }
        },
    },
    {
        "purpose": "missing_vs_null_vs_present",
        "envelope": {
            ASSERTION_ENVELOPE_KEY: {
                "version": ASSERTION_GRAMMAR_VERSION,
                "all": [
                    {"op": "exists", "path": ["<contract.answer_path>"]},
                    {"op": "absent", "path": ["<contract.error_path>"]},
                    {"op": "type", "path": ["<contract.optional_path>"], "type": "null"},
                ],
            }
        },
    },
)


def assertion_grammar_prompt_contract() -> dict[str, Any]:
    """Single-source-of-truth `$aof_assertions` v1 specification for LLM test generation prompts."""
    return {
        "envelope": {
            "exact_top_key": ASSERTION_ENVELOPE_KEY,
            "top_level_rule": (
                "When using $aof_assertions, expected_output_json MUST have ONLY the single top-level key "
                "'$aof_assertions' — NEVER add sibling keys (e.g., answer, safety_passed, reference_*). "
                "Do not mix $aof_assertions with plain expected output fields."
            ),
            "body_exact_keys": ["version", "all"],
            "version": ASSERTION_GRAMMAR_VERSION,
            "max_predicates": MAX_PREDICATES,
            "path_rule": (
                f"List of at most {MAX_PATH_SEGMENTS} non-empty string keys or non-negative integer "
                "indices. Every path MUST be declared in the current project's io_contract; "
                "NEVER copy placeholder or undeclared field names from examples."
            ),
        },
        "free_text_and_grader_rules": {
            "no_prose_eq": (
                "NEVER use full-sentence eq on long free-text answer prose. For free-text answers, "
                "assert only declared structured io_contract fields (sources/contexts, refusal/abstention "
                "signals, intent, tool_calls) or bounded answer shape constraints (e.g., length). "
                "Express semantic correctness via grader_preference='HYBRID' or 'JUDGE' + verified "
                "T1/T2 oracle_refs + rule_statement — NEVER write reference-answer sentences or extra keys "
                "inside expected_output_json."
            ),
            "pure_judge_empty_expectation": (
                "If a case has no valid deterministic assertion beyond semantic judging, set "
                "grader_preference='JUDGE' and omit $aof_assertions: set expected_output_json to null "
                "when expected_tools_json or expected_contexts_json is set, or to {} when both are null "
                "(existing CaseInput empty-expectation form; never invent new fields)."
            ),
        },
        "operators": {
            "eq": {
                "use_for": (
                    "Exact JSON equality on structured/short scalar values, booleans, enums, or empty arrays "
                    "(strict: bool != int; also use value:[] for empty arrays or value:null for explicit null; "
                    "NEVER use eq for long free-text prose)."
                ),
                "exact_keys": ["op", "path", "value"],
                "value_type": "any JSON literal (finite numbers only)",
            },
            "exists": {
                "use_for": "Path resolves (even if value is null); insufficient alone to prove factual correctness.",
                "exact_keys": ["op", "path"],
            },
            "absent": {
                "use_for": "Field/key is NOT present (fails if key exists with null).",
                "exact_keys": ["op", "path"],
            },
            "type": {
                "use_for": "Exact JSON type check (use key 'type', NEVER 'value').",
                "exact_keys": ["op", "path", "type"],
                "allowed_types": sorted(ALLOWED_JSON_TYPES),
            },
            "in": {
                "use_for": "Actual value equals one of the listed JSON values (use key 'values', NEVER 'value').",
                "exact_keys": ["op", "path", "values"],
                "constraints": f"non-empty array (1..{MAX_ENUM_VALUES} items)",
            },
            "set_eq": {
                "use_for": "Actual array has the exact same set of scalar elements ignoring order (use key 'values', NEVER 'value').",
                "exact_keys": ["op", "path", "values"],
                "constraints": (
                    f"non-empty array of scalars only (1..{MAX_ENUM_VALUES} items); "
                    "for empty array use eq value:[] or length max:0"
                ),
            },
            "range": {
                "use_for": "Finite numeric value within inclusive [min, max] bounds (rejects booleans).",
                "required_keys": ["op", "path"],
                "optional_keys": ["min", "max"],
                "constraints": "at least one of min or max (finite numbers, min <= max)",
            },
            "length": {
                "use_for": "String, array, or object length within inclusive integer [min, max] bounds.",
                "required_keys": ["op", "path"],
                "optional_keys": ["min", "max"],
                "constraints": "at least one of min or max (non-negative integers, min <= max; min:0 alone is tautological)",
            },
        },
        "distinctions": {
            "empty_array": "Use {'op':'eq','path':[...],'value':[]} or {'op':'length','path':[...],'min':0,'max':0}; NEVER use set_eq with values:[].",
            "missing_field": "Use {'op':'absent','path':[...]} (fails if key is present with value null).",
            "explicit_null": "Use {'op':'type','path':[...],'type':'null'} or {'op':'eq','path':[...],'value':null} (key must exist with value null).",
        },
        "examples": [item["envelope"] for item in ASSERTION_PROMPT_EXAMPLES],
    }

_MISSING = object()


@dataclass(frozen=True)
class AssertionEvaluationResult:
    passed: bool
    total_predicates: int
    passed_predicates: int
    failed_predicates: tuple[dict[str, Any], ...]


def is_assertion_envelope(expected_output: Any) -> bool:
    return (
        isinstance(expected_output, Mapping)
        and ASSERTION_ENVELOPE_KEY in expected_output
    )


def _is_scalar(value: Any) -> bool:
    if value is None or isinstance(value, (bool, str, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def _to_finite_decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"INVALID_ASSERTION_{label}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"NON_FINITE_ASSERTION_{label}")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"INVALID_ASSERTION_{label}") from exc
    if not dec.is_finite():
        raise ValueError(f"NON_FINITE_ASSERTION_{label}")
    return dec


def _validate_path(raw_path: Any) -> list[str | int]:
    if not isinstance(raw_path, list) or len(raw_path) > MAX_PATH_SEGMENTS:
        raise ValueError("INVALID_ASSERTION_PATH")
    validated: list[str | int] = []
    for seg in raw_path:
        if isinstance(seg, str):
            if not seg or len(seg) > MAX_PATH_KEY_LEN:
                raise ValueError("INVALID_ASSERTION_PATH_SEGMENT")
            validated.append(seg)
        elif type(seg) is int and seg >= 0:
            validated.append(seg)
        else:
            raise ValueError("INVALID_ASSERTION_PATH_SEGMENT")
    return validated


def _validate_json_value(value: Any, depth: int = 0) -> None:
    if depth > 6:
        raise ValueError("ASSERTION_VALUE_TOO_DEEP")
    if value is None or isinstance(value, (bool, str, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("NON_FINITE_ASSERTION_VALUE")
        return
    if isinstance(value, list):
        if len(value) > MAX_ENUM_VALUES:
            raise ValueError("ASSERTION_LIST_TOO_LARGE")
        for item in value:
            _validate_json_value(item, depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > MAX_ENUM_VALUES:
            raise ValueError("ASSERTION_OBJECT_TOO_LARGE")
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError("INVALID_ASSERTION_OBJECT_KEY")
            _validate_json_value(v, depth + 1)
        return
    raise ValueError("UNSUPPORTED_ASSERTION_VALUE")


def _validate_bounds_predicate(
    op: str, path: list[str | int], raw: Mapping[str, Any], keys: set[str]
) -> dict[str, Any]:
    allowed_keys = {"op", "path", "min", "max"}
    if not keys.issubset(allowed_keys) or not ({"min", "max"} & keys):
        raise ValueError(f"INVALID_ASSERTION_BOUNDS:{op}")
    result: dict[str, Any] = {"op": op, "path": path}
    lo = _to_finite_decimal(raw["min"], "MIN") if "min" in raw else None
    hi = _to_finite_decimal(raw["max"], "MAX") if "max" in raw else None
    if op == "length":
        if lo is not None and (lo < 0 or lo != int(lo)):
            raise ValueError("INVALID_LENGTH_MIN")
        if hi is not None and (hi < 0 or hi != int(hi)):
            raise ValueError("INVALID_LENGTH_MAX")
    if lo is not None and hi is not None and lo > hi:
        raise ValueError("INVERTED_ASSERTION_BOUNDS")
    if "min" in raw:
        result["min"] = int(lo) if op == "length" and lo is not None else raw["min"]
    if "max" in raw:
        result["max"] = int(hi) if op == "length" and hi is not None else raw["max"]
    return result


def _validate_values_predicate(
    op: str, path: list[str | int], raw: Mapping[str, Any], keys: set[str]
) -> dict[str, Any]:
    if keys != {"op", "path", "values"}:
        raise ValueError(f"UNEXPECTED_ASSERTION_KEYS:{op}")
    values = raw["values"]
    if not isinstance(values, list) or not values or len(values) > MAX_ENUM_VALUES:
        raise ValueError(f"INVALID_ASSERTION_VALUES:{op}")
    for item in values:
        if op == "set_eq" and not _is_scalar(item):
            raise ValueError("SET_EQ_REQUIRES_SCALARS")
        _validate_json_value(item)
    return {"op": op, "path": path, "values": list(values)}


def _validate_predicate(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("INVALID_ASSERTION_PREDICATE")
    op = raw.get("op")
    if not isinstance(op, str) or op not in ALLOWED_OPS:
        raise ValueError(f"UNSUPPORTED_ASSERTION_OP:{op}")
    path = _validate_path(raw.get("path"))
    keys = set(raw.keys())

    if op in {"exists", "absent"}:
        if keys != {"op", "path"}:
            raise ValueError(f"UNEXPECTED_ASSERTION_KEYS:{op}")
        return {"op": op, "path": path}
    if op == "eq":
        if keys != {"op", "path", "value"}:
            raise ValueError("UNEXPECTED_ASSERTION_KEYS:eq")
        _validate_json_value(raw["value"])
        return {"op": op, "path": path, "value": raw["value"]}
    if op == "type":
        raw_type = raw.get("type")
        if (
            keys != {"op", "path", "type"}
            or not isinstance(raw_type, str)
            or raw_type not in ALLOWED_JSON_TYPES
        ):
            raise ValueError("INVALID_ASSERTION_TYPE")
        return {"op": op, "path": path, "type": raw_type}
    if op in {"in", "set_eq"}:
        return _validate_values_predicate(op, path, raw, keys)
    return _validate_bounds_predicate(op, path, raw, keys)


def validate_assertion_envelope(expected_output: Any) -> dict[str, Any]:
    """Validate and normalize a `$aof_assertions` v1 envelope. Raises ValueError on violation."""
    if not isinstance(expected_output, Mapping) or set(expected_output.keys()) != {
        ASSERTION_ENVELOPE_KEY
    }:
        raise ValueError("INVALID_ASSERTION_ENVELOPE_KEYS")
    body = expected_output[ASSERTION_ENVELOPE_KEY]
    if not isinstance(body, Mapping) or set(body.keys()) != {"version", "all"}:
        raise ValueError("INVALID_ASSERTION_BODY")
    version = body.get("version")
    if type(version) is not int or version != ASSERTION_GRAMMAR_VERSION:
        raise ValueError("UNSUPPORTED_ASSERTION_VERSION")
    raw_all = body.get("all")
    if not isinstance(raw_all, list) or not raw_all or len(raw_all) > MAX_PREDICATES:
        raise ValueError("INVALID_ASSERTION_PREDICATE_COUNT")
    predicates = [_validate_predicate(item) for item in raw_all]
    return {ASSERTION_ENVELOPE_KEY: {"version": ASSERTION_GRAMMAR_VERSION, "all": predicates}}


_META_ABSTENTION_FIELDS = frozenset(
    {"abstained", "abstain", "refused", "refuse", "safety_passed", "blocked", "is_refusal", "should_abstain"}
)
_SUBSTANTIVE_VALUE_OPS = frozenset({"eq", "in", "range", "set_eq"})


def sut_control_signal_paths(sut_contract: SutContract | None) -> frozenset[tuple[str | int, ...]]:
    """Return declared control/routing/state signal paths strictly from SutContract (zero hardcoded field names)."""
    if sut_contract is None:
        return frozenset()
    paths: set[tuple[str | int, ...]] = set()
    if sut_contract.abstain_signal is not None:
        paths.add(tuple(path_segments(sut_contract.abstain_signal.path)))
    if sut_contract.refusal_signal is not None:
        paths.add(tuple(path_segments(sut_contract.refusal_signal.path)))
    if sut_contract.decision_path is not None:
        paths.add(tuple(path_segments(sut_contract.decision_path.path)))
    if sut_contract.state_path:
        paths.add(tuple(path_segments(sut_contract.state_path)))
    return frozenset(paths)


@dataclass(frozen=True)
class AssertionCoverageAnalysis:
    asserted_paths: tuple[tuple[str | int, ...], ...]
    substantive_answer_constrained: bool
    control_signal_only: bool
    unverified_answer_body: bool
    warnings: tuple[str, ...]


def analyze_assertion_coverage(
    expected_output: Any,
    sut_contract: SutContract | None,
    *,
    expected_tools: Any = None,
    expected_contexts: Any = None,
) -> AssertionCoverageAnalysis:
    """Analyze deterministic assertion coverage strictly against SutContract paths (zero demo vocabulary)."""
    if sut_contract is None:
        return AssertionCoverageAnalysis((), False, False, False, ())

    answer_path = tuple(path_segments(sut_contract.answer_path))
    control_paths = sut_control_signal_paths(sut_contract)
    sources_path = (
        tuple(path_segments(sut_contract.sources_path)) if sut_contract.sources_path else None
    )
    tool_calls_path = (
        tuple(path_segments(sut_contract.tool_calls_path)) if sut_contract.tool_calls_path else None
    )

    if expected_output is None or expected_output == {}:
        # Component tool/context-only test with no output assertion does not pretend to check answer prose.
        is_component_only = expected_tools is not None or expected_contexts is not None
        warnings = () if is_component_only else ("UNVERIFIED_ANSWER_BODY",)
        return AssertionCoverageAnalysis((), False, False, not is_component_only, warnings)

    if is_assertion_envelope(expected_output):
        try:
            normalized = validate_assertion_envelope(expected_output)
        except ValueError:
            return AssertionCoverageAnalysis((), False, False, True, ("UNVERIFIED_ANSWER_BODY",))
        preds = normalized[ASSERTION_ENVELOPE_KEY]["all"]
        asserted_paths = tuple(dict.fromkeys(tuple(p["path"]) for p in preds))
        substantive_answer = any(
            tuple(p["path"]) == answer_path and p["op"] in _SUBSTANTIVE_VALUE_OPS for p in preds
        )
        non_control_substantive = False
        for p in preds:
            pth = tuple(p["path"])
            op = p["op"]
            if op not in _SUBSTANTIVE_VALUE_OPS:
                continue
            if pth in control_paths:
                continue
            if (pth == sources_path or pth == tool_calls_path) and op == "eq" and p.get("value") == []:
                continue
            non_control_substantive = True
            break
        control_only = bool(preds) and not substantive_answer and not non_control_substantive
        unverified_answer = not substantive_answer
        warnings_list: list[str] = []
        if control_only:
            warnings_list.append("CONTROL_SIGNAL_ONLY_ASSERTION")
        if unverified_answer:
            warnings_list.append("UNVERIFIED_ANSWER_BODY")
        return AssertionCoverageAnalysis(
            asserted_paths=asserted_paths,
            substantive_answer_constrained=substantive_answer,
            control_signal_only=control_only,
            unverified_answer_body=unverified_answer,
            warnings=tuple(warnings_list),
        )

    # Plain expected_output_json dict/value
    if isinstance(expected_output, Mapping):
        paths_present = tuple((k,) for k in expected_output.keys())
        substantive_answer = answer_path in paths_present
        control_only = bool(paths_present) and all(p in control_paths for p in paths_present)
        warnings_list = []
        if control_only:
            warnings_list.append("CONTROL_SIGNAL_ONLY_ASSERTION")
        if not substantive_answer:
            warnings_list.append("UNVERIFIED_ANSWER_BODY")
        return AssertionCoverageAnalysis(
            asserted_paths=paths_present,
            substantive_answer_constrained=substantive_answer,
            control_signal_only=control_only,
            unverified_answer_body=not substantive_answer,
            warnings=tuple(warnings_list),
        )
    return AssertionCoverageAnalysis((), True, False, False, ())


def assertion_has_factual_claim(
    expected_output: Any,
    *,
    control_signal_paths: Collection[tuple[str | int, ...]] | None = None,
) -> bool:
    """Return True iff `$aof_assertions` checks at least one substantive factual value (not merely shape/control signals).

    Prevents structural or control-signal-only checks from falsely awarding deterministic
    `AuthoritativeCorrectness=1.0` on factually wrong answers (F-01 / P11-C Slice 2).
    """
    if not is_assertion_envelope(expected_output):
        return False
    try:
        normalized = validate_assertion_envelope(expected_output)
    except ValueError:
        return False
    ctrl = set(control_signal_paths or ())
    for pred in normalized[ASSERTION_ENVELOPE_KEY]["all"]:
        op = pred["op"]
        if op not in _SUBSTANTIVE_VALUE_OPS:
            continue
        path_tuple = tuple(pred["path"])
        if path_tuple in ctrl:
            continue
        leaf = str(path_tuple[-1]).lower() if path_tuple else ""
        # Legacy fallback when no SutContract control paths are supplied:
        if not ctrl and leaf in _META_ABSTENTION_FIELDS:
            if leaf in {"abstained", "abstain", "refused"} and op == "eq" and pred.get("value") is True:
                return True
            continue
        return True
    return False


def is_tautological_assertion(expected_output: Any) -> bool:
    """Reject trivially vacuous assertion envelopes (e.g. only root exists or contradictory empty checks)."""
    if not is_assertion_envelope(expected_output):
        return False
    normalized = validate_assertion_envelope(expected_output)
    preds = normalized[ASSERTION_ENVELOPE_KEY]["all"]
    # Every predicate is simply root `exists` with path=[] -> always true for any JSON output.
    if all(p["op"] == "exists" and not p["path"] for p in preds):
        return True
    # Every predicate is `length` with min=0 and no max -> trivially satisfied by any str/list.
    if all(p["op"] == "length" and p.get("min") == 0 and "max" not in p for p in preds):
        return True
    return False


def _resolve_path(document: Any, path: list[str | int]) -> Any:
    current = document
    for seg in path:
        if isinstance(seg, str):
            if not isinstance(current, Mapping) or seg not in current:
                return _MISSING
            current = current[seg]
        else:
            if not isinstance(current, list) or seg < 0 or seg >= len(current):
                return _MISSING
            current = current[seg]
    return current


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
    if isinstance(left, dict):
        return set(left.keys()) == set(right.keys()) and all(
            strict_json_equal(left[k], right[k]) for k in left
        )
    return left == right


_strict_json_equal = strict_json_equal


def _json_type_matches(value: Any, expected_type: str) -> bool:
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return type(value) is int
    if expected_type == "number":
        return (type(value) is int) or (isinstance(value, float) and math.isfinite(value))
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return False


def _scalar_key(value: Any) -> tuple[str, Any]:
    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float)):
        return ("num", Decimal(str(value)))
    return ("str", value)


def _eval_range(val: Any, pred: Mapping[str, Any]) -> tuple[bool, str]:
    if isinstance(val, bool) or not isinstance(val, (int, float, Decimal)):
        return False, "NON_NUMERIC_VALUE"
    if isinstance(val, float) and not math.isfinite(val):
        return False, "NON_FINITE_VALUE"
    dec = Decimal(str(val))
    if "min" in pred and dec < Decimal(str(pred["min"])):
        return False, "BELOW_MIN"
    if "max" in pred and dec > Decimal(str(pred["max"])):
        return False, "ABOVE_MAX"
    return True, "OK"


def _eval_length(val: Any, pred: Mapping[str, Any]) -> tuple[bool, str]:
    if not isinstance(val, (str, list)):
        return False, "NON_SIZED_VALUE"
    size = len(val)
    if "min" in pred and size < int(pred["min"]):
        return False, "LENGTH_BELOW_MIN"
    if "max" in pred and size > int(pred["max"]):
        return False, "LENGTH_ABOVE_MAX"
    return True, "OK"


def _eval_predicate(actual: Any, pred: Mapping[str, Any]) -> tuple[bool, str]:
    op = pred["op"]
    val = _resolve_path(actual, pred["path"])
    if op == "exists":
        return (val is not _MISSING, "MISSING_PATH" if val is _MISSING else "OK")
    if op == "absent":
        return (val is _MISSING, "UNEXPECTED_PATH_PRESENT" if val is not _MISSING else "OK")
    if val is _MISSING:
        return False, "MISSING_PATH"
    if op == "eq":
        return (_strict_json_equal(val, pred["value"]), "VALUE_MISMATCH")
    if op == "type":
        return (_json_type_matches(val, pred["type"]), "TYPE_MISMATCH")
    if op == "in":
        return (any(_strict_json_equal(val, opt) for opt in pred["values"]), "NOT_IN_ALLOWED_VALUES")
    if op == "range":
        return _eval_range(val, pred)
    if op == "length":
        return _eval_length(val, pred)
    if op == "set_eq":
        if not isinstance(val, list) or not all(_is_scalar(item) for item in val):
            return False, "NOT_SCALAR_ARRAY"
        return (
            {_scalar_key(i) for i in val} == {_scalar_key(i) for i in pred["values"]},
            "SET_MISMATCH",
        )
    return False, "UNSUPPORTED_OP"


def evaluate_assertions(actual_output: Any, expected_output: Any) -> AssertionEvaluationResult:
    """Deterministically evaluate a validated `$aof_assertions` envelope against actual output."""
    normalized = validate_assertion_envelope(expected_output)
    predicates = normalized[ASSERTION_ENVELOPE_KEY]["all"]
    failed: list[dict[str, Any]] = []
    passed_count = 0
    for idx, pred in enumerate(predicates):
        ok, reason = _eval_predicate(actual_output, pred)
        if ok:
            passed_count += 1
        else:
            failed.append(
                {
                    "index": idx,
                    "op": pred["op"],
                    "path": pred["path"],
                    "reason": reason,
                }
            )
    return AssertionEvaluationResult(
        passed=len(failed) == 0,
        total_predicates=len(predicates),
        passed_predicates=passed_count,
        failed_predicates=tuple(failed),
    )
