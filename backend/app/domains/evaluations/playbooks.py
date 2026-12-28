"""Immutable, source-attributed static Evaluation Playbooks (ADR-0009, ADR-0016).

Playbooks are static JSON/Markdown methodology artifacts stored under
``templates/evaluations/playbooks/<playbook_id>/<version>/``.
Zero new database domain, zero RAG, zero fine-tuning, zero dynamic plugin loader.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Mapping

from app.core.errors import ServiceError

PLAYBOOK_SCHEMA_VERSION = 1

ALLOWED_PLAYBOOK_OPERATIONS = frozenset(
    {
        "read_project_context",
        "read_authorized_knowledge",
        "read_historical_failures",
        "propose_deterministic_assertions",
        "propose_tool_expectations",
        "propose_context_expectations",
        "propose_judge_rubric",
        "stage_evaluation_candidate",
    }
)

ALLOWED_GRADERS = frozenset({"DETERMINISTIC", "HYBRID", "JUDGE", "HUMAN_REVIEW"})

ALL_PROBE_IDS = (
    "end_to_end_completion",
    "component_isolation",
    "equivalence_partitioning",
    "boundary_values",
    "state_transitions",
    "negative_and_recovery",
    "instruction_conflict",
    "tool_contract",
    "knowledge_grounding",
    "failure_regression",
)


def default_playbooks_root() -> Path:
    """Locate templates/evaluations/playbooks across repo, frozen sidecar, and container layouts."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "templates" / "evaluations" / "playbooks"
        if bundled.is_dir():
            return bundled
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "templates" / "evaluations" / "playbooks"
        if candidate.is_dir():
            return candidate
    return here.parents[4] / "templates" / "evaluations" / "playbooks"


def canonical_manifest_sha256(manifest: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in manifest.items() if k != "version_sha256"}
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class ProbeDefinition:
    probe_id: str
    title: str
    methodology_tags: tuple[str, ...]
    required_inputs: tuple[str, ...]
    preferred_grader: str
    defect_strategy: str


@dataclass(frozen=True)
class ProbeApplicability:
    probe_id: str
    status: str  # "APPLICABLE" | "NOT_APPLICABLE" | "NEEDS_HUMAN_INPUT" | "UNSUPPORTED"
    reason: str
    missing_inputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class LoadedPlaybook:
    playbook_id: str
    version: str
    name: str
    description: str
    schema_version: int
    version_sha256: str
    source_attribution: tuple[dict[str, str], ...]
    methodology_tags: tuple[str, ...]
    required_inputs: tuple[str, ...]
    allowed_operations: tuple[str, ...]
    grader_selection_rules: dict[str, Any]
    anti_circularity_checks: tuple[str, ...]
    output_schema: dict[str, Any]
    probes: tuple[ProbeDefinition, ...]
    instructions_text: str
    examples_json: dict[str, Any]
    bundled_files: dict[str, str]

    def summary(self) -> dict[str, Any]:
        return {
            "playbook_id": self.playbook_id,
            "version": self.version,
            "name": self.name,
            "description": self.description,
            "schema_version": self.schema_version,
            "version_sha256": self.version_sha256,
            "source_attribution": list(self.source_attribution),
            "methodology_tags": list(self.methodology_tags),
            "required_inputs": list(self.required_inputs),
            "allowed_operations": list(self.allowed_operations),
            "grader_selection_rules": dict(self.grader_selection_rules),
            "anti_circularity_checks": list(self.anti_circularity_checks),
            "probes": [
                {
                    "probe_id": p.probe_id,
                    "title": p.title,
                    "methodology_tags": list(p.methodology_tags),
                    "required_inputs": list(p.required_inputs),
                    "preferred_grader": p.preferred_grader,
                    "defect_strategy": p.defect_strategy,
                }
                for p in self.probes
            ],
            "bundled_files": dict(self.bundled_files),
        }


def _safe_bundle_path(version_dir: Path, rel_name: str) -> Path:
    if (
        not isinstance(rel_name, str)
        or not rel_name
        or "/" in rel_name
        or "\\" in rel_name
        or rel_name in {".", ".."}
    ):
        raise ServiceError(422, "PLAYBOOK_INVALID", f"Unsafe bundled file name: {rel_name!r}")
    resolved = (version_dir / rel_name).resolve()
    if resolved.parent != version_dir.resolve() or not resolved.is_file():
        raise ServiceError(422, "PLAYBOOK_INVALID", f"Missing bundled playbook file: {rel_name}")
    return resolved


