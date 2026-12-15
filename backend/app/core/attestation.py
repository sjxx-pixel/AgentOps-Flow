"""Local Ed25519 manifest attestation signing and verification for protected evaluations."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from app.core.config import installation_secret

MANIFEST_V2_DOMAIN = b"agentopsflow.eval.manifest.v2\n"


class AttestationError(ValueError):
    """Raised when Ed25519 manifest attestation verification fails."""


def canonical_manifest_bytes(payload: Any) -> bytes:
    """Serialize manifest payloads deterministically for hashing and Ed25519 signing."""
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")


def manifest_digest(payload: Any) -> str:
    return hashlib.sha256(canonical_manifest_bytes(payload)).hexdigest()


def sha256_str(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def compute_judge_fingerprint(
    *,
    judge_model: str,
    resolved_model_revision: str,
    scoring_prompt_sha256: str,
    rubric_sha256: str,
    sampling_decoding_params_sha256: str,
    calibration_dataset_version_id: str,
    evidence_dependency_sha256: str | None = None,
) -> str:
    """Compute canonical 6-tuple (+ optional evidence dependency) Judge configuration fingerprint."""
    return manifest_digest(
        {
            "version": 1,
            "judge_model": judge_model.strip(),
            "resolved_model_revision": resolved_model_revision.strip(),
            "scoring_prompt_sha256": scoring_prompt_sha256.lower(),
            "rubric_sha256": rubric_sha256.lower(),
            "sampling_decoding_params_sha256": sampling_decoding_params_sha256.lower(),
            "calibration_dataset_version_id": str(calibration_dataset_version_id),
            "evidence_dependency_sha256": (
                evidence_dependency_sha256.lower()
                if evidence_dependency_sha256
                else None
            ),
        }
    )


def compute_judge_config_fingerprint(judge_config: Mapping[str, Any]) -> str:
    """Compute canonical 6-tuple Judge fingerprint from a structured aof_judge_config mapping."""
    if not isinstance(judge_config, Mapping):
        raise ValueError("Invalid aof_judge_config mapping")
    required = (
        "judge_model",
        "resolved_model_revision",
        "scoring_prompt_sha256",
        "rubric_sha256",
        "sampling_decoding_params_sha256",
        "calibration_dataset_version_id",
    )
    for key in required:
        val = judge_config.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Missing or invalid aof_judge_config.{key}")
    dep = judge_config.get("evidence_dependency_sha256")
    if dep is not None and (not isinstance(dep, str) or not dep.strip()):
        raise ValueError("Invalid aof_judge_config.evidence_dependency_sha256")
    return compute_judge_fingerprint(
        judge_model=judge_config["judge_model"],
        resolved_model_revision=judge_config["resolved_model_revision"],
        scoring_prompt_sha256=judge_config["scoring_prompt_sha256"],
        rubric_sha256=judge_config["rubric_sha256"],
        sampling_decoding_params_sha256=judge_config["sampling_decoding_params_sha256"],
        calibration_dataset_version_id=judge_config["calibration_dataset_version_id"],
        evidence_dependency_sha256=dep,
    )


def verify_six_tuple_judge_config(
    env_fp: Any,
    *,
    expected_fingerprint: str,
    expected_model: str | None = None,
    expected_revision: str | None = None,
) -> bool:
    """Strictly verify canonical 6-component aof_judge_config inside env_fingerprint_json."""
    if not isinstance(env_fp, Mapping):
        return False
    judge_cfg = env_fp.get("aof_judge_config")
    if not isinstance(judge_cfg, Mapping):
        return False
    try:
        recomputed = compute_judge_config_fingerprint(judge_cfg)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    if recomputed != expected_fingerprint:
        return False
    if expected_model is not None and str(judge_cfg["judge_model"]).strip() != expected_model.strip():
        return False
    if (
        expected_revision is not None
        and str(judge_cfg["resolved_model_revision"]).strip() != expected_revision.strip()
    ):
        return False
    return True


def project_input_only_case_dict(case: Mapping[str, Any]) -> dict[str, Any]:
    """Project ONLY input fields for untrusted SUT execution (strictly strips expected_*)."""
    return {
        "case_key": case["case_key"],
        "category": case["category"],
        "tags_json": list(case.get("tags_json") or []),
        "is_critical": bool(case.get("is_critical")),
        "input_json": case["input_json"],
        "input_hash": manifest_digest(case["input_json"]),
    }


def serialize_projected_inputs_jsonl(cases: Iterable[Mapping[str, Any]]) -> tuple[bytes, str]:
    """Deterministically serialize projected input-only cases to NDJSON and return (bytes, sha256)."""
    ordered = sorted(cases, key=lambda c: c["case_key"])
    buf = bytearray()
    for case in ordered:
        buf.extend(canonical_manifest_bytes(project_input_only_case_dict(case)) + b"\n")
    raw = bytes(buf)
    return raw, hashlib.sha256(raw).hexdigest()


def load_or_bootstrap_verifier_public_key(
    private_key_path: Path, public_key_path: Path | None = None
) -> tuple[str, Ed25519PublicKey]:
    """Load ONLY the verifier Ed25519 public key for the Control Plane (bootstrapping once in Developer mode)."""
    pub_path = public_key_path or private_key_path.with_suffix(".pub")
    if pub_path.exists():
        loaded = serialization.load_pem_public_key(pub_path.read_bytes())
        if not isinstance(loaded, Ed25519PublicKey):
            raise AttestationError("Trusted verifier key must be an Ed25519 public key")
        return public_key_id(loaded), loaded
    # Developer single-node first boot: materialize keypair once on disk and discard private key from Control Plane RAM.
    signer = LocalEd25519Signer.from_installation_file(private_key_path)
    pub_pem = installation_secret(pub_path, lambda: signer.public_key_pem)
    loaded = serialization.load_pem_public_key(pub_pem)
    if not isinstance(loaded, Ed25519PublicKey):
        raise AttestationError("Trusted verifier key must be an Ed25519 public key")
    return public_key_id(loaded), loaded


def public_key_id(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return hashlib.sha256(raw).hexdigest()


class LocalEd25519Signer:
    """Developer-edition local Ed25519 signer isolated from untrusted SUT execution."""

    def __init__(self, private_key: Ed25519PrivateKey):
        self._private_key = private_key
        self._public_key = private_key.public_key()
        self.key_id = public_key_id(self._public_key)

    @classmethod
    def generate(cls) -> LocalEd25519Signer:
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_pem(cls, pem_bytes: bytes) -> LocalEd25519Signer:
        loaded = serialization.load_pem_private_key(pem_bytes, password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise AttestationError("Verifier key must be an Ed25519 private key")
        return cls(loaded)

    @classmethod
    def from_installation_file(cls, path: Path) -> LocalEd25519Signer:
        def _new_pem() -> bytes:
            key = Ed25519PrivateKey.generate()
            return key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )

        return cls.from_pem(installation_secret(path, _new_pem))

    @property
    def public_key(self) -> Ed25519PublicKey:
        return self._public_key

    @property
    def public_key_pem(self) -> bytes:
        return self._public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    def sign_manifest(self, manifest_body: dict[str, Any]) -> str:
        message = MANIFEST_V2_DOMAIN + canonical_manifest_bytes(manifest_body)
        signature = self._private_key.sign(message)
        return base64.b64encode(signature).decode("ascii")


class VerifierKeyRing:
    """Authoritative registry of Ed25519 public keys trusted by the Control Plane."""

    def __init__(self, keys: dict[str, Ed25519PublicKey] | None = None):
        self._keys: dict[str, Ed25519PublicKey] = dict(keys or {})

    def register(self, public_key: Ed25519PublicKey) -> str:
        kid = public_key_id(public_key)
        self._keys[kid] = public_key
        return kid

    def register_pem(self, pem_bytes: bytes) -> str:
        loaded = serialization.load_pem_public_key(pem_bytes)
        if not isinstance(loaded, Ed25519PublicKey):
            raise AttestationError("Trusted verifier key must be an Ed25519 public key")
        return self.register(loaded)

    def get(self, key_id: str) -> Ed25519PublicKey | None:
        return self._keys.get(key_id)

    def verify_manifest(
        self,
        manifest_body: dict[str, Any],
        *,
        algorithm: str,
        key_id: str,
        signature_b64: str,
        expected_key_id: str | None = None,
    ) -> str:
        if algorithm != "ed25519":
            raise AttestationError("Unsupported attestation algorithm")
        if expected_key_id is not None and key_id != expected_key_id:
            raise AttestationError("Unexpected verifier key_id")
        pub = self._keys.get(key_id)
        if pub is None:
            raise AttestationError("Unknown verifier key_id")
        try:
            signature = base64.b64decode(signature_b64, validate=True)
        except (ValueError, TypeError) as exc:
            raise AttestationError("Malformed attestation signature") from exc
        if len(signature) != 64:
            raise AttestationError("Invalid Ed25519 signature length")
        canonical = canonical_manifest_bytes(manifest_body)
        try:
            pub.verify(signature, MANIFEST_V2_DOMAIN + canonical)
        except InvalidSignature as exc:
            raise AttestationError("Invalid Ed25519 manifest signature") from exc
        return hashlib.sha256(canonical).hexdigest()
