"""字幕站同步：plan（看差异）/ push（定点推送）/ verify（线上核对）。

全量 sync_subtitles.py 每篇一个 scp 连接，连跑几轮会触发服务器 SSH 连接限流；日常只新增几集时用本脚本，
每个书目目录只建一条 scp。

    python site_sync.py plan                      # 本地 vs 线上：新增 / 内容不同 / 线上有本地无
    python site_sync.py push --dry-run            # 只打印将执行的命令
    python site_sync.py push                      # 传新增或内容不同的 md + 重建的 manifest + chown
    python site_sync.py verify [--book 目录名]    # 线上与本地逐篇一致；不一致退出码 1

为什么逐篇取回：只比 manifest 查不出"在 manifest 里、磁盘上没有"的 404（2026-11-30 RE1 五篇、
12-04 两篇旧文件都这么漏过），重排过的集 count/duration 也不变。所以 plan/push 默认把线上已有的篇目
全取回比一遍 sha256；`--new-only` 跳过这步。线上有、本地无的篇目，推 manifest 会把它们下线——
默认先停，确认后加 `--allow-remove`。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

import sync_subtitles as full
from subtitle_lib import collect_docs

PUBLIC_BASE = "http://47.108.230.162/script/subtitles/"  # full.REMOTE_HOST + full.REMOTE_BASE 的公网地址
WORKERS = 6
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]  # 连不上就报错，不卡在交互提示上
SSH = ["ssh", *SSH_OPTS, full.REMOTE_HOST]


def http_get(url: str, timeout: int = 30, retries: int = 3) -> tuple[int, bytes]:
    """直连取回：公网 IP 不走系统代理（Clash 一关，进程里缓存的死代理会让请求 10061）。
    网络错误重试，仍失败抛 RuntimeError；HTTP 错误码原样返回。"""
    last: Exception | None = None
    for _ in range(max(1, retries)):
        try:
            with build_opener(ProxyHandler({})).open(Request(url), timeout=timeout) as response:
                return response.status, response.read()
        except HTTPError as exc:
            return exc.code, b""
        except OSError as exc:  # URLError / 超时 / 连接重置都是 OSError 子类
            last = exc
    raise RuntimeError(f"取回失败（已重试 {retries} 次）：{url}（{last}）")


def doc_url(base: str, rel: str) -> str:
    """manifest 相对路径 → 公网 URL；逐段编码，与页面 encodeURIComponent 一致。"""
    return f"{base}docs/" + "/".join(quote(part) for part in rel.split("/"))


def diff_manifest(local: list[dict], remote: list[dict]) -> tuple[list[str], list[str]]:
    """→ (本地有线上无, 线上有本地无)，按 path 升序。"""
    local_paths = {doc["path"] for doc in local}
    remote_paths = {doc["path"] for doc in remote}
    return sorted(local_paths - remote_paths), sorted(remote_paths - local_paths)


def check_doc(src: Path, base: str, doc: dict, get=None) -> tuple[str, int, str]:
    """取回一篇与本地比 sha256 → (path, HTTP 状态, same|diff)。调用方只传本地也有的篇目。"""
    status, body = (get or http_get)(doc_url(base, doc["path"]))
    if status != 200:
        return doc["path"], status, "diff"
    same = hashlib.sha256(body).digest() == hashlib.sha256((src / doc["path"]).read_bytes()).digest()
    return doc["path"], status, "same" if same else "diff"


def fetch_all(src: Path, base: str, docs: list[dict], get=None) -> dict[str, int]:
    """并发取回 → {path: HTTP 状态}，只含与本地不同（含 404）的篇目。"""
    with ThreadPoolExecutor(WORKERS) as pool:
        results = pool.map(lambda doc: check_doc(src, base, doc, get), docs)
    return {path: status for path, status, verdict in results if verdict != "same"}


def load_remote(base: str = PUBLIC_BASE, get=None) -> list[dict]:
    status, body = (get or http_get)(base + "manifest.json")
    if status != 200:
        raise RuntimeError(f"线上 manifest HTTP {status}")
    return json.loads(body.decode("utf-8"))["docs"]


def group_for_upload(paths: list[str]) -> dict[str, list[str]]:
    """待传篇目按书目目录归组：{目录: [path]}，根目录散文件归 ""。"""
    groups: dict[str, list[str]] = {}
    for path in paths:
        groups.setdefault(path.rsplit("/", 1)[0] if "/" in path else "", []).append(path)
    return groups


def push(groups: dict[str, list[str]], src: Path, docs: list[dict], dry: bool) -> int:
    """每个目录 ssh mkdir + 一条 scp，再传全量 manifest、chown。返回上传的篇数。"""
    for folder, paths in sorted(groups.items()):
        remote_dir = f"{full.REMOTE_BASE}/docs" + (f"/{folder}" if folder else "")
        # ssh 的远端命令交给对端 shell，目录名有空格必须 quote；scp 走 SFTP、路径原样送达，quote 了反而 255
        full.run([*SSH, f"mkdir -p {shlex.quote(remote_dir)}"], dry)
        full.run(["scp", *SSH_OPTS, *(str(src / path) for path in paths), f"{full.REMOTE_HOST}:{remote_dir}/"], dry)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
        json.dump({"docs": docs}, handle, ensure_ascii=False, indent=2)
        manifest = Path(handle.name)
    try:
        full.run(["scp", *SSH_OPTS, str(manifest), f"{full.REMOTE_HOST}:{full.REMOTE_BASE}/manifest.json"], dry)
    finally:
        manifest.unlink(missing_ok=True)  # 无论上传成败都清掉临时 manifest
    full.run([*SSH, f"chown -R www:www {shlex.quote(full.REMOTE_BASE)}"], dry)
    return sum(map(len, groups.values()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="字幕站同步：plan / push / verify")
    parser.add_argument("command", choices=("plan", "push", "verify"))
    parser.add_argument("--src", type=Path, default=None, help="本地字幕目录（默认读 config.json 的 src_root）")
    parser.add_argument("--book", default=None, help="verify 只看这个书目目录")
    parser.add_argument("--dry-run", action="store_true", help="push 只打印命令")
    parser.add_argument("--new-only", action="store_true", help="plan/push 不逐篇取回，只按 manifest 判断新增")
    parser.add_argument("--allow-remove", action="store_true", help="允许推 manifest 把线上有、本地无的篇目下线")
    args = parser.parse_args(argv)
    if args.book and args.command != "verify":
        parser.error("--book 只用于 verify（plan/push 上传的是全量 manifest）")

    src = args.src or full.read_src()
    docs = [doc for doc in collect_docs(src) if not args.book or doc["path"].startswith(args.book + "/")]
    try:
        remote = load_remote()
    except RuntimeError as exc:
        sys.exit(f"{exc}；未做任何改动")
    if args.book:  # 只看一本书时，线上也只比这本书，否则别的书全成了"线上有本地无"
        remote = [doc for doc in remote if doc["path"].startswith(args.book + "/")]
    new, removed = diff_manifest(docs, remote)
    remote_paths = {doc["path"] for doc in remote}
    stale = (
        {}
        if args.new_only and args.command != "verify"
        else fetch_all(src, PUBLIC_BASE, [doc for doc in docs if doc["path"] in remote_paths])
    )
    print(f"本地 {len(docs)} 篇 / 线上 {len(remote)} 篇："
          f"新增 {len(new)}，线上内容不同 {len(stale)}，线上有本地无 {len(removed)}")
    for label, paths in (("+ 新增", new), ("~ 不同", list(stale)), ("- 线上独有", removed)):
        for path in paths:
            print(f"  {label} {path}" + (f"（HTTP {stale[path]}）" if path in stale else ""))

    if args.command == "verify":
        if new or stale or removed:
            return 1
        print("线上与本地逐篇一致")
        return 0
    if removed and not args.allow_remove:
        sys.exit("线上有、本地无的篇目，推 manifest 会把它们下线；确认要下线加 --allow-remove")
    groups = group_for_upload(new + list(stale))
    if not groups:
        print("没有需要上传的篇目")
        return 0
    if args.command == "plan":
        return 0
    count = push(groups, src, docs, args.dry_run)
    print(f"完成：{count} 篇 + manifest（{len(docs)} 篇）" + ("（dry-run，未做任何改动）" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
