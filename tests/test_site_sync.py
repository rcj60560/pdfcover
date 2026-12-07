"""subtitle-viewer：site_sync 的差异判断、取回比对与推送命令（不联网）。"""
import json
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest

TOOL = Path(__file__).parents[1] / "tools" / "subtitle-viewer"
sys.path.insert(0, str(TOOL))
# 全量跑测时其它工具的同名模块已缓存进 sys.modules；清掉，让下面的导入用本工具的
for _stale in ("dev_server", "subtitle_lib", "sync_subtitles", "site_sync"):
    sys.modules.pop(_stale, None)

import site_sync  # noqa: E402
import sync_subtitles  # noqa: E402

MD = "# 标题\n\n`00:00:00 → 00:00:06`\n\n**Hello.**\n\n你好。\n"
MD_CHANGED = MD.replace("你好", "您好")


def _site(tmp_path):
    """两个书目录：`book a`（带空格）里 Unit 1/2，`book-b` 里 Unit 1。"""
    src = tmp_path / "src"
    for rel in ("book a/Unit 1.md", "book a/Unit 2.md", "book-b/Unit 1.md"):
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(MD, encoding="utf-8")
    return src


def _fake_http(src, remote_docs, online=None):
    """线上仿真：manifest = remote_docs；docs 下的文件内容取 online（缺省与本地相同），不在 manifest 的 404。"""
    online = online or {}
    remote_paths = {doc["path"] for doc in remote_docs}

    def get(url, timeout=30, retries=3):
        if url.endswith("manifest.json"):
            return 200, json.dumps({"docs": remote_docs}, ensure_ascii=False).encode("utf-8")
        rel = unquote(url.split("/docs/", 1)[1])
        if rel not in remote_paths:
            return 404, b""
        return 200, online.get(rel, (src / rel).read_bytes())

    return get


def test_doc_url_encodes_each_segment():
    assert site_sync.doc_url("http://h/s/", "reading explorer 3/【062】A B.md") == (
        "http://h/s/docs/reading%20explorer%203/%E3%80%90062%E3%80%91A%20B.md")


def test_diff_manifest():
    local = [{"path": "a/1.md"}, {"path": "b/2.md"}]
    remote = [{"path": "c/3.md"}, {"path": "b/2.md"}]
    assert site_sync.diff_manifest(local, remote) == (["a/1.md"], ["c/3.md"])


def test_check_doc_same_diff_and_404(tmp_path):
    src = _site(tmp_path)
    docs = [{"path": "book a/Unit 1.md"}, {"path": "book-b/Unit 1.md"}]
    get = _fake_http(src, docs, online={"book-b/Unit 1.md": MD_CHANGED.encode("utf-8")})
    assert site_sync.check_doc(src, "http://h/", docs[0], get) == ("book a/Unit 1.md", 200, "same")
    assert site_sync.check_doc(src, "http://h/", docs[1], get) == ("book-b/Unit 1.md", 200, "diff")
    assert site_sync.check_doc(src, "http://h/", docs[0], _fake_http(src, [])) == ("book a/Unit 1.md", 404, "diff")
    assert site_sync.fetch_all(src, "http://h/", docs, get) == {"book-b/Unit 1.md": 200}


def test_group_for_upload():
    assert site_sync.group_for_upload(["b/2.md", "a/1.md", "plain.md", "a/3.md"]) == {
        "b": ["b/2.md"], "a": ["a/1.md", "a/3.md"], "": ["plain.md"]}


def test_push_dry_run_one_scp_per_dir(tmp_path, monkeypatch):
    src = _site(tmp_path)
    remote = [{"path": "book a/Unit 1.md", "count": 1, "duration": 6},
              {"path": "book-b/Unit 1.md", "count": 1, "duration": 6}]
    # 线上：Unit 2 缺（新增），book-b 的内容是旧的（重排过，manifest 的 count/duration 看不出来）
    monkeypatch.setattr(site_sync, "http_get", _fake_http(src, remote, online={"book-b/Unit 1.md": MD_CHANGED.encode("utf-8")}))
    monkeypatch.setattr(site_sync, "load_remote", lambda: remote)
    calls, manifests = [], []

    def fake_run(cmd, dry):
        assert dry is True
        calls.append(cmd)
        if cmd[-1].endswith("/manifest.json"):
            manifests.append(Path(cmd[-2]).read_text(encoding="utf-8"))

    monkeypatch.setattr(sync_subtitles, "run", fake_run)
    assert site_sync.main(["push", "--src", str(src), "--dry-run"]) == 0

    base, host = sync_subtitles.REMOTE_BASE, sync_subtitles.REMOTE_HOST
    assert [cmd[0] for cmd in calls] == ["ssh", "scp", "ssh", "scp", "scp", "ssh"]  # 每目录 2 条 + manifest + chown
    assert calls[0][-1] == f"mkdir -p '{base}/docs/book a'"                      # ssh 远端命令：要 quote
    assert calls[1][1:5] == site_sync.SSH_OPTS
    assert calls[1][5] == str(src / "book a" / "Unit 2.md")
    assert calls[1][-1] == f"{host}:{base}/docs/book a/"                          # scp 远端路径：不能 quote
    assert calls[3][5] == str(src / "book-b" / "Unit 1.md")
    assert calls[4][-1] == f"{host}:{base}/manifest.json"
    assert calls[5][-1] == f"chown -R www:www {base}"
    assert sorted(doc["path"] for doc in json.loads(manifests[0])["docs"]) == [  # manifest 永远是全量的
        "book a/Unit 1.md", "book a/Unit 2.md", "book-b/Unit 1.md"]


def test_verify_exit_code_follows_consistency(tmp_path, monkeypatch):
    src = _site(tmp_path)
    remote = [{"path": "book a/Unit 1.md"}, {"path": "book a/Unit 2.md"}, {"path": "book-b/Unit 1.md"}]
    monkeypatch.setattr(site_sync, "load_remote", lambda: remote)
    monkeypatch.setattr(site_sync, "http_get", _fake_http(src, remote))
    assert site_sync.main(["verify", "--src", str(src)]) == 0
    stale = _fake_http(src, remote, online={"book-b/Unit 1.md": MD_CHANGED.encode("utf-8")})
    monkeypatch.setattr(site_sync, "http_get", stale)
    assert site_sync.main(["verify", "--src", str(src)]) == 1
    assert site_sync.main(["verify", "--src", str(src), "--book", "book a"]) == 0   # 只看这本书


def test_push_stops_when_online_has_extra(tmp_path, monkeypatch):
    src = _site(tmp_path)
    remote = [{"path": "book a/Unit 1.md"}, {"path": "old/gone.md"}]
    monkeypatch.setattr(site_sync, "load_remote", lambda: remote)
    monkeypatch.setattr(site_sync, "http_get", _fake_http(src, remote))
    with pytest.raises(SystemExit) as exc:
        site_sync.main(["push", "--src", str(src), "--dry-run", "--new-only"])
    assert "下线" in str(exc.value)


def test_unreachable_manifest_changes_nothing(tmp_path, monkeypatch):
    src = _site(tmp_path)

    def down(url, timeout=30, retries=3):
        raise RuntimeError("取回失败")

    monkeypatch.setattr(site_sync, "http_get", down)
    calls = []
    monkeypatch.setattr(sync_subtitles, "run", lambda cmd, dry: calls.append(cmd))
    with pytest.raises(SystemExit) as exc:
        site_sync.main(["push", "--src", str(src)])
    assert "未做任何改动" in str(exc.value)
    assert calls == []
