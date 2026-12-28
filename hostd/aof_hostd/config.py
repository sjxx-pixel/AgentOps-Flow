import base64
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

ROOT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_LINUX_MACHINE_ID_PATHS = (
    Path("/etc/machine-id"),
    Path("/var/lib/dbus/machine-id"),
)
_LINUX_ENC_PREFIX = b"aof-lx1:"
_FALLBACK_ID_RE = re.compile(r"^[0-9a-f]{32,128}$")


def loopback(url: str) -> str:
    cleaned = url.strip()
    if cleaned.startswith("pipe://"):
        pipe_name = cleaned[len("pipe://") :]
        if not re.fullmatch(r"\\\\\.\\pipe\\[A-Za-z0-9._-]{1,120}", pipe_name):
            raise ValueError("Expected local Windows Named Pipe path (pipe://\\\\.\\pipe\\...)")
        return cleaned
    if cleaned.startswith("unix://"):
        sock_path = cleaned[len("unix://") :]
        if not sock_path.startswith("/") or ".." in sock_path.split("/"):
            raise ValueError("Expected normalized absolute Unix socket path (unix:///...)")
        return cleaned
    if (
        not re.fullmatch(
            r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?/?", cleaned
        )
        or urlsplit(cleaned).port == 0
    ):
        raise ValueError("Expected loopback HTTP origin or local IPC pipe:// / unix:// endpoint")
    return cleaned.rstrip("/")


def is_wsl2() -> bool:
    """Detect whether this Linux environment is running under WSL2."""
    if not sys.platform.startswith("linux"):
        return False
    if os.environ.get("WSL_INTEROP") or os.environ.get("WSL_DISTRO_NAME"):
        return True
    for probe_path in ("/proc/sys/kernel/osrelease", "/proc/version"):
        try:
            text = Path(probe_path).read_text(encoding="ascii", errors="ignore").lower()
        except OSError:
            continue
        if "microsoft" in text or "wsl" in text:
            return True
    return False


def detect_os_family() -> str:
    """Return the platform OS family literal matching the Control Plane schema."""
    if os.name == "nt":
        return "WINDOWS"
    if sys.platform.startswith("linux"):
        return "WSL2" if is_wsl2() else "LINUX"
    raise NotImplementedError("Host companion is supported on Windows and Linux")


def _default_state_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "AgentOpsFlow" / "hostd"
    if sys.platform.startswith("linux"):
        base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        return Path(base) / "agentopsflow" / "hostd"
    raise NotImplementedError("Host companion is supported on Windows and Linux")


def _ensure_private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass


def _lock_handle(lock_file) -> None:
    lock_file.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        return
    if sys.platform.startswith("linux"):
        import fcntl

        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    raise NotImplementedError("Host companion is supported on Windows and Linux")


def _unlock_handle(lock_file) -> None:
    try:
        lock_file.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        elif sys.platform.startswith("linux"):
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def state_lock(directory: Path, timeout: float = 2.0) -> Iterator[None]:
    """Short-lived exclusive file lock coordinating state.json read-modify-write."""
    _ensure_private_dir(directory)
    lock_path = directory / "state.lock"
    deadline = time.monotonic() + max(0.05, timeout)
    with lock_path.open("a+b") as lock_file:
        if os.name != "nt":
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
        while True:
            try:
                _lock_handle(lock_file)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("State lock busy") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            _unlock_handle(lock_file)


def _write_private_bytes(path: Path, payload: bytes) -> None:
    _ensure_private_dir(path.parent)
    with NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as tmp:
        tmp.write(payload)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_name = tmp.name
    try:
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _check_regular_private_file(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False
    if os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077) != 0:
        return False
    return True


def _linux_master_key(state_dir: Path, *, create: bool) -> bytes:
    key_path = state_dir / "host.key"
    if key_path.exists() or key_path.is_symlink():
        if not _check_regular_private_file(key_path):
            raise RuntimeError("HOST_KEY_UNAVAILABLE")
        raw = key_path.read_bytes()
        if len(raw) != 32:
            raise RuntimeError("HOST_KEY_UNAVAILABLE")
        return raw
    if not create:
        raise RuntimeError("HOST_KEY_UNAVAILABLE")
    raw = secrets.token_bytes(32)
    _write_private_bytes(key_path, raw)
    return raw