def _verify_bundled_files(version_dir: Path, raw_bundled: Any) -> tuple[dict[str, str], str, dict[str, Any]]:
    if not isinstance(raw_bundled, Mapping) or "instructions.md" not in raw_bundled or "examples.json" not in raw_bundled:
        raise ServiceError(422, "PLAYBOOK_INVALID", "Playbook must declare instructions.md and examples.json digests")
    verified: dict[str, str] = {}
    instructions_text = ""
    examples_json: dict[str, Any] = {}
    for rel_name, expected_sha in raw_bundled.items():
        if not isinstance(expected_sha, str) or len(expected_sha) != 64:
            raise ServiceError(422, "PLAYBOOK_INVALID", f"Invalid digest for {rel_name}")
        target = _safe_bundle_path(version_dir, rel_name)
        raw_bytes = target.read_bytes()
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != expected_sha:
            raise ServiceError(
                422,
                "PLAYBOOK_DIGEST_MISMATCH",
                f"Playbook bundled file digest mismatch for {rel_name}",
            )
        verified[rel_name] = actual_sha
        if rel_name == "instructions.md":
            instructions_text = raw_bytes.decode("utf-8")
        elif rel_name == "examples.json":
            parsed = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ServiceError(422, "PLAYBOOK_INVALID", "Playbook examples.json must be an object")
            examples_json = parsed
    return verified, instructions_text, examples_json


def _parse_probes(raw_probes: Any) -> tuple[ProbeDefinition, ...]:
    if not isinstance(raw_probes, list) or not raw_probes:
        raise ServiceError(422, "PLAYBOOK_INVALID", "Playbook must define probes")
    probes: list[ProbeDefinition] = []
    seen: set[str] = set()
    for item in raw_probes:
        if not isinstance(item, Mapping):
            raise ServiceError(422, "PLAYBOOK_INVALID", "Invalid probe entry")
        pid = str(item.get("probe_id") or "").strip()
        if pid not in ALL_PROBE_IDS or pid in seen:
            raise ServiceError(422, "PLAYBOOK_INVALID", f"Invalid or duplicate probe_id: {pid}")
        seen.add(pid)
        grader = str(item.get("preferred_grader") or "")
        if grader not in ALLOWED_GRADERS:
            raise ServiceError(422, "PLAYBOOK_INVALID", f"Unsupported probe grader: {grader}")
        probes.append(
            ProbeDefinition(
                probe_id=pid,
                title=str(item.get("title") or pid),
                methodology_tags=tuple(str(t) for t in (item.get("methodology_tags") or [])),
                required_inputs=tuple(str(r) for r in (item.get("required_inputs") or [])),
                preferred_grader=grader,
                defect_strategy=str(item.get("defect_strategy") or ""),
            )
        )
    return tuple(probes)


