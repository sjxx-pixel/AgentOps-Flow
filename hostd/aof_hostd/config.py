import base64
import ctypes
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

ROOT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def loopback(url: str) -> str:
    if (
        not re.fullmatch(
            r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?/?", url
        )
        or urlsplit(url).port == 0
    ):
        raise ValueError("Expected loopback HTTP origin")
    return url.rstrip("/")


def _protect(raw: bytes, *, decrypt: bool = False) -> bytes:
    """Use current-user Windows DPAPI. Never fall back to a cleartext key."""
    if os.name != "nt":
        raise NotImplementedError("Native key storage outside Windows is P10-D")

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    source = ctypes.create_string_buffer(raw)
    incoming = Blob(len(raw), ctypes.addressof(source))
    result = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    action = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not action(
        ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(result)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def _physical_host_fingerprint() -> str:
    """Derive a stable physical Windows host fingerprint. Fail closed on error."""
    if os.name != "nt":
        raise NotImplementedError("Physical host identity outside Windows is P10-D")
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0),
        ) as key:
            guid, _ = winreg.QueryValueEx(key, "MachineGuid")
    except OSError as exc:
        raise RuntimeError("HOST_IDENTITY_UNAVAILABLE") from exc
    if not isinstance(guid, str) or not guid.strip():
        raise RuntimeError("HOST_IDENTITY_UNAVAILABLE")
    return hashlib.sha256(
        f"aof-hostd-win32-v1:{guid.strip().lower()}".encode()
    ).hexdigest()


def _validate_physical_fingerprint(existing: object) -> str:
    """Strictly validate an existing physical host fingerprint against this host."""
    current = _physical_host_fingerprint()
    if not isinstance(existing, str) or existing != current:
        raise RuntimeError("HOST_IDENTITY_UNAVAILABLE")
    return current


class Config:
    def __init__(self, state_dir: str | Path | None = None):
        directory = (
            state_dir
            or os.getenv("AOF_HOSTD_STATE_DIR")
            or Path(os.environ["LOCALAPPDATA"]) / "AgentOpsFlow" / "hostd"
        )
        self.directory = Path(directory).absolute()
        self.path = self.directory / "state.json"
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf8"))
            self.data["host_fingerprint"] = _validate_physical_fingerprint(
                self.data.get("host_fingerprint")
            )
            if self.data.get("device_secret"):
                self.data["device_secret"] = _protect(
                    base64.b64decode(self.data["device_secret"]), decrypt=True
                ).decode()
            if self.data.get("directory_identity_secret"):
                self.data["directory_identity_secret"] = _protect(
                    base64.b64decode(self.data["directory_identity_secret"]),
                    decrypt=True,
                ).decode()
            loopback(self.data["control_plane_url"])
        else:
            self.data = dict(
                control_plane_url="http://127.0.0.1:18000",
                host_id=None,
                workspace_id=None,
                host_fingerprint=_physical_host_fingerprint(),
                device_key_id=None,
                device_secret=None,
                directory_identity_key_id=None,
                directory_identity_secret=None,
                roots={},
                active_runtimes={},
            )

    def directory_identity_key(self) -> tuple[str, bytes]:
        """Return a host-local persistent HMAC key for opaque directory identity."""
        key_id = self.data.get("directory_identity_key_id")
        secret_hex = self.data.get("directory_identity_secret")
        if (
            isinstance(key_id, str)
            and key_id
            and isinstance(secret_hex, str)
            and len(secret_hex) == 64
        ):
            try:
                return key_id, bytes.fromhex(secret_hex)
            except ValueError:
                pass
        raw = secrets.token_bytes(32)
        key_id = hashlib.sha256(raw).hexdigest()[:16]
        self.data["directory_identity_key_id"] = key_id
        self.data["directory_identity_secret"] = raw.hex()
        try:
            self.save()
        except OSError:
            pass
        return key_id, raw

    def save(self):
        self.data["host_fingerprint"] = _validate_physical_fingerprint(
            self.data.get("host_fingerprint")
        )
        self.directory.mkdir(parents=True, exist_ok=True)
        data = self.data.copy()
        if data.get("device_secret"):
            data["device_secret"] = base64.b64encode(
                _protect(data["device_secret"].encode())
            ).decode()
        if data.get("directory_identity_secret"):
            data["directory_identity_secret"] = base64.b64encode(
                _protect(data["directory_identity_secret"].encode())
            ).decode()
        with NamedTemporaryFile(
            mode="w", encoding="utf8", dir=self.directory, delete=False
        ) as f:
            json.dump(data, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
            tmp_name = f.name
        try:
            for attempt in range(5):
                try:
                    os.replace(tmp_name, self.path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def root(self, key: str) -> Path:
        if not ROOT_KEY.fullmatch(key) or key not in self.data["roots"]:
            raise ValueError("ROOT_UNAVAILABLE")
        return Path(self.data["roots"][key])
