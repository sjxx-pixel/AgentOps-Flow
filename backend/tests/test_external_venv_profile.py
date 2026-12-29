"""Backend validation tests for external_venv local development launch profiles."""

from __future__ import annotations

import pytest

from app.core.errors import ServiceError
from app.domains.local_workspace import validate_launch_profile_full


def test_validate_launch_profile_accepts_valid_external_venv_paths():
    exe, args, port, meta = validate_launch_profile_full(
        {
            "executable": "python",
            "args": ["-m", "uvicorn", "app.server:app"],
            "port": 8000,
            "shell": False,
            "python_env": {
                "kind": "external_venv",
                "venv_path": r"C:\SharedEnvs\demo\.venv\\",
            },
        }
    )
    assert exe == "python"
    assert args == ("-m", "uvicorn", "app.server:app")
    assert port == 8000
    assert meta["python_env_kind"] == "external_venv"
    assert meta["python_env_target"] == r"C:\SharedEnvs\demo\.venv"

    _, _, _, posix_meta = validate_launch_profile_full(
        {
            "executable": "python3",
            "args": ["main.py"],
            "port": 8010,
            "shell": False,
            "python_env": {
                "kind": "external_venv",
                "venv_path": "/home/dev/.virtualenvs/shared-env/",
            },
        }
    )
    assert posix_meta["python_env_kind"] == "external_venv"
    assert posix_meta["python_env_target"] == "/home/dev/.virtualenvs/shared-env"


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        ".venv",
        "../shared/.venv",
        r"D:\Development\..\escape\.venv",
        "/home/dev/../escape/.venv",
        r"\\fileserver\share\.venv",
        "//fileserver/share/.venv",
        "C:\\",
        "/",
        "D:\\bad\x00path",
    ],
)
def test_validate_launch_profile_rejects_unsafe_external_venv_paths(bad_path: str):
    with pytest.raises(ServiceError) as exc_info:
        validate_launch_profile_full(
            {
                "executable": "python",
                "args": ["main.py"],
                "port": 8000,
                "shell": False,
                "python_env": {"kind": "external_venv", "venv_path": bad_path},
            }
        )
    assert exc_info.value.status == 422
    assert exc_info.value.code == "INVALID_LAUNCH_PROFILE"
    if not bad_path.strip():
        assert str(exc_info.value) == "External virtualenv path is required"
    else:
        assert "absolute local directory path" in str(exc_info.value)


def test_validate_launch_profile_specific_error_messages():
    with pytest.raises(ServiceError) as conda_exc:
        validate_launch_profile_full(
            {
                "executable": "python",
                "args": ["main.py"],
                "port": 8000,
                "shell": False,
                "python_env": {"kind": "conda", "env_name": "   "},
            }
        )
    assert conda_exc.value.code == "INVALID_LAUNCH_PROFILE"
    assert str(conda_exc.value) == "Conda environment name is required"

    with pytest.raises(ServiceError) as uv_exc:
        validate_launch_profile_full(
            {
                "executable": "python",
                "args": ["-m", "uvicorn", "not-valid-target"],
                "port": 8000,
                "shell": False,
            }
        )
    assert uv_exc.value.code == "INVALID_LAUNCH_PROFILE"
    assert "module:app" in str(uv_exc.value)

    # Accepts Uvicorn --factory and python -m <pkg>
    _, uv_args, _, _ = validate_launch_profile_full(
        {
            "executable": "python",
            "args": ["-m", "uvicorn", "demo_web.app:create_app", "--factory"],
            "port": 8080,
            "shell": False,
        }
    )
    assert uv_args == ("-m", "uvicorn", "demo_web.app:create_app", "--factory")

    _, mod_args, _, _ = validate_launch_profile_full(
        {
            "executable": "python",
            "args": ["-m", "demo_web"],
            "port": 8080,
            "shell": False,
        }
    )
    assert mod_args == ("-m", "demo_web")

    with pytest.raises(ServiceError) as bad_mod:
        validate_launch_profile_full(
            {
                "executable": "python",
                "args": ["-m", "bad-mod/path"],
                "port": 8080,
                "shell": False,
            }
        )
    assert bad_mod.value.code == "INVALID_LAUNCH_PROFILE"
    assert "dotted module name" in str(bad_mod.value)


def test_validate_launch_profile_rejects_node_with_external_venv():
    with pytest.raises(ServiceError) as exc_info:
        validate_launch_profile_full(
            {
                "executable": "node",
                "args": ["server.js"],
                "port": 3000,
                "shell": False,
                "python_env": {
                    "kind": "external_venv",
                    "venv_path": r"C:\SharedEnvs\demo\.venv",
                },
            }
        )
    assert exc_info.value.status == 422
