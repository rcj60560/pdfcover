"""批量集落盘（episode_export）与排版修复单（alignment_fix）的纯逻辑测试（离线，不触网）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BASE = Path(__file__).parents[1] / "tools" / "bilibili-subtitles"
sys.path.insert(0, str(BASE))

import alignment_fix  # noqa: E402
import episode_export  # noqa: E402
import subtitle_core as core  # noqa: E402

ROWS = [
    {"english": "Hello.", "chinese": "你好。", "start_text": "00:00:01", "end_text": "00:00:02"},
    {"english": "Bye.", "chinese": "再见。", "start_text": "00:00:03", "end_text": "00:00:04"},
]
MD = ("# 【062】标题\n\n> 来源：https://x\n\n> 字幕：English `x` · 中文 `欧路词典对照` · 共 2 条\n\n---\n\n"
      "`00:00:01 → 00:00:02`\n\n**Hello.**\n\n你好。\n\n---\n\n"
      "`00:00:03 → 00:00:04`\n\n**Bye.**\n\n再见。\n")
DISPOSITION = "attachment; filename*=UTF-8''%E3%80%90062%E3%80%91Reading-%E5%8F%8C%E8%AF%AD%E5%AD%97%E5%B9%95.md"
ITEMS = [
    {"p": 86, "title": "【062】Reading Explorer 3 Unit 7 Part B", "job_id": "job-62", "status": "done"},
    {"p": 95, "title": "【071】Reading Explorer 3 Unit 12 Part A", "job_id": None, "status": "failed"},
]


# ---------- episode_export ----------

def test_episode_number_and_filename():
    assert episode_export.episode_number("【062】Reading Explorer 3 Unit 7 Part B") == 62
    assert episode_export.episode_number("Reading Explorer") is None
    assert episode_export.filename_from_disposition(DISPOSITION) == "【062】Reading-双语字幕.md"
    assert episode_export.filename_from_disposition("attachment; filename=x.md") is None


def test_parse_md_blocks_and_check():
    blocks = episode_export.parse_md_blocks(MD)
    assert blocks == [("Hello.", ["你好。"]), ("Bye.", ["再见。"])]
    assert episode_export.check_md(MD, 2) == []
    assert episode_export.check_md(MD, 3) == ["md 2 块 ≠ 服务端 3 行"]
    assert episode_export.check_md(MD.replace("\n\n再见。\n", "\n\n"), 2) == ["中文空块 1 个（块 [1]）"]
    assert episode_export.check_md(MD.replace("共 2 条", "共 5 条"), 2) == ["文件头声明 5 条 ≠ 实际 2 块"]
    assert episode_export.audit_text(ROWS) == "  0] EN Hello.\n     ZH 你好。\n  1] EN Bye.\n     ZH 再见。\n"


def test_export_downloads_checks_and_skips_existing(tmp_path, monkeypatch, capsys):
    dest, audit = tmp_path / "book", tmp_path / "audit"
    monkeypatch.setattr(episode_export, "latest_batch_id", lambda: "b1")
    monkeypatch.setattr(episode_export, "download_md", lambda job_id: (MD.encode("utf-8"), DISPOSITION))

    def get_json(path):
        if path == "/api/batch/b1":
            return {"ok": True, "batch": {"items": ITEMS}}
        if path == "/api/jobs/job-62/rows":
            return {"rows": ROWS, "count": 2}
        raise AssertionError(path)

    monkeypatch.setattr(episode_export, "get_json", get_json)
    # 071 转写失败（没有 job）→ 计入失败，退出码 1；062 正常落盘并出审核材料
    assert episode_export.main(["--episodes", "62,71", "--dest", str(dest), "--audit-dir", str(audit)]) == 1
    assert (dest / "【062】Reading-双语字幕.md").read_bytes() == MD.encode("utf-8")
    assert (audit / "epo_062.txt").read_text(encoding="utf-8") == episode_export.audit_text(ROWS)
    assert "没有这一集" in capsys.readouterr().out

    # 已存在：默认跳过且不算失败
    assert episode_export.main(["--episodes", "62", "--dest", str(dest)]) == 0
    assert "未覆盖" in capsys.readouterr().out

    # 服务端行数与 md 对不上：--overwrite 重下也计为体检不过
    monkeypatch.setattr(episode_export, "get_json", lambda path: (
        {"rows": ROWS + ROWS, "count": 4} if path.endswith("/rows") else {"batch": {"items": ITEMS}}))
    assert episode_export.main(["--episodes", "62", "--dest", str(dest), "--overwrite"]) == 1
    assert "≠ 服务端 4 行" in capsys.readouterr().out


def test_export_reports_service_down_instead_of_traceback(monkeypatch):
    from urllib.error import URLError

    def down():
        raise URLError(OSError(10061, "由于目标计算机积极拒绝，无法连接。"))

    monkeypatch.setattr(episode_export, "latest_batch_id", down)
    with pytest.raises(SystemExit) as exc:
        episode_export.main(["--episodes", "62", "--dest", "x"])
    assert "连不上服务" in str(exc.value)


# ---------- alignment_fix ----------

SHEET = (
    "## recut 0-1 | EN[0] 末句 \"Good.\" 的译文在 ZH[1] 开头\n"
    "<0> 你好。很好。\n"
    "<1> 再见。\n"
    "## missing 2 | 词典漏译\n"
)
LIVE = ["你好。", "很好。再见。", "结束。"]


def test_parse_fix_sheet():
    assert alignment_fix.parse_fix_sheet("# none\n") == ([], [])
    fixes, problems = alignment_fix.parse_fix_sheet(SHEET + "随便一行\n")
    assert [fix["kind"] for fix in fixes] == ["recut", "missing"]
    assert fixes[0]["reason"].startswith("EN[0] 末句")
    assert fixes[0]["new"] == {0: "你好。很好。", 1: "再见。"}
    assert len(problems) == 1 and "无法解析" in problems[0]


def test_assess_states():
    def one(kind, new):
        return alignment_fix.assess(LIVE, [{"kind": kind, "reason": "", "new": new}])[0]

    assert one("recut", {0: "你好。很好。", 1: "再见。"})["state"] == "pure"
    assert one("recut", {1: "很好，再见。"})["state"] == "punct"            # 只动了切口标点
    assert one("recut", {1: "再见啦！"})["state"] == "unsafe"               # 标称重切却改了字
    assert one("untranslated", {1: "We are. 再见。"})["state"] == "rewrite"  # 补译：本就要改字
    assert one("missing", {})["state"] == "report"
    assert one("recut", {5: "x", 0: ""})["issues"] == ["块号越界", "块号不连续", "有空块"]
    pair = alignment_fix.assess(LIVE, [{"kind": "dedupe", "reason": "", "new": {1: "再见。"}},
                                       {"kind": "recut", "reason": "", "new": {1: "再见。", 2: "结束。"}}])
    assert pair[1]["issues"] == ["块 1 与第 1 条重叠"]


def test_preview_only_reads(capsys, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(alignment_fix, "api", lambda path, data=None, timeout=120: (
        calls.append(path) or {"rows": [dict(row, chinese=zh) for row, zh in zip(ROWS + ROWS[:1], LIVE)], "count": 3}))
    sheet = tmp_path / "fixes.txt"
    sheet.write_text(SHEET, encoding="utf-8")
    assert alignment_fix.main(["job-1", "--fixes", str(sheet)]) == 0
    assert calls == ["/api/jobs/job-1/rows"]
    out = capsys.readouterr().out
    assert "=== #1 [recut / pure] | EN[0] 末句" in out and "        新 再见。" in out
    assert "=== #2 [missing / report] | 词典漏译" in out


def _fake_service(monkeypatch):
    """内存里的服务：rows 可读；import-chinese 按服务端规则切块回填。→ (已收到的回填正文, 当前中文)"""
    state = {"chinese": list(LIVE), "posts": []}

    def api(path, data=None, timeout=120):
        if data is None:
            return {"rows": [dict(row, chinese=zh) for row, zh in zip(ROWS + ROWS[:1], state["chinese"])], "count": 3}
        state["posts"].append(data["text"])
        chunks = core.split_aligned_chinese(data["text"])
        if len(chunks) != 3:
            return {"ok": False, "error": "段数不匹配"}
        state["chinese"] = chunks
        return {"ok": True, "count": 3}

    monkeypatch.setattr(alignment_fix, "api", api)
    return state


def test_apply_posts_recut_and_rechecks(capsys, monkeypatch, tmp_path):
    state = _fake_service(monkeypatch)
    sheet = tmp_path / "fixes.txt"
    sheet.write_text(SHEET, encoding="utf-8")
    assert alignment_fix.main(["job-1", "--fixes", str(sheet), "--apply"]) == 0
    assert state["posts"] == ["你好。很好。\n\n再见。\n\n结束。"]   # missing 只报告，没进正文之外的东西
    assert state["chinese"] == ["你好。很好。", "再见。", "结束。"]
    assert "服务端逐块比对一致 = True" in capsys.readouterr().out


def test_apply_refuses_unsafe_and_skip_and_roundtrip(capsys, monkeypatch, tmp_path):
    state = _fake_service(monkeypatch)
    sheet = tmp_path / "fixes.txt"
    sheet.write_text("## recut 1 | 改了字\n<1> 再见啦！\n", encoding="utf-8")
    assert alignment_fix.main(["job-1", "--fixes", str(sheet), "--apply"]) == 1   # 未放行 → 非零
    assert "未放行" in capsys.readouterr().out and state["posts"] == []

    sheet.write_text(SHEET, encoding="utf-8")
    assert alignment_fix.main(["job-1", "--fixes", str(sheet), "--apply", "--skip", "1"]) == 0   # 主动跳过不算失败
    assert state["posts"] == []

    sheet.write_text("## dedupe 1\n<1> 再 见。\n", encoding="utf-8")            # 中文之间多出的空格回环后会被抹掉
    assert alignment_fix.main(["job-1", "--fixes", str(sheet), "--apply"]) == 1
    assert "回环校验失败" in capsys.readouterr().out and state["posts"] == []


def test_apply_reports_server_rejects(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(alignment_fix, "api", lambda path, data=None, timeout=120: (
        {"rows": [dict(row, chinese=zh) for row, zh in zip(ROWS + ROWS[:1], LIVE)], "count": 3} if data is None
        else {"ok": False, "error": "段数不匹配"}))
    sheet = tmp_path / "fixes.txt"
    sheet.write_text(SHEET, encoding="utf-8")
    assert alignment_fix.main(["job-1", "--fixes", str(sheet), "--apply"]) == 1
    assert "回填被拒：段数不匹配" in capsys.readouterr().out
