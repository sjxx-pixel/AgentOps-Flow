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


def test_hostd_utf8_cjk_mid_char_truncation_keeps_document_without_mojibake(tmp_path: Path):
    root = tmp_path / "cjk_docs"
    root.mkdir()
    # 3-byte UTF-8 Chinese characters; 1024 % 3 == 1 and 1025 % 3 == 2 split mid-character.
    (root / "policy_cn.md").write_text("中文知识库退款政策说明" * 200, encoding="utf-8")

    for cap in (1024, 1025):
        res = read_knowledge_files(
            root,
            "cjk-key",
            relative_path=".",
            allowed_extensions=[".md"],
            max_bytes=cap,
            max_item_bytes=cap,
        )
        assert res["ok"] is True
        assert res["truncated"] is True
        assert len(res["items"]) == 1
        item = res["items"][0]
        assert "\ufffd" not in item["content_text"]
        assert item["content_text"].startswith("中文知识库退款政策说明")
        assert len(item["content_text"].encode("utf-8")) <= cap
        assert item["metadata"]["truncated"] is True
        assert item["metadata"]["encoding"] == "utf-8"

    # 4-byte emoji UTF-8 mid-character truncation
    emoji_root = tmp_path / "emoji_docs"
    emoji_root.mkdir()
    (emoji_root / "notes.md").write_text("🚀测试" * 200, encoding="utf-8")
    res_emoji = read_knowledge_files(
        emoji_root,
        "emoji-key",
        relative_path=".",
        allowed_extensions=[".md"],
        max_bytes=1025,
        max_item_bytes=1025,
    )
    assert len(res_emoji["items"]) == 1
    assert "\ufffd" not in res_emoji["items"][0]["content_text"]
    assert len(res_emoji["items"][0]["content_text"].encode("utf-8")) <= 1025


def test_hostd_utf8_bom_and_windows_gbk_cp936_docs_and_truncation(tmp_path: Path):
    root = tmp_path / "win_docs"
    root.mkdir()
    (root / "a_bom.md").write_bytes(b"\xef\xbb\xbf" + "带BOM的中文退款政策。".encode("utf-8"))
    (root / "b_gbk.txt").write_bytes("客服知识库：订单发货后7天内可申请售后。".encode("gbk"))
    (root / "c_gbk_long.txt").write_bytes(("中文业务规范条款" * 200).encode("gbk"))

    res = read_knowledge_files(
        root,
        "win-key",
        relative_path=".",
        allowed_extensions=[".md", ".txt"],
        max_bytes=4096,
        max_item_bytes=1024,
    )
    by_id = {it["external_id"]: it for it in res["items"]}
    assert set(by_id) == {"a_bom.md", "b_gbk.txt", "c_gbk_long.txt"}

    assert not by_id["a_bom.md"]["content_text"].startswith("\ufeff")
    assert by_id["a_bom.md"]["content_text"] == "带BOM的中文退款政策。"
    assert by_id["a_bom.md"]["metadata"]["encoding"] == "utf-8-sig"

    assert by_id["b_gbk.txt"]["content_text"] == "客服知识库：订单发货后7天内可申请售后。"
    assert "\ufffd" not in by_id["b_gbk.txt"]["content_text"]
    assert by_id["b_gbk.txt"]["metadata"]["encoding"] == "gb18030"

    long_item = by_id["c_gbk_long.txt"]
    assert long_item["content_text"].startswith("中文业务规范条款")
    assert "\ufffd" not in long_item["content_text"]
    assert len(long_item["content_text"].encode("utf-8")) <= 1024
    assert long_item["metadata"]["truncated"] is True
    assert long_item["metadata"]["encoding"] == "gb18030"
