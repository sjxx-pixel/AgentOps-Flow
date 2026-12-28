"""Tests for bounded read-only knowledge file reader in aof-hostd (v1.6-A)."""

from __future__ import annotations

import os
from pathlib import Path

from aof_hostd.knowledge_files import read_knowledge_files


def test_hostd_read_knowledge_files_bounded_and_jailed(tmp_path: Path):
    root = tmp_path / "authorized_docs"
    root.mkdir()
    (root / "policy.md").write_text("Refund window is 14 days.", encoding="utf-8")
    (root / "notes.txt").write_text("Internal guide text.", encoding="utf-8")
    sub = root / "nested"
    sub.mkdir()
    (sub / "deep.md").write_text("Nested spec content.", encoding="utf-8")
    (root / "binary.md").write_bytes(b"\x00\x00binary")

    outside = tmp_path / "secret.md"
    outside.write_text("OUTSIDE SECRET", encoding="utf-8")
    try:
        os.symlink(outside, root / "bad_link.md")
    except OSError:
        pass

    res = read_knowledge_files(
        root,
        "docs-key",
        relative_path=".",
        allowed_extensions=[".md", ".txt"],
        max_depth=3,
        max_items=50,
    )
    assert res["ok"] is True
    assert res["coverage_status"] == "COMPLETE"
    ids = {i["external_id"] for i in res["items"]}
    assert ids == {"policy.md", "notes.txt", "nested/deep.md"}
    for item in res["items"]:
        assert item["locator"].startswith("host-root://docs-key/")
        assert str(root) not in item["locator"]
        assert "OUTSIDE SECRET" not in item["content_text"]

    # Bounded read triggers SAMPLED + truncated
    bounded = read_knowledge_files(
        root,
        "docs-key",
        relative_path=".",
        allowed_extensions=[".md", ".txt"],
        max_items=1,
    )
    assert bounded["truncated"] is True
    assert bounded["coverage_status"] == "SAMPLED"
    assert len(bounded["items"]) == 1

    # Traversal via item_ids is safely ignored
    resolved = read_knowledge_files(
        root,
        "docs-key",
        relative_path=".",
        allowed_extensions=[".md"],
        item_ids=["policy.md", "../secret.md"],
    )
    assert [i["external_id"] for i in resolved["items"]] == ["policy.md"]
