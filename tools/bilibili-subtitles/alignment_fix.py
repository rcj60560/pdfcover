"""排版修复单：逐块审核后，对某集的中英切点做最小修正并回填到运行中的服务（默认 127.0.0.1:8600）。

修复单是 UTF-8 纯文本，一条问题一个标题行，后跟每个受影响块的完整新中文（每块一行）：

    ## recut 114-116 | EN[114] 末句的译文整句落在 ZH[114]，三块重切
    <114> 幻听，总觉得有人在伤害自己。于是他被送到了
    <115> 圣雷米这座镇上的精神病院接受治疗。
    ## untranslated 20-21 | 学生例句整句未译
    <20> 弯折，它也不会断掉。你能给我一个关于flexible的句子吗？我的朋友
    ## missing 63 | 词典漏译，只报告不回填

    python alignment_fix.py <job_id> --fixes 修复单.txt            # 校验 + 预览（默认）
    python alignment_fix.py <job_id> --fixes 修复单.txt --apply    # 回填，再拉 rows 逐块复核
    --skip 2,5   跳过指定条目（序号见预览）

放行规则：块号不越界、不重叠、不留空块；recut 类要求受影响块拼接后与现文逐字符相同（只放行切口处的
标点增删），防止"重切"时顺手改了译文；其它类（补译、去重）不做字符校验，靠预览人工过目。
回填后用服务端同一套切块规则回环校验，确保落盘的块与修复单逐字一致。
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import subtitle_core as core

BASE = os.environ.get("BILISUB_BASE", "http://127.0.0.1:8600").rstrip("/")
HEADER = re.compile(r"^##\s+(\S+)\s+([\d,\-]+)(?:\s*\|\s*(.*))?$")
BLOCK = re.compile(r"^<(\d+)>\s?(.*)$")
_CUT_PUNCT = re.compile(r"[\s，。、！？；：“”\"‘’（）()…—,.!?:;\-·~～]+")  # 切口处允许增删的标点


def api(path: str, data: dict | None = None, timeout: int = 120) -> dict:
    """调本机服务的 JSON 接口（直连，不吃系统代理）；服务端报错时返回它的 {ok, error}。"""
    body = None if data is None else json.dumps(data).encode("utf-8")
    request = Request(BASE + path, data=body, method="GET" if data is None else "POST",
                      headers={"Content-Type": "application/json"})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        payload = exc.read().decode("utf-8", "replace")
        try:
            return json.loads(payload)
        except ValueError:
            return {"ok": False, "error": payload[:200] or f"HTTP {exc.code}"}


def get_rows(job_id: str) -> list[dict]:
    data = api(f"/api/jobs/{job_id}/rows")
    if not data.get("rows"):
        raise LookupError(data.get("error") or "服务没有返回字幕行（先完成识别）")
    return data["rows"]


def parse_fix_sheet(text: str) -> tuple[list[dict], list[str]]:
    """→ (修复条目, 解析不了的问题行)。条目 = {kind, reason, new: {块号: 新中文}}；`# none` 表示没有问题。"""
    fixes: list[dict] = []
    problems: list[str] = []
    current: dict | None = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("# none"):
            continue
        head = HEADER.match(line)
        if head:
            current = {"kind": head.group(1).lower(), "reason": (head.group(3) or "").strip(), "new": {}}
            fixes.append(current)
            continue
        block = BLOCK.match(line)
        if block and current is not None:
            current["new"][int(block.group(1))] = block.group(2).strip()
            continue
        problems.append(f"第 {lineno} 行无法解析：{line[:60]!r}")
    return fixes, problems


def assess(chinese: list[str], fixes: list[dict]) -> list[dict]:
    """给每条修复标状态与问题。状态：report（只报告）/ pure（纯挪动）/ punct（只动了切口标点）/
    rewrite（补译、去重等改了字符）/ unsafe（标称 recut 却改了字符，不放行）。"""
    assessed = []
    used: dict[int, str] = {}
    for index, fix in enumerate(fixes, 1):
        blocks = sorted(fix["new"])
        issues: list[str] = []
        if fix["kind"] == "missing":
            assessed.append({"id": index, **fix, "blocks": blocks, "state": "report", "issues": issues})
            continue
        if not blocks:
            issues.append("没有修改行")
        if any(block >= len(chinese) for block in blocks):
            issues.append("块号越界")
        if blocks and blocks != list(range(blocks[0], blocks[-1] + 1)):
            issues.append("块号不连续")
        for block in blocks:
            if block in used:
                issues.append(f"块 {block} 与第 {used[block]} 条重叠")
            used[block] = index
        if any(not text for text in fix["new"].values()):
            issues.append("有空块")
        old = "".join(chinese[block] for block in blocks if block < len(chinese))
        new = "".join(fix["new"][block] for block in blocks)
        if old == new:
            state = "pure"
        elif _CUT_PUNCT.sub("", old) == _CUT_PUNCT.sub("", new):
            state = "punct"
        else:
            state = "unsafe" if fix["kind"] == "recut" else "rewrite"
        assessed.append({"id": index, **fix, "blocks": blocks, "state": state, "issues": issues})
    return assessed


def render_preview(english: list[str], chinese: list[str], assessed: list[dict]) -> str:
    """逐条打印：块号/状态/问题 + 受影响块的新旧对照；改了字符的附差异片段。"""
    lines = []
    for item in assessed:
        label = f"#{item['id']} [{item['kind']} / {item['state']}]"
        lines.append(f"=== {label}{' ' + ' '.join(item['issues']) if item['issues'] else ''} | {item['reason']}")
        if item["state"] == "report":
            continue
        for block in item["blocks"]:
            if block >= len(chinese):
                lines.append(f"  [{block}] (越界) 新 {item['new'][block]}")
                continue
            lines += [f"  [{block}] EN {english[block]}",
                      f"        旧 {chinese[block]}",
                      f"        新 {item['new'][block]}"]
        if item["state"] in ("unsafe", "rewrite"):
            old = "".join(chinese[block] for block in item["blocks"] if block < len(chinese))
            new = "".join(item["new"][block] for block in item["blocks"])
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
                if tag != "equal":
                    lines.append(f"        差异 {tag}: 「{old[i1:i2]}」→「{new[j1:j2]}」")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="排版修复单：校验、预览、回填")
    parser.add_argument("job_id")
    parser.add_argument("--fixes", type=Path, required=True, help="修复单 txt")
    parser.add_argument("--apply", action="store_true", help="真正回填（默认只校验和预览）")
    parser.add_argument("--skip", default="", help="跳过的条目序号，如 2,5")
    args = parser.parse_args(argv)
    skip = {int(part) for part in args.skip.split(",") if part.strip()}
    try:
        rows = get_rows(args.job_id)
    except (LookupError, OSError) as exc:
        sys.exit(f"取不到任务 {args.job_id} 的字幕行：{exc}（服务要在 {BASE} 运行）")
    english = [row["english"] for row in rows]
    chinese = [row["chinese"] for row in rows]
    fixes, problems = parse_fix_sheet(args.fixes.read_text(encoding="utf-8-sig"))
    assessed = assess(chinese, fixes)
    print(render_preview(english, chinese, assessed) if assessed else "修复单里没有问题条目")
    for problem in problems:
        print("!! " + problem)
    if problems or not args.apply:
        return 1 if problems else 0

    chosen = []
    blocked = 0
    for item in assessed:
        if item["state"] == "report" or item["id"] in skip:
            continue
        if item["issues"] or item["state"] == "unsafe":
            print(f"!! #{item['id']} 未放行（{item['state']} {' '.join(item['issues'])}），需人工处理")
            blocked += 1
            continue
        chosen.append(item)
    if not chosen:
        print("没有可回填的修改" if assessed else "修复单里没有可回填的条目")
        return 1 if blocked else 0
    chunks = list(chinese)
    for item in chosen:
        for block, text in item["new"].items():
            chunks[block] = text
    payload = "\n\n".join(chunks)
    back = core.split_aligned_chinese(payload)  # 服务端就是按这个规则切块回填的
    if back != chunks or len(back) != len(chinese):
        bad = [index for index, (a, b) in enumerate(zip(back, chunks)) if a != b]
        print(f"!! 回环校验失败（段数 {len(back)}/{len(chinese)}，不一致块 {bad[:8]}），未回填")
        return 1
    response = api(f"/api/jobs/{args.job_id}/import-chinese", {"text": payload})
    if not response.get("ok"):
        print("!! 回填被拒：" + str(response.get("error")))
        return 1
    same = [row["chinese"] for row in get_rows(args.job_id)] == chunks
    print(f"已回填 {len(chosen)} 条（{', '.join('#' + str(item['id']) for item in chosen)}），"
          f"服务端逐块比对一致 = {same}")
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())
