import base64
import json
import os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretBytes
from app.adapters.protocols import SealedSecret
from app.core.context import AccessContext


class LocalEncryptedSecretAdapter:
    def __init__(self, key: bytes):
        self.cipher = AESGCM(key)

    def seal(
        self, ctx: AccessContext, credential_id: str, value: SecretBytes
    ) -> SealedSecret:
        nonce = os.urandom(12)
        aad = json.dumps([ctx.workspace_id, credential_id]).encode()
        data = self.cipher.encrypt(nonce, value.get_secret_value(), aad)
        return SealedSecret(base64.b64encode(nonce + data).decode(), "v1")

    def open(
        self, ctx: AccessContext, credential_id: str, sealed: SealedSecret
    ) -> SecretBytes:
        if sealed.key_version != "v1":
            raise ValueError("Unsupported key version")
        data = base64.b64decode(sealed.ciphertext, validate=True)
        aad = json.dumps([ctx.workspace_id, credential_id]).encode()
        return SecretBytes(self.cipher.decrypt(data[:12], data[12:], aad))
