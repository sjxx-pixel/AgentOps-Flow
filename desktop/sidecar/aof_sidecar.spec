# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec bundling backend + hostd + mcp + eval SDK into one sidecar."""

from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
HOSTD_DIR = REPO_ROOT / "hostd"
SDK_PYTHON_DIR = REPO_ROOT / "sdk" / "python"
TEMPLATES_DIR = REPO_ROOT / "templates"

for _src_dir in (str(BACKEND_DIR), str(HOSTD_DIR), str(SDK_PYTHON_DIR)):
    if _src_dir not in sys.path:
        sys.path.insert(0, _src_dir)

hiddenimports = (
    collect_submodules("app")
    + collect_submodules("aof_hostd")
    + collect_submodules("aof_eval_sdk")
    + [
        "sqlite3",
        "sqlalchemy.dialects.sqlite",
        "sqlalchemy.sql.default_comparator",
        "alembic.runtime.migration",
        "alembic.script",
        "alembic.config",
        "alembic.command",
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
        "cryptography",
        "pydantic_settings",
        "httpx",
        "yaml",
        "multipart",
    ]
)

datas = [
    (str(BACKEND_DIR / "alembic.ini"), "."),
    (str(BACKEND_DIR / "migrations"), "migrations"),
    (str(TEMPLATES_DIR / "pipelines"), "templates/pipelines"),
    (
        str(TEMPLATES_DIR / "evaluations" / "playbooks"),
        "templates/evaluations/playbooks",
    ),
]
datas += collect_data_files("certifi")

a = Analysis(
    [str(SPEC_DIR / "aof_sidecar.py")],
    pathex=[str(BACKEND_DIR), str(HOSTD_DIR), str(SDK_PYTHON_DIR)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
        "qtpy",
        "wx",
        "gi",
        "matplotlib",
        "numpy",
        "pandas",
        "scipy",
        "sklearn",
        "torch",
        "PIL",
        "pytest",
        "IPython",
        "jupyter",
        "notebook",
        "sphinx",
        "bokeh",
        "dask",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="aof-sidecar",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="aof-sidecar",
)
