import hashlib
import hmac
import secrets
from datetime import timedelta
from collections.abc import Callable
import jwt
from pydantic import SecretBytes
from app.adapters.protocols import LoginProof, TokenGrant
from app.core.context import Principal
from app.core.errors import unauthenticated
from app.models.base import utcnow


def password_hash(password: bytes, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password, salt, 600_000)
    return salt.hex() + "$" + digest.hex()


class LocalJwtIdentityAdapter:
    def __init__(
        self,
        key: bytes,
        lookup: Callable[[str, str], tuple[str, str] | None],
        *,
        session_ttl_minutes: int = 30,
    ):
        if len(key) < 32:
            raise ValueError("JWT key must contain at least 32 bytes")
        self.key = key
        self.lookup = lookup
        self.session_ttl_minutes = max(5, int(session_ttl_minutes))
        self.dummy_hash = password_hash(secrets.token_bytes(32))

    def issue(self, workspace_id: str, subject_id: str) -> TokenGrant:
        expires = utcnow() + timedelta(minutes=self.session_ttl_minutes)
        claims = {
            "sub": subject_id,
            "wid": workspace_id,
            "exp": expires,
            "iss": "agentopsflow",
            "aud": "agentopsflow-api",
        }
        return TokenGrant(jwt.encode(claims, self.key, algorithm="HS256"), expires)

    def login(self, workspace_id: str, proof: LoginProof) -> TokenGrant:
        result = self.lookup(workspace_id, proof.subject)
        stored = result[1].removeprefix("bootstrap:") if result else self.dummy_hash
        if stored == "consumed":
            stored = self.dummy_hash
            result = None
        candidate = password_hash(
            proof.password.get_secret_value(), bytes.fromhex(stored.split("$")[0])
        )
        if not hmac.compare_digest(candidate, stored) or not result:
            raise unauthenticated()
        return self.issue(workspace_id, result[0])

    def verify(self, bearer: SecretBytes) -> Principal:
        try:
            claims = jwt.decode(
                bearer.get_secret_value(),
                self.key,
                algorithms=["HS256"],
                issuer="agentopsflow",
                audience="agentopsflow-api",
                options={"require": ["sub", "wid", "exp", "aud", "iss"]},
            )
            return Principal(claims["sub"], claims["wid"])
        except jwt.InvalidTokenError:
            raise unauthenticated() from None