def _ctr_keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    blocks = bytearray()
    counter = 0
    while len(blocks) < length:
        blocks.extend(
            hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        )
        counter += 1
    return bytes(blocks[:length])


def _protect_linux(
    raw: bytes, state_dir: Path, fingerprint: str, *, decrypt: bool = False
) -> bytes:
    master = _linux_master_key(state_dir, create=not decrypt)
    enc_key = hmac.new(
        master, f"aof-lx1-enc:{fingerprint}".encode(), hashlib.sha256
    ).digest()
    mac_key = hmac.new(
        master, f"aof-lx1-mac:{fingerprint}".encode(), hashlib.sha256
    ).digest()
    if not decrypt:
        nonce = secrets.token_bytes(16)
        stream = _ctr_keystream(enc_key, nonce, len(raw))
        ciphertext = bytes(a ^ b for a, b in zip(raw, stream, strict=True))
        header_and_ct = _LINUX_ENC_PREFIX + nonce + ciphertext
        tag = hmac.new(mac_key, header_and_ct, hashlib.sha256).digest()
        return header_and_ct + tag
    min_len = len(_LINUX_ENC_PREFIX) + 16 + 32
    if len(raw) < min_len or not raw.startswith(_LINUX_ENC_PREFIX):
        raise RuntimeError("HOST_SECRET_UNAVAILABLE")
    header_and_ct = raw[:-32]
    tag = raw[-32:]
    expected_tag = hmac.new(mac_key, header_and_ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise RuntimeError("HOST_SECRET_UNAVAILABLE")
    nonce_start = len(_LINUX_ENC_PREFIX)
    nonce = header_and_ct[nonce_start : nonce_start + 16]
    ciphertext = header_and_ct[nonce_start + 16 :]
    stream = _ctr_keystream(enc_key, nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream, strict=True))


def _protect_win32(raw: bytes, *, decrypt: bool = False) -> bytes:
    """Use current-user Windows DPAPI. Never fall back to a cleartext key."""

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


def _protect(
    raw: bytes,
    *,
    decrypt: bool = False,
    state_dir: Path | None = None,
    fingerprint: str | None = None,
) -> bytes:
    if os.name == "nt":
        return _protect_win32(raw, decrypt=decrypt)
    if sys.platform.startswith("linux"):
        if state_dir is None or not fingerprint:
            raise RuntimeError("HOST_KEY_UNAVAILABLE")
        return _protect_linux(raw, state_dir, fingerprint, decrypt=decrypt)
    raise NotImplementedError("Host companion key storage is supported on Windows and Linux")


def _read_linux_machine_id() -> str | None:
    for candidate in _LINUX_MACHINE_ID_PATHS:
        try:
            raw = candidate.read_text(encoding="ascii", errors="ignore").strip().lower()
        except OSError:
            continue
        cleaned = raw.replace("-", "")
        if len(cleaned) >= 16 and cleaned.isalnum() and set(cleaned) != {"0"}:
            return cleaned
    return None


