"""One-click launcher for AgentOpsFlow with clean Ctrl+C shutdown.

Default mode starts the local Docker Compose stack (frontend + backend + Jenkins)
and stops all AgentOpsFlow containers cleanly on Ctrl+C without touching unrelated
host containers or deleting data volumes.

Pass ``--local`` to run native FastAPI (uvicorn) + Vue (Vite) processes directly
without Docker and terminate both process trees on Ctrl+C.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FRONTEND_PORT = 15173
DEFAULT_BACKEND_PORT = 18000
DEFAULT_JENKINS_PORT = 18080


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
                f"\n[AgentOpsFlow] Services ready. Opening {frontend_url} ...\n",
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


def _print_banner(
    mode: str,
    frontend_port: int,
    backend_port: int,
    jenkins_port: int | None,
) -> None:
    print("=" * 64)
    print(f"  AgentOpsFlow - One-Click Launcher ({mode})")
    print(f"  Frontend: http://127.0.0.1:{frontend_port}")
    print(f"  Backend:  http://127.0.0.1:{backend_port}/docs")
    if jenkins_port is not None:
        print(f"  Jenkins:  http://127.0.0.1:{jenkins_port}")
    print("  Press Ctrl+C in this window to stop all services cleanly.")
    print("=" * 64, flush=True)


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
    _print_banner("Docker Stack: Vue + FastAPI + Jenkins", frontend_port, backend_port, jenkins_port)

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

    stop_event = threading.Event()
    if not args.no_browser:
        threading.Thread(
            target=_open_browser_when_ready,
            args=(
                f"http://127.0.0.1:{frontend_port}",
                f"http://127.0.0.1:{backend_port}/api/v1/system/health",
                stop_event,
            ),
            daemon=True,
        ).start()

    proc = subprocess.Popen(up_cmd, cwd=str(ROOT), env=env)
    interrupted = False
    try:
        return proc.wait()
    except KeyboardInterrupt:
        interrupted = True
        print("\n[AgentOpsFlow] Stopping AgentOpsFlow containers...", flush=True)
    finally:
        stop_event.set()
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
            print("[AgentOpsFlow] All AgentOpsFlow containers stopped.", flush=True)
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
    _print_banner("Local Dev: FastAPI + Vite", frontend_port, backend_port, None)

    env = os.environ.copy()
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env.setdefault("VITE_BACKEND_PROXY", f"http://127.0.0.1:{backend_port}")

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
    if not args.no_browser:
        threading.Thread(
            target=_open_browser_when_ready,
            args=(
                f"http://127.0.0.1:{frontend_port}",
                f"http://127.0.0.1:{backend_port}/api/v1/system/health",
                stop_event,
            ),
            daemon=True,
        ).start()

    try:
        while True:
            b_code = backend_proc.poll()
            f_code = frontend_proc.poll()
            if b_code is not None or f_code is not None:
                code = b_code if b_code is not None else f_code
                print(
                    f"\n[AgentOpsFlow] A service exited unexpectedly (code={code}). "
                    "Stopping remaining process...",
                    flush=True,
                )
                return code or 1
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[AgentOpsFlow] Stopping frontend and backend processes...", flush=True)
        return 0
    finally:
        stop_event.set()
        _kill_process_tree(frontend_proc)
        _kill_process_tree(backend_proc)
        print("[AgentOpsFlow] Frontend and backend stopped.", flush=True)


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
    args = parser.parse_args(argv)
    if args.local:
        return _run_local_mode(args)
    return _run_docker_mode(args)


if __name__ == "__main__":
    raise SystemExit(main())
