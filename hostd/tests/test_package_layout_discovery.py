from pathlib import Path

from aof_hostd import discovery
from aof_hostd.process import launch


def test_python_package_layout_rolls_up_app_entrypoint_to_project_root(tmp_path: Path):
    proj = tmp_path / "fastapi-langgraph-agent"
    app_dir = proj / "app"
    evals_dir = proj / "evals"
    app_dir.mkdir(parents=True)
    evals_dir.mkdir(parents=True)

    (proj / "pyproject.toml").write_text('[project]\nname = "demo"\ndependencies = ["fastapi"]\n', encoding="utf-8")
    (app_dir / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    (evals_dir / "main.py").write_text("if __name__ == '__main__':\n    print('cli')\n", encoding="utf-8")

    found = discovery.discover(tmp_path, max_depth=3)
    assert [c["relative_path"] for c in found["candidates"]] == ["fastapi-langgraph-agent"]

    cand = found["candidates"][0]
    assert cand["evidence_paths"] == ["app/main.py", "pyproject.toml"]
    assert len(cand["services"]) == 1
    svc = cand["services"][0]
    assert svc["service_kind"] == "BACKEND"
    assert svc["relative_root"] == "."
    assert svc["launch_profile_json"]["args"] == ["-m", "uvicorn", "app.main:app"]

    cwd, argv, _ = launch(
        tmp_path,
        {
            **svc["launch_profile_json"],
            "bind_address": "127.0.0.1",
            "relative_path": "fastapi-langgraph-agent",
            "relative_root": svc["relative_root"],
        },
    )
    assert cwd == proj
    assert argv[-7:] == ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000"]


def test_src_package_layout_rolls_up_to_project_root_with_src_relative_root(tmp_path: Path):
    proj = tmp_path / "svc"
    pkg_dir = proj / "src" / "myagent"
    pkg_dir.mkdir(parents=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "myagent"\n', encoding="utf-8")
    (pkg_dir / "main.py").write_text("api = FastAPI()\n", encoding="utf-8")

    found = discovery.discover(tmp_path, max_depth=4)
    assert [c["relative_path"] for c in found["candidates"]] == ["svc"]
    svc = found["candidates"][0]["services"][0]
    assert svc["relative_root"] == "src"
    assert svc["launch_profile_json"]["args"] == ["-m", "uvicorn", "myagent.main:api"]

    cwd, argv, _ = launch(
        tmp_path,
        {
            **svc["launch_profile_json"],
            "bind_address": "127.0.0.1",
            "relative_path": "svc",
            "relative_root": svc["relative_root"],
        },
    )
    assert cwd == proj / "src"
    assert argv[-7:] == ["-m", "uvicorn", "myagent.main:api", "--host", "127.0.0.1", "--port", "8000"]
