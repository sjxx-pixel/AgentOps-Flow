"""One-click launcher for AgentOpsFlow with clean Ctrl+C shutdown.

Default mode starts the local Docker Compose stack (frontend + backend + Jenkins)
alongside a paired local host companion (``aof-hostd``) when present, and stops all
AgentOpsFlow-owned services cleanly on Ctrl+C without touching unrelated host
containers or deleting data volumes.

Pass ``--local`` to run native FastAPI (uvicorn) + Vue (Vite) processes directly
without Docker and terminate all launcher-owned process trees on Ctrl+C.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
from urllib.parse import urlsplit
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FRONTEND_PORT = 15173
DEFAULT_BACKEND_PORT = 18000
DEFAULT_JENKINS_PORT = 18080


@dataclass(frozen=True)
class _HostdState:
    status: str  # "paired" | "unpaired" | "invalid_state" | "unsupported_os"
    state_dir: Path | None = None
    control_plane_url: str | None = None
    host_id: str | None = None
    roots_count: int = 0


def _read_dotenv_ports(env_path: Path) -> tuple[int, int, int]:
    ports = {
        "FRONTEND_PORT": DEFAULT_FRONTEND_PORT,
        "BACKEND_PORT": DEFAULT_BACKEND_PORT,
        "JENKINS_PORT": DEFAULT_JENKINS_PORT,
    }
    if not env_path.is_file():
        return (
            ports["FRONTEND_PORT"],
            ports["BACKEND_PORT"],
            ports["JENKINS_PORT"],
        )
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in ports:
            try:
                parsed = int(value.strip().strip('"').strip("'"))
                if 1 <= parsed <= 65535:
                    ports[key] = parsed
            except ValueError:
                pass
    return (
        ports["FRONTEND_PORT"],
        ports["BACKEND_PORT"],
        ports["JENKINS_PORT"],
    )


def _http_ready(url: str, timeout: float = 2.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _open_browser_when_ready(
    frontend_url: str,
    health_url: str,
    stop_event: threading.Event,
    *,
    timeout_seconds: int = 120,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while not stop_event.is_set() and time.monotonic() < deadline:
        if _http_ready(health_url) and _http_ready(frontend_url):
            print(
                f"\n[AgentOpsFlow] Services ready. Opening {frontend_url} "
                "(closing the browser does NOT stop the platform; "
                "press Ctrl+C in this window to stop)...\n",
                flush=True,
            )
            webbrowser.open(frontend_url)
            return
        stop_event.wait(1.5)


def _kill_process_tree(proc: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        killpg = getattr(os, "killpg", None)
        try:
            if killpg is not None:
                killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except OSError:
            proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()


def _terminate_hostd_process(
    proc: subprocess.Popen[bytes] | subprocess.Popen[str],
) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break is not None:
            try:
                proc.send_signal(ctrl_break)
            except (OSError, ValueError):
                pass
        try:
            proc.wait(timeout=4)
            return
        except subprocess.TimeoutExpired:
            pass
    _kill_process_tree(proc)


def _resolve_hostd_state_dir(env: Mapping[str, str] | None = None) -> Path | None:
    source = os.environ if env is None else env
    override = (source.get("AOF_HOSTD_STATE_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        local_appdata = (source.get("LOCALAPPDATA") or "").strip()
        if local_appdata:
            return Path(local_appdata) / "AgentOpsFlow" / "hostd"
        return None
    if sys.platform.startswith("linux"):
        xdg_state = (source.get("XDG_STATE_HOME") or "").strip()
        if xdg_state:
            return Path(xdg_state).expanduser() / "agentopsflow" / "hostd"
        home = (source.get("HOME") or "").strip()
        base = Path(home).expanduser() if home else Path.home()
        return base / ".local" / "state" / "agentopsflow" / "hostd"
    return None


def _inspect_hostd_state(env: Mapping[str, str] | None = None) -> _HostdState:
    if os.name != "nt" and not sys.platform.startswith("linux"):
        return _HostdState(status="unsupported_os")
    state_dir = _resolve_hostd_state_dir(env)
    if state_dir is None:
        return _HostdState(status="unpaired")
    state_path = state_dir / "state.json"
    if not state_path.is_file():
        return _HostdState(status="unpaired", state_dir=state_dir)
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _HostdState(status="invalid_state", state_dir=state_dir)
    if not isinstance(raw, dict):
        return _HostdState(status="invalid_state", state_dir=state_dir)
    required = ("host_id", "workspace_id", "device_key_id", "device_secret")
    if not all(isinstance(raw.get(key), str) and raw[key].strip() for key in required):
        return _HostdState(status="unpaired", state_dir=state_dir)
    control_plane_url = raw.get("control_plane_url")
    roots = raw.get("roots")
    return _HostdState(
        status="paired",
        state_dir=state_dir,
        control_plane_url=(
            control_plane_url.strip()
            if isinstance(control_plane_url, str) and control_plane_url.strip()
            else None
        ),
        host_id=raw["host_id"].strip(),
        roots_count=len(roots) if isinstance(roots, dict) else 0,
    )


def _is_hostd_locked(state_dir: Path | None) -> bool:
    if state_dir is None or (os.name != "nt" and not sys.platform.startswith("linux")):
        return False
    lock_path = state_dir / "hostd.lock"
    if not lock_path.is_file():
        return False
    try:
        with lock_path.open("r+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return True
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
                return False
            import fcntl

            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _resolve_hostd_command(
    root: Path = ROOT,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, str]] | None:
    bin_dir = "Scripts" if os.name == "nt" else "bin"
    exe_name = "aof-hostd.exe" if os.name == "nt" else "aof-hostd"
    candidates = [
        root / "backend" / ".venv" / bin_dir / exe_name,
        root / ".venv" / bin_dir / exe_name,
        Path(sys.executable).resolve().parent / exe_name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return ([str(candidate), "run"], {})

    which_bin = shutil.which("aof-hostd")
    if which_bin:
        return ([which_bin, "run"], {})

    hostd_src = root / "hostd"
    if (hostd_src / "aof_hostd" / "__main__.py").is_file():
        py_name = "python.exe" if os.name == "nt" else "python"
        venv_py = root / "backend" / ".venv" / bin_dir / py_name
        py_bin = str(venv_py) if venv_py.is_file() else sys.executable
        source_env = os.environ if env is None else env
        existing_pp = source_env.get("PYTHONPATH", "")
        merged_pp = (
            f"{hostd_src}{os.pathsep}{existing_pp}" if existing_pp else str(hostd_src)
        )
        return ([py_bin, "-m", "aof_hostd", "run"], {"PYTHONPATH": merged_pp})

    spec = importlib.util.find_spec("aof_hostd")
    if spec is not None:
        return ([sys.executable, "-m", "aof_hostd", "run"], {})
    return None


class _HostdSupervisor:
    def __init__(
        self,
        *,
        enabled: bool,
        frontend_port: int,
        backend_port: int,
        base_env: Mapping[str, str],
        root: Path = ROOT,
        health_timeout_seconds: float | None = None,
    ) -> None:
        self._root = root
        self._base_env = dict(base_env)
        self._health_timeout = health_timeout_seconds
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._stopped = False
        self._cmd: list[str] | None = None
        self._extra_env: dict[str, str] = {}
        self._state = _HostdState(status="unpaired")
        self.enabled = enabled
        self.will_start = False
        self.external_running = False
        self.banner_status = "Disabled (--no-hostd)"
        self.notice: str | None = None

        if not enabled:
            return

        settings_url = f"http://127.0.0.1:{frontend_port}/settings"
        state = _inspect_hostd_state(self._base_env)
        self._state = state
        if state.status == "unsupported_os":
            self.banner_status = "Skipped (Windows/Linux companion)"
            self.notice = (
                "[AgentOpsFlow] Local Host Companion (aof-hostd) auto-launch is "
                "supported on Windows and Linux; starting platform services normally."
            )
            return
        if state.status == "unpaired":
            self.banner_status = "Not paired (optional)"
            self.notice = (
                "[AgentOpsFlow] Local Host Companion (aof-hostd) is not paired yet. "
                f"Pair it in Settings -> Local Hosts ({settings_url}) when needed; "
                "starting platform services normally."
            )
            return
        if state.status == "invalid_state":
            self.banner_status = "State unreadable (skipped)"
            self.notice = (
                "[AgentOpsFlow] Local Host Companion (aof-hostd) state file could not "
                f"be read; re-pair in Settings -> Local Hosts ({settings_url}). "
                "Starting platform services normally."
            )
            return

        resolved = _resolve_hostd_command(root, self._base_env)
        if resolved is None:
            self.banner_status = "Not installed (skipped)"
            self.notice = (
                "[AgentOpsFlow] Local Host Companion (aof-hostd) is not installed; "
                f"see Settings -> Local Hosts ({settings_url}). "
                "Starting platform services normally."
            )
            return
        if _is_hostd_locked(state.state_dir):
            self.external_running = True
            self.banner_status = "Already running externally (left untouched)"
            self.notice = (
                "[AgentOpsFlow] External aof-hostd is already running; skipping "
                "duplicate launch. It will NOT be stopped when this launcher exits."
            )
            return

        self._cmd, self._extra_env = resolved
        self.will_start = True
        target_url = state.control_plane_url or f"http://127.0.0.1:{backend_port}"
        self.banner_status = (
            f"Auto-start enabled (paired -> {target_url}, {state.roots_count} root(s))"
        )
        if state.control_plane_url:
            parsed = urlsplit(state.control_plane_url)
            target_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if target_port != backend_port:
                self.notice = (
                    f"[AgentOpsFlow] Note: paired aof-hostd targets {target_url}, "
                    f"while launcher backend port is {backend_port}."
                )

    def start_when_ready(
        self,
        health_url: str,
        stop_event: threading.Event,
    ) -> None:
        if not self.will_start:
            return
        self._thread = threading.Thread(
            target=self._wait_and_spawn,
            args=(health_url, stop_event),
            daemon=True,
        )
        self._thread.start()

    def _wait_and_spawn(
        self,
        health_url: str,
        stop_event: threading.Event,
    ) -> None:
        deadline = (
            None
            if self._health_timeout is None
            else time.monotonic() + self._health_timeout
        )
        while not stop_event.is_set():
            if _http_ready(health_url):
                self._spawn_if_active(stop_event)
                return
            if deadline is not None and time.monotonic() >= deadline:
                print(
                    "[AgentOpsFlow] Backend did not become ready in time; "
                    "skipping aof-hostd auto-launch.",
                    flush=True,
                )
                return
            stop_event.wait(1.5)

    def _spawn_if_active(self, stop_event: threading.Event) -> None:
        with self._lock:
            if self._stopped or stop_event.is_set() or self._cmd is None:
                return
            if _is_hostd_locked(self._state.state_dir):
                self.external_running = True
                print(
                    "[AgentOpsFlow] External aof-hostd is already running; skipping "
                    "duplicate launch (it will NOT be stopped when this launcher exits).",
                    flush=True,
                )
                return
            env = dict(self._base_env)
            env.update(self._extra_env)
            env["NO_PROXY"] = "127.0.0.1,localhost"
            env["no_proxy"] = "127.0.0.1,localhost"
            popen_kwargs: dict[str, object] = {
                "cwd": str(self._root),
                "env": env,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
            try:
                proc = subprocess.Popen(self._cmd, **popen_kwargs)
            except OSError as exc:
                print(
                    f"[AgentOpsFlow] Failed to start Local Host Companion (aof-hostd): "
                    f"{exc}; platform services will continue running.",
                    file=sys.stderr,
                    flush=True,
                )
                return
            self._proc = proc
            print(
                f"[AgentOpsFlow] Launcher-started aof-hostd is running "
                f"(pid={proc.pid}, host_id={self._state.host_id}). "
                "Stopping this launcher will also stop this aof-hostd and any local "
                "dev services it manages.",
                flush=True,
            )

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            proc = self._proc
            self._proc = None
            external_running = self.external_running
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3)
        if proc is not None and proc.poll() is None:
            print(
                "[AgentOpsFlow] Stopping launcher-started aof-hostd "
                "(its managed local dev services will also stop)...",
                flush=True,
            )
            _terminate_hostd_process(proc)
            print(
                "[AgentOpsFlow] Launcher-started aof-hostd and its managed local "
                "dev services stopped.",
                flush=True,
            )
        elif external_running:
            print(
                "[AgentOpsFlow] External aof-hostd was left running "
                "(not started by this launcher).",
                flush=True,
            )


def _print_banner(
    mode: str,
    frontend_port: int,
    backend_port: int,
    jenkins_port: int | None,
    hostd: _HostdSupervisor | None = None,
) -> None:
    print("=" * 68)
    print(f"  AgentOpsFlow - One-Click Launcher ({mode})")
    print(f"  Frontend: http://127.0.0.1:{frontend_port}")
    print(f"  Backend:  http://127.0.0.1:{backend_port}/docs")
    if jenkins_port is not None:
        print(f"  Jenkins:  http://127.0.0.1:{jenkins_port}")
    if hostd is not None:
        print(f"  Hostd:    {hostd.banner_status}")
    print("  Browser:  Closing the browser tab/window does NOT stop the platform.")
    print(
        "  Stop:     Press Ctrl+C in this window to stop AgentOpsFlow cleanly "
        "(volumes & unrelated containers/processes are preserved)."
    )
    if hostd is not None:
        if hostd.will_start:
            print(
                "            Stopping the platform also stops launcher-started "
                "aof-hostd and any local dev services it manages."
            )
        elif hostd.external_running:
            print(
                "            Externally started aof-hostd will NOT be stopped "
                "by this launcher."
            )
        elif not hostd.enabled:
            print(
                "            Auto-start disabled (--no-hostd); any externally "
                "started aof-hostd is left untouched."
            )
    print("=" * 68, flush=True)


def _run_docker_mode(args: argparse.Namespace) -> int:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        print("[AgentOpsFlow] Docker CLI not found in PATH.", file=sys.stderr)
        return 1

    env_path = ROOT / ".env"
    if not env_path.is_file():
        print(
            "[AgentOpsFlow] Missing .env file. Run scripts/quickstart.ps1 once first "
            "or copy .env.example to .env and set passwords.",
            file=sys.stderr,
        )
        return 1

    frontend_port, backend_port, jenkins_port = _read_dotenv_ports(env_path)

    base_cmd = [docker_bin, "compose"]
    if not args.no_cd:
        base_cmd.extend(["--profile", "cd"])

    up_cmd = [*base_cmd, "up"]
    if args.build:
        up_cmd.append("--build")

    env = os.environ.copy()
    env.setdefault("BIND_HOST", "127.0.0.1")
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"

    hostd = _HostdSupervisor(
        enabled=not getattr(args, "no_hostd", False),
        frontend_port=frontend_port,
        backend_port=backend_port,
        base_env=env,
        root=ROOT,
    )
    _print_banner(
        "Docker Stack: Vue + FastAPI + Jenkins",
        frontend_port,
        backend_port,
        jenkins_port,
        hostd,
    )
    if hostd.notice:
        print(hostd.notice, flush=True)

    stop_event = threading.Event()
    health_url = f"http://127.0.0.1:{backend_port}/api/v1/system/health"
    if not args.no_browser:
        threading.Thread(
            target=_open_browser_when_ready,
            args=(
                f"http://127.0.0.1:{frontend_port}",
                health_url,
                stop_event,
            ),
            daemon=True,
        ).start()
    hostd.start_when_ready(health_url, stop_event)

    proc = subprocess.Popen(up_cmd, cwd=str(ROOT), env=env)
    interrupted = False
    try:
        return proc.wait()
    except KeyboardInterrupt:
        interrupted = True
        print(
            "\n[AgentOpsFlow] Stopping AgentOpsFlow platform containers "
            "(data volumes and unrelated containers/processes will NOT be touched)...",
            flush=True,
        )
    finally:
        stop_event.set()
        hostd.stop()
        if interrupted:
            subprocess.run(
                [*base_cmd, "stop"],
                cwd=str(ROOT),
                env=env,
                check=False,
            )
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc)
            print(
                "[AgentOpsFlow] AgentOpsFlow platform containers stopped "
                "(volumes preserved; unrelated containers/processes untouched).",
                flush=True,
            )
    return 0


def _ensure_frontend_deps(npm_bin: str, frontend_dir: Path) -> bool:
    if (frontend_dir / "node_modules").is_dir():
        return True
    print("[AgentOpsFlow] Installing frontend dependencies for first-time launch...")
    result = subprocess.run([npm_bin, "install"], cwd=str(frontend_dir), check=False)
    return result.returncode == 0


def _run_local_mode(args: argparse.Namespace) -> int:
    backend_dir = ROOT / "backend"
    frontend_dir = ROOT / "frontend"
    npm_bin = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm_bin:
        print("[AgentOpsFlow] npm not found in PATH.", file=sys.stderr)
        return 1

    if not _ensure_frontend_deps(npm_bin, frontend_dir):
        print("[AgentOpsFlow] npm install failed.", file=sys.stderr)
        return 1

    frontend_port = DEFAULT_FRONTEND_PORT
    backend_port = DEFAULT_BACKEND_PORT

    env = os.environ.copy()
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env.setdefault("VITE_BACKEND_PROXY", f"http://127.0.0.1:{backend_port}")

    hostd = _HostdSupervisor(
        enabled=not getattr(args, "no_hostd", False),
        frontend_port=frontend_port,
        backend_port=backend_port,
        base_env=env,
        root=ROOT,
    )
    _print_banner(
        "Local Dev: FastAPI + Vite",
        frontend_port,
        backend_port,
        None,
        hostd,
    )
    if hostd.notice:
        print(hostd.notice, flush=True)

    backend_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(backend_port),
    ]
    frontend_cmd = [npm_bin, "run", "dev"]

    if os.name == "nt":
        backend_proc = subprocess.Popen(
            backend_cmd,
            cwd=str(backend_dir),
            env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        frontend_proc = subprocess.Popen(
            frontend_cmd,
            cwd=str(frontend_dir),
            env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    else:
        backend_proc = subprocess.Popen(
            backend_cmd, cwd=str(backend_dir), env=env, start_new_session=True
        )
        frontend_proc = subprocess.Popen(
            frontend_cmd, cwd=str(frontend_dir), env=env, start_new_session=True
        )

    stop_event = threading.Event()
    health_url = f"http://127.0.0.1:{backend_port}/api/v1/system/health"
    if not args.no_browser:
        threading.Thread(
            target=_open_browser_when_ready,
            args=(
                f"http://127.0.0.1:{frontend_port}",
                health_url,
                stop_event,
            ),
            daemon=True,
        ).start()
    hostd.start_when_ready(health_url, stop_event)

    try:
        while True:
            b_code = backend_proc.poll()
            f_code = frontend_proc.poll()
            if b_code is not None or f_code is not None:
                code = b_code if b_code is not None else f_code
                print(
                    f"\n[AgentOpsFlow] A service exited unexpectedly (code={code}). "
                    "Stopping remaining processes...",
                    flush=True,
                )
                return code or 1
            time.sleep(0.5)
    except KeyboardInterrupt:
        print(
            "\n[AgentOpsFlow] Stopping local AgentOpsFlow frontend and backend "
            "processes (unrelated processes will NOT be touched)...",
            flush=True,
        )
        return 0
    finally:
        stop_event.set()
        hostd.stop()
        _kill_process_tree(frontend_proc)
        _kill_process_tree(backend_proc)
        print(
            "[AgentOpsFlow] Local AgentOpsFlow frontend and backend stopped.",
            flush=True,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One-click launcher for AgentOpsFlow")
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run native FastAPI (uvicorn) + Vue (Vite) locally instead of Docker Compose",
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help="Rebuild Docker images before starting (Docker mode only)",
    )
    parser.add_argument(
        "--no-cd",
        action="store_true",
        help="Start without the trusted-cd deployment agent (Docker mode only)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the browser when ready",
    )
    parser.add_argument(
        "--no-hostd",
        action="store_true",
        help=(
            "Do not auto-start the paired local host companion (aof-hostd); "
            "useful when running aof-hostd externally"
        ),
    )
    args = parser.parse_args(argv)
    if args.local:
        return _run_local_mode(args)
    return _run_docker_mode(args)


if __name__ == "__main__":
    raise SystemExit(main())
