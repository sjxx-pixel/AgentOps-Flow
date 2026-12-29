"""Tests for multi-source frontend and backend static port discovery."""

from __future__ import annotations

import json

from aof_hostd.project_discovery import inspect_project


def test_vite_proxy_backfills_unspecified_python_backend_and_handles_proxy_before_port(tmp_path):
    proj = tmp_path / "fullstack_app"
    (proj / ".git").mkdir(parents=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "demo"\ndependencies = ["fastapi"]\n', encoding="utf-8")
    (proj / "app").mkdir()
    (proj / "app" / "server.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n",
        encoding="utf-8",
    )
    fe = proj / "frontend"
    fe.mkdir()
    (fe / "package.json").write_text(
        json.dumps(
            {
                "name": "demo-web",
                "scripts": {"dev": "vite"},
                "dependencies": {"vue": "^3.4.0"},
                "devDependencies": {"vite": "^5.0.0"},
            }
        ),
        encoding="utf-8",
    )
    # proxy block appears BEFORE server.port (nested braces) and uses a variable target
    (fe / "vite.config.ts").write_text(
        "const apiTarget = env.VITE_API_TARGET || 'http://127.0.0.1:20000'\n"
        "export default defineConfig({\n"
        "  server: {\n"
        "    proxy: { '/api': { target: apiTarget, changeOrigin: true } },\n"
        "    port: 5178,\n"
        "  },\n"
        "})\n",
        encoding="utf-8",
    )

    result = inspect_project(tmp_path, "fullstack_app")
    svcs = {s["service_kind"]: s for s in result["services"]}
    assert svcs["FRONTEND"]["launch_profile_json"]["port"] == 5178
    assert svcs["BACKEND"]["launch_profile_json"]["port"] == 20000
    assert result["service_relations"] == [
        {"from": "frontend", "to": "backend", "proxy_port_hint": 20000}
    ]
    # Ensure no private inference keys leak into public payload
    for svc in result["services"]:
        assert not any(k.startswith("_") for k in svc)


def test_explicit_python_env_default_and_flask_ports_win_over_proxy(tmp_path):
    proj = tmp_path / "explicit_py"
    (proj / ".git").mkdir(parents=True)
    (proj / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    (proj / "main.py").write_text(
        "import os\n"
        "import uvicorn\n"
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "API_PORT = int(os.getenv('API_PORT', '8022'))\n"
        "if __name__ == '__main__':\n"
        "    uvicorn.run(app, host='127.0.0.1', port=API_PORT)\n",
        encoding="utf-8",
    )
    fe = proj / "web"
    fe.mkdir()
    (fe / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"dev": "vite"}, "devDependencies": {"vite": "^5"}}),
        encoding="utf-8",
    )
    (fe / "vite.config.ts").write_text(
        "export default { server: { port: 5174, proxy: { '/api': { target: 'http://localhost:9999' } } } }\n",
        encoding="utf-8",
    )

    result = inspect_project(tmp_path, "explicit_py")
    svcs = {s["service_kind"]: s for s in result["services"]}
    assert svcs["BACKEND"]["launch_profile_json"]["port"] == 8022
    assert svcs["FRONTEND"]["launch_profile_json"]["port"] == 5174

    # Flask app.run with os.environ.get fallback
    flask_proj = tmp_path / "flask_app"
    (flask_proj / ".git").mkdir(parents=True)
    (flask_proj / "requirements.txt").write_text("flask\n", encoding="utf-8")
    (flask_proj / "app.py").write_text(
        "import os\n"
        "from flask import Flask\n"
        "app = Flask(__name__)\n"
        "if __name__ == '__main__':\n"
        "    app.run(port=int(os.environ.get('PORT', 5005)))\n",
        encoding="utf-8",
    )
    flask_res = inspect_project(tmp_path, "flask_app")
    assert flask_res["services"][0]["launch_profile_json"]["port"] == 5005