def _linux_host_fingerprint(
    state_dir: Path | None,
    *,
    allow_create_fallback: bool = False,
    pending_fallback: str | None = None,
) -> tuple[str, str | None]:
    prefix = "aof-hostd-wsl2-v1" if is_wsl2() else "aof-hostd-linux-v1"
    machine_id = _read_linux_machine_id()
    if machine_id is not None:
        digest = hashlib.sha256(f"{prefix}:{machine_id}".encode()).hexdigest()
        return digest, None
    if state_dir is None:
        raise RuntimeError("HOST_IDENTITY_UNAVAILABLE")
    fallback_path = state_dir / "host_identity"
    if fallback_path.exists() or fallback_path.is_symlink():
        if not _check_regular_private_file(fallback_path):
            raise RuntimeError("HOST_IDENTITY_UNAVAILABLE")
        token = fallback_path.read_text(encoding="ascii", errors="ignore").strip().lower()
        if not _FALLBACK_ID_RE.fullmatch(token):
            raise RuntimeError("HOST_IDENTITY_UNAVAILABLE")
        digest = hashlib.sha256(f"{prefix}:fallback:{token}".encode()).hexdigest()
        return digest, None
    if pending_fallback and _FALLBACK_ID_RE.fullmatch(pending_fallback):
        digest = hashlib.sha256(f"{prefix}:fallback:{pending_fallback}".encode()).hexdigest()
        return digest, pending_fallback
    if allow_create_fallback:
        token = secrets.token_hex(32)
        digest = hashlib.sha256(f"{prefix}:fallback:{token}".encode()).hexdigest()
        return digest, token
    raise RuntimeError("HOST_IDENTITY_UNAVAILABLE")


def _win32_host_fingerprint() -> str:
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


def _physical_host_fingerprint(
    state_dir: Path | None = None,
    *,
    allow_create_fallback: bool = False,
    pending_fallback: str | None = None,
) -> tuple[str, str | None]:
    """Derive a stable physical host fingerprint. Fail closed on error."""
    if os.name == "nt":
        return _win32_host_fingerprint(), None
    if sys.platform.startswith("linux"):
        return _linux_host_fingerprint(
            state_dir,
            allow_create_fallback=allow_create_fallback,
            pending_fallback=pending_fallback,
        )
    raise NotImplementedError("Physical host identity is supported on Windows and Linux")


def _validate_physical_fingerprint(
    existing: object,
    state_dir: Path | None = None,
    *,
    pending_fallback: str | None = None,
) -> str:
    """Strictly validate an existing physical host fingerprint against this host."""
    current, _ = _physical_host_fingerprint(
        state_dir, allow_create_fallback=False, pending_fallback=pending_fallback
    )
    if not isinstance(existing, str) or existing != current:
        raise RuntimeError("HOST_IDENTITY_UNAVAILABLE")
    return current


