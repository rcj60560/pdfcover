"""批量集落盘：把批次里指定集的 md 直接下载进书目文件夹（不经浏览器），可顺带产出逐块审核材料。

    python episode_export.py --episodes 62-70 --dest "<书目文件夹>" [--batch 批次id] [--audit-dir 目录] [--overwrite]

- 不给 --batch 用最近一个批次；集号取分 P 标题里【0NN】的编号（如【062】）。
- 文件名取响应头 Content-Disposition，与页面「下载 Markdown」完全同源（= 视频标题-双语字幕.md）；
  已存在的文件默认不覆盖（重排过的集加 --overwrite 重下）。
- 每集落盘后体检：md 块数 = 服务端行数 = 文件头「共 N 条」，中文无空块；不过计入失败，退出码 1。
- --audit-dir：每集另写一份 epo_0NN.txt（`[i] EN …` / `   ZH …` 两行一块），供逐块审核；审出的问题写成
  修复单，用 alignment_fix.py 回填后加 --overwrite 重新导出。

服务需在运行（默认 127.0.0.1:8600，环境变量 BILISUB_BASE 可改）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote
from urllib.request import ProxyHandler, Request, build_opener

from batch_core import parse_ps

BASE = os.environ.get("BILISUB_BASE", "http://127.0.0.1:8600").rstrip("/")
TS_LINE = re.compile(r"^`(\d{1,2}:\d{2}(?::\d{2})?)\s*→\s*(\d{1,2}:\d{2}(?::\d{2})?)`$")
BOLD = re.compile(r"^\*\*.+\*\*$")
EPISODE = re.compile(r"【(\d{2,})】")


def _open(path: str):
    """直连本机服务（不吃系统代理）。"""
    return build_opener(ProxyHandler({})).open(Request(BASE + path), timeout=60)


def get_json(path: str) -> dict:
    with _open(path) as response:
        return json.loads(response.read().decode("utf-8"))


def download_md(job_id: str) -> tuple[bytes, str]:
    """→ (md 字节, Content-Disposition)，与页面「下载 Markdown」同一个接口。"""
    with _open(f"/api/jobs/{job_id}/download/md") as response:
        return response.read(), response.headers.get("Content-Disposition", "")


def latest_batch_id() -> str:
    batches = get_json("/api/batch/list")["batches"]
    if not batches:
        raise LookupError("服务里没有批次")
    return max(batches, key=lambda item: item.get("created_at", ""))["batch_id"]


def episode_number(title: str) -> int | None:
    """'【062】Reading Explorer 3 …' → 62。"""
    match = EPISODE.search(title)
    return int(match.group(1)) if match else None


def parse_md_blocks(text: str) -> list[tuple[str, list[str]]]:
    """按页面 core.js 的 parseSubtitleMd 同一套规则切块（`---` 分隔、时间戳行、**英文**、其余为中文）。"""
    blocks = []
    for chunk in re.split(r"\n-{3,}\n", text.replace("\r\n", "\n")):
        lines = [line.strip() for line in chunk.split("\n") if line.strip()]
        ts = next((line for line in lines if TS_LINE.match(line)), None)
        if ts is None:
            continue
        english = " ".join(line[2:-2] for line in lines if BOLD.match(line))
        blocks.append((english, [line for line in lines if line != ts and not BOLD.match(line)]))
    return blocks


def filename_from_disposition(value: str) -> str | None:
    match = re.search(r"filename\*=UTF-8''(.+)$", value)
    return unquote(match.group(1).strip()) if match else None


def check_md(text: str, server_count: int) -> list[str]:
    """落盘前体检，返回问题列表（空 = 通过）。"""
    blocks = parse_md_blocks(text)
    claimed = re.search(r"共 (\d+) 条", text[:600])
    problems = []
    if len(blocks) != server_count:
        problems.append(f"md {len(blocks)} 块 ≠ 服务端 {server_count} 行")
    if claimed and int(claimed.group(1)) != len(blocks):
        problems.append(f"文件头声明 {claimed.group(1)} 条 ≠ 实际 {len(blocks)} 块")
    empty = [index for index, (_, chinese) in enumerate(blocks) if not any(chinese)]
    if empty:
        problems.append(f"中文空块 {len(empty)} 个（块 {empty[:8]}）")
    return problems


def audit_text(rows: list[dict]) -> str:
    """逐块对照的纯文本（给审核读）：`[i] EN …` / `   ZH …`。"""
    return "\n".join(f"{index:>3}] EN {row['english']}\n     ZH {row['chinese']}"
                     for index, row in enumerate(rows)) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="批量集落盘：下载 md 进书目文件夹，可产出逐块审核材料")
    parser.add_argument("--episodes", required=True, help="集号，如 62-70,73（标题里【0NN】的编号）")
    parser.add_argument("--dest", type=Path, required=True, help="书目文件夹（src_root 下的书目录）")
    parser.add_argument("--batch", default=None, help="批次 id（默认最近一个）")
    parser.add_argument("--audit-dir", type=Path, default=None, help="另写逐块审核材料 epo_0NN.txt 到此目录")
    parser.add_argument("--overwrite", action="store_true", help="目标文件已存在时覆盖")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except OSError as exc:  # URLError 是 OSError 子类：服务没启动时给一句人话，不甩调用栈
        sys.exit(f"连不上服务 {BASE}（{exc}）；先在工具箱里启动「B站双语字幕」")


def run(args: argparse.Namespace) -> int:
    items = get_json(f"/api/batch/{args.batch or latest_batch_id()}")["batch"]["items"]
    by_number = {episode_number(item["title"]): item for item in items if item.get("job_id")}
    failed = 0
    for number in parse_ps(args.episodes, available=10**6):
        label = f"【{number:03d}】"
        item = by_number.get(number)
        if item is None:
            print(f"!! {label} 批次里没有这一集，或转写失败没有任务")
            failed += 1
            continue
        rows = get_json(f"/api/jobs/{item['job_id']}/rows").get("rows") or []
        data, disposition = download_md(item["job_id"])
        name = filename_from_disposition(disposition) or f"{item['title']}-双语字幕.md"
        target = args.dest / name
        if target.exists() and not args.overwrite:
            print(f"   {label} 已存在，未覆盖：{name}（重排过要重下加 --overwrite）")
            continue
        problems = check_md(data.decode("utf-8"), len(rows))
        if not rows:
            problems.append("服务端没有字幕行")
        args.dest.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if args.audit_dir:
            args.audit_dir.mkdir(parents=True, exist_ok=True)
            (args.audit_dir / f"epo_{number:03d}.txt").write_text(audit_text(rows), encoding="utf-8")
        print(f"{'!!' if problems else '通过'} {label} {name}｜{len(rows)} 行"
              + ("" if not problems else "｜" + "；".join(problems)))
        failed += bool(problems)
    print("全部通过" if not failed else f"{failed} 集有问题，请检查")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