def test_vue_next_nuxt_cra_and_script_env_ports(tmp_path):
    # Vue CLI with devServer.port and proxy
    vue_proj = tmp_path / "vue_proj"
    (vue_proj / ".git").mkdir(parents=True)
    (vue_proj / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    fe = vue_proj / "frontend"
    fe.mkdir()
    (fe / "package.json").write_text(
        json.dumps(
            {
                "name": "vue-ui",
                "scripts": {"serve": "vue-cli-service serve"},
                "dependencies": {"vue": "^3", "@vue/cli-service": "^5"},
            }
        ),
        encoding="utf-8",
    )
    (fe / "vue.config.js").write_text(
        "module.exports = { devServer: { port: 8088, proxy: { '/api': { target: 'http://0.0.0.0:8018' } } } }\n",
        encoding="utf-8",
    )
    vue_res = inspect_project(tmp_path, "vue_proj")
    vue_svcs = {s["service_kind"]: s for s in vue_res["services"]}
    assert vue_svcs["FRONTEND"]["launch_profile_json"]["port"] == 8088
    assert vue_svcs["BACKEND"]["launch_profile_json"]["port"] == 8018

    # CRA package.json "proxy" + script PORT= prefix
    cra_proj = tmp_path / "cra_proj"
    (cra_proj / ".git").mkdir(parents=True)
    (cra_proj / "server.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    client = cra_proj / "client"
    client.mkdir()
    (client / "package.json").write_text(
        json.dumps(
            {
                "name": "client",
                "proxy": "http://localhost:8044",
                "scripts": {"start": "PORT=3009 react-scripts start"},
                "dependencies": {"react": "^18", "react-scripts": "^5"},
            }
        ),
        encoding="utf-8",
    )
    cra_res = inspect_project(tmp_path, "cra_proj")
    cra_svcs = {s["service_kind"]: s for s in cra_res["services"]}
    assert cra_svcs["FRONTEND"]["launch_profile_json"]["port"] == 3009
    assert cra_svcs["BACKEND"]["launch_profile_json"]["port"] == 8044

    # Next.js rewrites + Nuxt devServer
    next_proj = tmp_path / "next_proj"
    (next_proj / ".git").mkdir(parents=True)
    (next_proj / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    web = next_proj / "web"
    web.mkdir()
    (web / "package.json").write_text(
        json.dumps({"name": "next-web", "scripts": {"dev": "next dev"}, "dependencies": {"next": "15"}}),
        encoding="utf-8",
    )
    (web / "next.config.mjs").write_text(
        "export default { async rewrites() { return [{ source: '/api/:path*', destination: 'http://127.0.0.1:8055/:path*' }] } }\n",
        encoding="utf-8",
    )
    next_res = inspect_project(tmp_path, "next_proj")
    next_svcs = {s["service_kind"]: s for s in next_res["services"]}
    assert next_svcs["FRONTEND"]["launch_profile_json"]["port"] == 3000
    assert next_svcs["BACKEND"]["launch_profile_json"]["port"] == 8055


def test_env_template_dockerfile_compose_and_secret_env_never_read(tmp_path):
    # .env.example backfills backend + frontend while secret .env is strictly ignored
    proj = tmp_path / "env_proj"
    (proj / ".git").mkdir(parents=True)
    (proj / ".env").write_text("PORT=9999\nBACKEND_PORT=9998\nSUPER_SECRET_KEY=topsecret\n", encoding="utf-8")
    (proj / ".env.example").write_text(
        "BACKEND_PORT=8033\nVITE_PORT=5188\n",
        encoding="utf-8",
    )
    (proj / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    fe = proj / "frontend"
    fe.mkdir()
    (fe / "package.json").write_text(
        json.dumps({"name": "fe", "scripts": {"dev": "vite"}, "devDependencies": {"vite": "^5"}}),
        encoding="utf-8",
    )

    res = inspect_project(tmp_path, "env_proj")
    encoded = json.dumps(res)
    assert "SUPER_SECRET_KEY" not in encoded
    assert "topsecret" not in encoded
    assert ".env" not in res["evidence_paths"]
    svcs = {s["service_kind"]: s for s in res["services"]}
    assert svcs["BACKEND"]["launch_profile_json"]["port"] == 8033
    assert svcs["FRONTEND"]["launch_profile_json"]["port"] == 5188

    # Dockerfile EXPOSE fallback
    df_proj = tmp_path / "dockerfile_proj"
    (df_proj / ".git").mkdir(parents=True)
    (df_proj / "Dockerfile").write_text("FROM python:3.12\nEXPOSE 8066/tcp\n", encoding="utf-8")
    (df_proj / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    df_res = inspect_project(tmp_path, "dockerfile_proj")
    assert df_res["services"][0]["launch_profile_json"]["port"] == 8066

    # docker-compose.yml ignores infra ports and extracts backend app port with env default
    comp_proj = tmp_path / "compose_proj"
    (comp_proj / ".git").mkdir(parents=True)
    (comp_proj / "docker-compose.yml").write_text(
        "services:\n"
        "  postgres:\n"
        "    image: postgres:16\n"
        "    ports:\n"
        "      - '5432:5432'\n"
        "  redis:\n"
        "    image: redis:7\n"
        "    ports:\n"
        "      - '6379:6379'\n"
        "  backend:\n"
        "    build: .\n"
        "    ports:\n"
        "      - '${API_PORT:-8078}:8000'\n",
        encoding="utf-8",
    )
    (comp_proj / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    comp_res = inspect_project(tmp_path, "compose_proj")
    assert comp_res["services"][0]["launch_profile_json"]["port"] == 8078


def test_node_backend_entry_and_multi_backend_does_not_cross_assign_proxy(tmp_path):
    # Standalone Express server.js detects port and BACKEND role
    node_proj = tmp_path / "node_api"
    (node_proj / ".git").mkdir(parents=True)
    (node_proj / "package.json").write_text(
        json.dumps({"name": "node-api", "dependencies": {"express": "^4.19.0"}}),
        encoding="utf-8",
    )
    (node_proj / "server.js").write_text(
        "const express = require('express');\n"
        "const PORT = process.env.PORT || 8091;\n"
        "const app = express();\n"
        "app.listen(PORT);\n",
        encoding="utf-8",
    )
    node_res = inspect_project(tmp_path, "node_api")
    assert node_res["services"][0]["service_kind"] == "BACKEND"
    assert node_res["services"][0]["launch_profile_json"]["port"] == 8091

    # Two unspecified backends should NOT both inherit the single frontend proxy port
    multi = tmp_path / "multi_be"
    (multi / ".git").mkdir(parents=True)
    for sub in ("svc_a", "svc_b"):
        (multi / sub).mkdir()
        (multi / sub / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    fe = multi / "frontend"
    fe.mkdir()
    (fe / "package.json").write_text(
        json.dumps({"name": "fe", "scripts": {"dev": "vite"}, "devDependencies": {"vite": "^5"}}),
        encoding="utf-8",
    )
    (fe / "vite.config.ts").write_text(
        "export default { server: { port: 5173, proxy: { '/api': { target: 'http://127.0.0.1:8018' } } } }\n",
        encoding="utf-8",
    )
    multi_res = inspect_project(tmp_path, "multi_be")
    be_ports = sorted(
        s["launch_profile_json"]["port"] for s in multi_res["services"] if s["service_kind"] == "BACKEND"
    )
    assert be_ports == [8000, 8001]
