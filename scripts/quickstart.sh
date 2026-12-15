#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

command -v git >/dev/null
docker compose version >/dev/null
python_bin=${PYTHON:-python3}
"$python_bin" - <<'PY'
import os
import secrets
from pathlib import Path

if not Path(".env").exists():
    template = Path(".env.example").read_text(encoding="utf-8")
    credentials = "".join(
        f"{name}={secrets.token_hex(32)}\n"
        for name in ("JENKINS_ADMIN_PASSWORD", "BOOTSTRAP_ADMIN_PASSWORD")
    )
    try:
        fd = os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as env:
            env.write(template.rstrip() + "\n" + credentials)
PY
"$python_bin" scripts/init_demo_repo.py
BIND_HOST=127.0.0.1 docker compose up -d --no-recreate frontend backend jenkins-controller jenkins-agent-untrusted
printf '%s\n' 'Default URLs (adjust for custom ports):' \
    'http://127.0.0.1:15173' 'http://127.0.0.1:18000/docs' 'http://127.0.0.1:18080'