def load_playbook(
    playbook_id: str,
    version: str,
    *,
    root: Path | None = None,
) -> LoadedPlaybook:
    """Load and cryptographically verify a static Evaluation Playbook manifest."""
    if (
        not playbook_id
        or not version
        or any(ch in playbook_id + version for ch in ("/", "\\", ".."))
    ):
        raise ServiceError(422, "PLAYBOOK_INVALID", "Invalid playbook identifier")
    base = (root or default_playbooks_root()).resolve()
    version_dir = (base / playbook_id / version).resolve()
    try:
        version_dir.relative_to(base)
    except ValueError:
        raise ServiceError(422, "PLAYBOOK_INVALID", "Playbook path escapes root") from None
    manifest_path = version_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ServiceError(404, "NOT_FOUND", f"Playbook {playbook_id}@{version} not found")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ServiceError(422, "PLAYBOOK_INVALID", "Unreadable playbook manifest") from exc
    if not isinstance(raw, dict):
        raise ServiceError(422, "PLAYBOOK_INVALID", "Playbook manifest must be a JSON object")
    if raw.get("schema_version") != PLAYBOOK_SCHEMA_VERSION:
        raise ServiceError(422, "PLAYBOOK_INVALID", "Unsupported playbook schema_version")
    if raw.get("playbook_id") != playbook_id or raw.get("version") != version:
        raise ServiceError(422, "PLAYBOOK_INVALID", "Playbook ID/version directory mismatch")

    expected_sha = raw.get("version_sha256")
    computed_sha = canonical_manifest_sha256(raw)
    if not isinstance(expected_sha, str) or expected_sha != computed_sha:
        raise ServiceError(422, "PLAYBOOK_DIGEST_MISMATCH", "Playbook manifest version_sha256 mismatch")

    raw_ops = raw.get("allowed_operations")
    if not isinstance(raw_ops, list) or not raw_ops:
        raise ServiceError(422, "PLAYBOOK_INVALID", "Playbook allowed_operations required")
    unknown_ops = [op for op in raw_ops if op not in ALLOWED_PLAYBOOK_OPERATIONS]
    if unknown_ops:
        raise ServiceError(
            422,
            "PLAYBOOK_INVALID",
            f"Unsupported playbook operations: {', '.join(map(str, unknown_ops))}",
        )

    bundled_files, instructions_text, examples_json = _verify_bundled_files(
        version_dir, raw.get("bundled_files")
    )
    probes = _parse_probes(raw.get("probes"))
    sources = raw.get("source_attribution")
    if not isinstance(sources, list) or not sources:
        raise ServiceError(422, "PLAYBOOK_INVALID", "Playbook source_attribution required")

    return LoadedPlaybook(
        playbook_id=playbook_id,
        version=version,
        name=str(raw.get("name") or playbook_id),
        description=str(raw.get("description") or ""),
        schema_version=PLAYBOOK_SCHEMA_VERSION,
        version_sha256=computed_sha,
        source_attribution=tuple(
            {str(k): str(v) for k, v in item.items()}
            for item in sources
            if isinstance(item, Mapping)
        ),
        methodology_tags=tuple(str(t) for t in (raw.get("methodology_tags") or [])),
        required_inputs=tuple(str(r) for r in (raw.get("required_inputs") or [])),
        allowed_operations=tuple(str(op) for op in raw_ops),
        grader_selection_rules=dict(raw.get("grader_selection_rules") or {}),
        anti_circularity_checks=tuple(str(c) for c in (raw.get("anti_circularity_checks") or [])),
        output_schema=dict(raw.get("output_schema") or {}),
        probes=probes,
        instructions_text=instructions_text,
        examples_json=examples_json,
        bundled_files=bundled_files,
    )


def list_playbooks(*, root: Path | None = None) -> list[LoadedPlaybook]:
    base = (root or default_playbooks_root()).resolve()
    if not base.is_dir():
        return []
    loaded: list[LoadedPlaybook] = []
    for manifest_path in sorted(base.glob("*/*/manifest.json")):
        version_dir = manifest_path.parent
        playbook_dir = version_dir.parent
        loaded.append(load_playbook(playbook_dir.name, version_dir.name, root=base))
    return loaded


def evaluate_probe_applicability(
    playbook: LoadedPlaybook,
    *,
    available_inputs: set[str],
    requested_probes: list[str] | None = None,
    unsupported_probes: Mapping[str, str] | None = None,
) -> list[ProbeApplicability]:
    """Deterministically evaluate which Playbook probes apply to the available evidence."""
    selected = (
        set(requested_probes)
        if requested_probes
        else {probe.probe_id for probe in playbook.probes}
    )
    unsupported = unsupported_probes or {}
    results: list[ProbeApplicability] = []
    for probe in playbook.probes:
        if probe.probe_id not in selected:
            results.append(
                ProbeApplicability(
                    probe_id=probe.probe_id,
                    status="NOT_APPLICABLE",
                    reason="Not selected for this generation run",
                )
            )
            continue
        if probe.probe_id in unsupported:
            results.append(
                ProbeApplicability(
                    probe_id=probe.probe_id,
                    status="UNSUPPORTED",
                    reason=unsupported[probe.probe_id],
                )
            )
            continue
        missing = tuple(req for req in probe.required_inputs if req not in available_inputs)
        if not missing:
            results.append(
                ProbeApplicability(
                    probe_id=probe.probe_id,
                    status="APPLICABLE",
                    reason="All required evidence inputs are present",
                )
            )
        elif "authoritative_knowledge" in missing and "runtime_knowledge" in available_inputs:
            results.append(
                ProbeApplicability(
                    probe_id=probe.probe_id,
                    status="NEEDS_HUMAN_INPUT",
                    reason="Only runtime/indexed knowledge available; T1/T2 oracle or human adjudication required",
                    missing_inputs=missing,
                )
            )
        else:
            results.append(
                ProbeApplicability(
                    probe_id=probe.probe_id,
                    status="NOT_APPLICABLE",
                    reason=f"Missing required inputs: {', '.join(missing)}",
                    missing_inputs=missing,
                )
            )
    return results