class Config:
    def __init__(self, state_dir: str | Path | None = None):
        directory = (
            state_dir or os.getenv("AOF_HOSTD_STATE_DIR") or _default_state_dir()
        )
        self.directory = Path(directory).absolute()
        self.path = self.directory / "state.json"
        self._pending_fallback_id: str | None = None
        if self.path.exists():
            self.data = json.loads(self._read_state_text())
            fp = _validate_physical_fingerprint(
                self.data.get("host_fingerprint"), self.directory
            )
            self.data["host_fingerprint"] = fp
            if self.data.get("device_secret"):
                self.data["device_secret"] = _protect(
                    base64.b64decode(self.data["device_secret"]),
                    decrypt=True,
                    state_dir=self.directory,
                    fingerprint=fp,
                ).decode()
            if self.data.get("directory_identity_secret"):
                self.data["directory_identity_secret"] = _protect(
                    base64.b64decode(self.data["directory_identity_secret"]),
                    decrypt=True,
                    state_dir=self.directory,
                    fingerprint=fp,
                ).decode()
            loopback(self.data["control_plane_url"])
        else:
            fp, pending = _physical_host_fingerprint(
                self.directory, allow_create_fallback=True
            )
            self._pending_fallback_id = pending
            self.data = dict(
                control_plane_url="http://127.0.0.1:18000",
                host_id=None,
                workspace_id=None,
                host_fingerprint=fp,
                device_key_id=None,
                device_secret=None,
                directory_identity_key_id=None,
                directory_identity_secret=None,
                roots={},
                active_runtimes={},
            )
        roots = self.data.get("roots")
        self._loaded_roots: dict[str, str] = (
            dict(roots) if isinstance(roots, dict) else {}
        )

    def _read_state_text(self) -> str:
        for attempt in range(5):
            try:
                return self.path.read_text(encoding="utf8")
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.01 * (attempt + 1))
        return self.path.read_text(encoding="utf8")

    def _read_disk_roots(self) -> dict[str, str] | None:
        if not self.path.exists():
            return None
        try:
            raw = json.loads(self._read_state_text())
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or not isinstance(raw.get("roots"), dict):
            return None
        return {
            k: v
            for k, v in raw["roots"].items()
            if isinstance(k, str) and isinstance(v, str)
        }

    def _apply_disk_roots(self, disk_roots: dict[str, str]) -> None:
        roots_obj = self.data.get("roots")
        if isinstance(roots_obj, dict):
            roots_obj.clear()
            roots_obj.update(disk_roots)
        else:
            self.data["roots"] = dict(disk_roots)
        self._loaded_roots = dict(disk_roots)

    def reload_roots(self) -> dict[str, str]:
        """Refresh authorized roots from disk under state.lock without clobbering unsaved edits."""
        if not self.path.exists():
            return self.data["roots"]
        with state_lock(self.directory):
            if self.data.get("roots") != self._loaded_roots:
                return self.data["roots"]
            disk_roots = self._read_disk_roots()
            if disk_roots is not None:
                self._apply_disk_roots(disk_roots)
        return self.data["roots"]

    def mutate_roots(self, mutator: Callable[[dict[str, str]], None]) -> None:
        """Atomically reload state.json under state.lock, mutate only roots, and save."""
        with state_lock(self.directory):
            fresh = Config(self.directory)
            mutator(fresh.data["roots"])
            fresh._save_unlocked(preserve_disk_roots=False)
            self.data = fresh.data
            self._loaded_roots = dict(fresh.data["roots"])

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

    def _save_unlocked(self, *, preserve_disk_roots: bool | None = None) -> None:
        fp = _validate_physical_fingerprint(
            self.data.get("host_fingerprint"),
            self.directory,
            pending_fallback=self._pending_fallback_id,
        )
        self.data["host_fingerprint"] = fp
        _ensure_private_dir(self.directory)
        should_preserve = (
            preserve_disk_roots
            if preserve_disk_roots is not None
            else (self.data.get("roots") == self._loaded_roots)
        )
        if should_preserve and self.path.exists():
            disk_roots = self._read_disk_roots()
            if disk_roots is not None:
                self._apply_disk_roots(disk_roots)
        if self._pending_fallback_id is not None:
            fallback_path = self.directory / "host_identity"
            if not fallback_path.exists():
                _write_private_bytes(
                    fallback_path, (self._pending_fallback_id + "\n").encode("ascii")
                )
            self._pending_fallback_id = None
        data = self.data.copy()
        if data.get("device_secret"):
            data["device_secret"] = base64.b64encode(
                _protect(
                    data["device_secret"].encode(),
                    state_dir=self.directory,
                    fingerprint=fp,
                )
            ).decode()
        if data.get("directory_identity_secret"):
            data["directory_identity_secret"] = base64.b64encode(
                _protect(
                    data["directory_identity_secret"].encode(),
                    state_dir=self.directory,
                    fingerprint=fp,
                )
            ).decode()
        with NamedTemporaryFile(
            mode="w", encoding="utf8", dir=self.directory, delete=False
        ) as f:
            json.dump(data, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
            tmp_name = f.name
        try:
            if os.name != "nt":
                os.chmod(tmp_name, 0o600)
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
        roots = self.data.get("roots")
        self._loaded_roots = dict(roots) if isinstance(roots, dict) else {}

    def save(self, *, preserve_disk_roots: bool | None = None):
        _validate_physical_fingerprint(
            self.data.get("host_fingerprint"),
            self.directory,
            pending_fallback=self._pending_fallback_id,
        )
        with state_lock(self.directory):
            self._save_unlocked(preserve_disk_roots=preserve_disk_roots)

    def root(self, key: str) -> Path:
        if not ROOT_KEY.fullmatch(key) or key not in self.data["roots"]:
            raise ValueError("ROOT_UNAVAILABLE")
        return Path(self.data["roots"][key])
