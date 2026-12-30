"""Automated test suite enforcing repository-wide structural code-health budgets."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_guard():
    spec = importlib.util.spec_from_file_location(
        "check_code_health", ROOT / "scripts" / "check_code_health.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repository_production_files_and_worker_scripts_pass_code_health_guard() -> None:
    guard = _load_guard()
    files = guard._tracked_files()
    assert guard.check_production_file_budgets(files) == []
    assert guard.check_jenkins_script_duplication(files) == []


def test_code_health_guard_catches_oversized_file_and_duplicate_worker_script(
    tmp_path: Path, monkeypatch
) -> None:
    guard = _load_guard()
    monkeypatch.setattr(guard, "ROOT", tmp_path)

    big_py = tmp_path / "backend" / "app" / "oversized.py"
    big_py.parent.mkdir(parents=True, exist_ok=True)
    big_py.write_text("x = 1\n" * 1501, encoding="utf-8")

    s1 = tmp_path / "infrastructure" / "jenkins" / "agent-trusted" / "aof_dup.py"
    s2 = tmp_path / "infrastructure" / "jenkins" / "agent-untrusted" / "aof_dup.py"
    s1.parent.mkdir(parents=True, exist_ok=True)
    s2.parent.mkdir(parents=True, exist_ok=True)
    payload = "# worker helper\n" * 40
    s1.write_text(payload, encoding="utf-8")
    s2.write_text(payload, encoding="utf-8")

    tracked = [
        "backend/app/oversized.py",
        "infrastructure/jenkins/agent-trusted/aof_dup.py",
        "infrastructure/jenkins/agent-untrusted/aof_dup.py",
    ]
    budget_errs = guard.check_production_file_budgets(tracked)
    dup_errs = guard.check_jenkins_script_duplication(tracked)
    assert len(budget_errs) == 1 and "oversized.py: 1501 lines" in budget_errs[0]
    assert any("Duplicate worker script content" in err for err in dup_errs)
    assert any("Duplicate worker script basename 'aof_dup.py'" in err for err in dup_errs)
