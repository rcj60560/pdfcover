"""词典精翻的一键排版：无头调用本机 claude，把整段中文对齐到英文字幕块。

流程外置于 app.py 之外，方便单测提示词构造与错误提示。
页面入口是 run_align():默认在干净的工作进程(align_worker.py)里调 claude——服务进程跑过
faster-whisper 后自己起的 claude 子进程会秒退(2026-12-01 实录),见 run_in_worker 的说明。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import subtitle_core as core

ALIGN_TIMEOUT_SECONDS = 600
WORKER_SCRIPT = Path(__file__).with_name("align_worker.py")
WORKER_GRACE_SEC = 30  # 工作进程自己会按 timeout 杀 claude,服务端多等一会儿收它的尸

_PROMPT_TEMPLATE = """你是双语字幕排版器。任务：把整段中文译文按英文字幕块的断句点切分对齐。

规则：
1. 共 {count} 个英文字幕块，输出必须正好 {count} 段中文，按顺序一一对应。相邻的块不得合并成一段，哪怕某块英文很短。
2. 每段中文单独成块，块与块之间空一行；不要序号、不要解释、不要 markdown 代码块。
3. 句中被切断的块，中文跟着同一语义点切断，跨块连读仍是完整通顺的一句。
4. 译文以给定中文为准，只修明显硬伤（错字、换行接缝断裂、拼音转写错误），不要改写风格。
5. 任何一段都不能为空；某块英文对应的中文极短时给几个字即可。译文全文都要分配到各段，一句都不能丢。
6. 译文的最后一句必须完整落在最后一段的结尾，不得截断。输出前自查：段数正好 {count}，最后一段的结尾与译文结尾一致。

英文字幕块：
{blocks}

整段中文译文：
{chinese}
"""


def build_align_prompt(rows: Sequence[core.BilingualRow], chinese: str) -> str:
    blocks = "\n".join(f"[{index + 1:03d}] {row.english}" for index, row in enumerate(rows))
    return _PROMPT_TEMPLATE.format(count=len(rows), blocks=blocks, chinese=chinese.strip())


_PUNCT_RE = re.compile(r"[\s，。、！？；：“”\"'‘’（）()…—,.!?:;\-~～·《》<>]+")
_TAIL_CHARS = 6  # 结尾比对取译文的最后几个有效字符:少到能容忍改错字,多到能抓住截断


def normalize_for_match(text: str) -> str:
    return _PUNCT_RE.sub("", text or "")


def validate_alignment(chunks: list[str], row_count: int, raw_chinese: str) -> str | None:
    """排版结果自检:段数必须相等;最后一段必须以译文结尾收束(允许改错字,不允许截断/丢句)。有问题返回原因,否则 None。"""
    if len(chunks) != row_count:
        return f"模型返回 {len(chunks)} 段，当前字幕 {row_count} 条"
    tail = normalize_for_match(raw_chinese)[-_TAIL_CHARS:]
    if tail and tail not in normalize_for_match("".join(chunks))[-60:]:
        return (f"最后一句被截断：译文以“…{raw_chinese.strip()[-18:]}”结尾，"
                f"排版结果以“…{(chunks[-1] if chunks else '').strip()[-18:]}”结尾")
    return None


def _kill_process_tree(pid: int) -> None:
    """Windows 下 cmd /c 包装的 claude.cmd 超时后，cmd 死了 node 成孤儿——必须杀整棵树。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=10)
        else:
            os.kill(pid, 9)
    except OSError:
        pass


def _build_command(executable: str) -> list[str]:
    command = [executable, "-p", "--output-format", "text"]
    # 显式压低 effort：无头会话会原样继承全局 effortLevel（xhigh/max），GLM 会把 32k 输出预算全花在
    # "逐块推演"上，Lesson B 这类长集正文还没开始就被 max_tokens 掐断（2026-11-28 008 集两次失败实录；
    # 成功的集也都在 26k~30k 思考 token 的悬崖边）。机械切分用不上 xhigh。
    # 必须排在 --model 之前：下方"去掉 --model 裸跑重试"按 --model 位置截断，effort 要留着。
    # BILISUB_ALIGN_EFFORT 置空 = 不传，完全跟随本机配置
    effort = os.environ.get("BILISUB_ALIGN_EFFORT", "low").strip().lower()
    if effort:
        command += ["--effort", effort]
    model = os.environ.get("BILISUB_ALIGN_MODEL", "haiku")  # 机械切分任务用快档，不跟全局 max 设置
    if model:
        command += ["--model", model]
    if executable.lower().endswith((".cmd", ".bat")):
        command = ["cmd", "/c", *command]
    return command


def _run(command: list[str], prompt: str, timeout: int) -> subprocess.CompletedProcess:
    """Popen+communicate：超时瞬间树还活着，taskkill /T 才杀得掉 node 孙进程。

    subprocess.run(timeout=...) 会先杀直接子进程(cmd 包装)再抛 TimeoutExpired，
    那时树根已死、孙进程已脱管——必须在抛出前对存活树根下 taskkill /F /T。
    """
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
    )
    try:
        stdout, stderr = process.communicate(input=prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(process.pid)
        raise
    return subprocess.CompletedProcess(process.args, process.returncode or 0,
                                       stdout=stdout or "", stderr=stderr or "")


def run_claude_align(prompt: str, timeout: int = ALIGN_TIMEOUT_SECONDS) -> str:
    """无头调用本机 claude CLI（stdin 进、stdout 出）；失败给可操作提示。

    超时杀整棵进程树；带 --model 快档失败时去掉该参数裸跑一次（兼容没配该模型别名的网关）。
    """
    executable = shutil.which("claude")
    if not executable:
        raise RuntimeError("未找到 claude 命令——一键排版需要本机已安装 Claude Code 并在 PATH 中")

    command = _build_command(executable)
    try:
        result = _run(command, prompt, timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"排版超时（>{timeout} 秒），已终止进程树，可重试，或改用「保存，交给 Claude 排版」") from exc
    except OSError as exc:
        raise RuntimeError(f"claude 命令启动失败：{exc}") from exc
    if (result.returncode != 0 or not (result.stdout or "").strip()) and "--model" in command:
        # 快档不被网关认识 → 去掉 --model 及其值，保留 cmd /c 包装裸跑一次
        retry_command = command[:command.index("--model")]
        try:
            result = _run(retry_command, prompt, timeout)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"排版超时（>{timeout} 秒），已终止进程树，可重试，或改用「保存，交给 Claude 排版」") from exc
        except OSError as exc:
            raise RuntimeError(f"claude 命令启动失败：{exc}") from exc
    output = (result.stdout or "").strip()
    if result.returncode != 0 or not output:
        detail = (result.stderr or "").strip().splitlines()
        hint = detail[-1] if detail else f"退出码 {result.returncode}"
        raise RuntimeError(f"claude 调用失败：{hint}")
    return output


def run_in_worker(prompt: str, timeout: int = ALIGN_TIMEOUT_SECONDS) -> str:
    """在干净的工作进程(align_worker.py)里跑 run_claude_align。

    2026-12-01:服务进程跑过 faster-whisper(ctranslate2 / Intel OpenMP)后,自己起的 claude 子进程会
    1 秒就退、退出码 0、无输出(同材料在新进程 185 段照常排完,触发条件未坐实)。把 claude 调用挪到
    这个子进程里,服务进程加载过什么都不再影响排版。工作进程失败/超时原样转成 RuntimeError。
    """
    command = [sys.executable, "-X", "utf8", str(WORKER_SCRIPT), str(timeout)]
    try:
        result = _run(command, prompt, timeout + WORKER_GRACE_SEC)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"排版超时（>{timeout} 秒），已终止进程树，可重试，或改用「保存，交给 Claude 排版」") from exc
    except OSError as exc:
        raise RuntimeError(f"排版工作进程启动失败：{exc}") from exc
    output = (result.stdout or "").strip()
    if result.returncode != 0 or not output:
        detail = (result.stderr or "").strip().splitlines()
        hint = detail[-1] if detail else f"退出码 {result.returncode}"
        raise RuntimeError(f"排版失败：{hint}")
    return output


def run_align(prompt: str, timeout: int = ALIGN_TIMEOUT_SECONDS) -> str:
    """页面入口:HTTP 直连优先 → claude CLI 工作进程 → 进程内直调(排障)。BILISUB_ALIGN_MODE=api|cli|inline 可强制某一条。"""
    mode = os.environ.get("BILISUB_ALIGN_MODE", "auto").strip().lower() or "auto"
    errors: list[str] = []
    if mode in ("auto", "api"):
        try:
            return run_via_api(prompt, timeout)
        except RuntimeError as exc:
            if "HTTP 429" in str(exc):
                raise  # 网关限额/限流:命令行通道走的是同一个账号,只会白等几分钟;立刻把"几点恢复"告诉用户
            errors.append(f"HTTP 直连:{exc}")
            if mode == "api":
                raise
    if mode in ("auto", "cli"):
        try:
            return run_in_worker(prompt, timeout)
        except RuntimeError as exc:
            errors.append(f"claude 工作进程:{exc}")
            if mode == "cli":
                raise
    if mode in ("auto", "inline") or errors:
        try:
            return run_claude_align(prompt, timeout)
        except RuntimeError as exc:
            errors.append(f"claude 进程内:{exc}")
    raise RuntimeError(" | ".join(errors) or f"未知 BILISUB_ALIGN_MODE={mode!r}")


# ---- 长集分段排版(2026-12-10) ----
# 787 块的长集一次排不完:实测 effort=low 也会把 32000 的输出额度全花在思考上(stop_reason=max_tokens、
# 正文 0 字、耗时 438 秒),页面再自动重排 3 次,把网关的 5 小时额度烧光。所以超过 ALIGN_SINGLE_MAX_ROWS 块
# 就分段:先让模型给每个分段边界摘一句"锚文本"在译文里定位切点,再逐段排版(每段 ≤ ALIGN_SEGMENT_ROWS 块),
# 每段照常校验段数与结尾,最后拼回整集。
ALIGN_SINGLE_MAX_ROWS = int(os.environ.get("BILISUB_ALIGN_SINGLE_MAX", "450") or 450)
ALIGN_SEGMENT_ROWS = int(os.environ.get("BILISUB_ALIGN_SEGMENT_ROWS", "250") or 250)

_CUT_PROMPT_TEMPLATE = """你是双语字幕排版器的切点定位器。整段中文译文是按英文字幕块的顺序翻译的，现在要把字幕块分成几段分别排版，需要知道每个边界在译文里的位置。

下面每个边界给出了边界块前后的英文字幕块（带编号）。对每个边界：找出边界块（编号见每个边界的说明）对应的中文的**结尾处**，从译文里原样摘出结尾处连续的 8～12 个字作为「锚文本」。锚文本必须逐字取自译文、连续不断，紧跟在它后面的译文就是下一块的开头。

{boundaries}

整段中文译文：
{chinese}

输出格式：每行一个，写成「边界块编号|锚文本」，例如「250|这就是今天的家庭作业」。只输出这些行，不要解释、不要别的内容。
"""


def build_cut_prompt(rows: Sequence[core.BilingualRow], chinese: str, boundaries: list[int]) -> str:
    parts = []
    for boundary in boundaries:  # boundary = 前一段最后一块的编号(1 起)
        context = "\n".join(f"[{index + 1:03d}] {rows[index].english}"
                            for index in range(max(0, boundary - 3), min(len(rows), boundary + 2)))
        parts.append(f"边界块编号 {boundary:03d}（第 {boundary} 块是前一段的最后一块，第 {boundary + 1} 块是后一段的第一块）：\n{context}")
    return _CUT_PROMPT_TEMPLATE.format(boundaries="\n\n".join(parts), chinese=chinese.strip())


def parse_cut_anchors(output: str) -> dict[int, str]:
    """切点定位器的输出 → {边界块编号: 锚文本}；每行「编号|锚文本」（竖线/冒号、方括号都容错）。"""
    anchors: dict[int, str] = {}
    for line in (output or "").splitlines():
        match = re.match(r"\s*\[?(\d+)\]?\s*[|｜:：]\s*(.+?)\s*$", line)
        if match:
            anchors[int(match.group(1))] = match.group(2).strip()
    return anchors


def _normalized_with_index(text: str) -> tuple[str, list[int]]:
    """去掉标点空白后的串 + 每个保留字符在原串里的下标（把匹配位置映射回原文用）。"""
    chars, index = [], []
    for position, char in enumerate(text):
        if not _PUNCT_RE.fullmatch(char):
            chars.append(char)
            index.append(position)
    return "".join(chars), index


def find_cut_positions(chinese: str, anchors: dict[int, str], boundaries: list[int]) -> list[int]:
    """把各边界的锚文本按顺序在译文里定位 → 每个边界在原文里的切割下标（切在锚文本之后）。
    锚文本整句找不到时退一步只用它末尾 6 个有效字符（容错改标点/错字）；还找不到抛 ValueError。"""
    normalized, index = _normalized_with_index(chinese)
    positions: list[int] = []
    search_from = 0
    for boundary in boundaries:
        anchor = (anchors.get(boundary) or "").strip()
        needle = _normalized_with_index(anchor)[0]
        hit = None
        for candidate in ([needle, needle[-6:]] if len(needle) > 6 else [needle]):
            if not candidate:
                continue
            at = normalized.find(candidate, search_from)
            if at >= 0:
                hit = (at + len(candidate), index[at], index[at + len(candidate) - 1] + 1)
                break
        if hit is None:
            raise ValueError(f"边界 {boundary} 的锚文本在译文里找不到：「{anchor[-14:]}」")
        search_from = hit[0]
        cut = hit[2]
        while cut < len(chinese) and _PUNCT_RE.fullmatch(chinese[cut]):
            cut += 1  # 锚后面紧跟的句号/引号/换行归前一段(比对时忽略了标点,切点要补回去)
        positions.append(cut)
    return positions


def locate_cuts(rows: Sequence[core.BilingualRow], chinese: str, boundaries: list[int],
                run=None, attempts: int = 2) -> list[int]:
    """让模型给每个分段边界摘锚文本，再在译文里定位成切点。定位不成重试，仍不成给出可读的失败原因。"""
    runner = run or run_align
    problem = ""
    for _ in range(max(1, attempts)):
        anchors = parse_cut_anchors(runner(build_cut_prompt(rows, chinese, boundaries)))
        missing = [boundary for boundary in boundaries if boundary not in anchors]
        if missing:
            problem = f"切点定位器没有给出边界 {missing} 的锚文本"
            continue
        try:
            return find_cut_positions(chinese, anchors, boundaries)
        except ValueError as exc:
            problem = str(exc)
    raise RuntimeError(f"长集分段定位失败：{problem}（已重试 {attempts} 次）。请再点一次排版")


def align_in_segments(rows: Sequence[core.BilingualRow], chinese: str, run=None, locate=None,
                      attempts: int = 3, segment_rows: int | None = None) -> list[str]:
    """长集分段排版：定位切点 → 逐段排版（每段校验段数与结尾，不对就重排）→ 拼回整集。
    返回与 rows 等长的中文块列表。"""
    runner = run or run_align
    segment_rows = segment_rows or ALIGN_SEGMENT_ROWS
    boundaries = list(range(segment_rows, len(rows), segment_rows))
    cuts = (locate or locate_cuts)(rows, chinese, boundaries, run=runner)  # 定位与排版用同一个执行器(测试里都是假的)
    edges = [0, *cuts, len(chinese)]
    starts = [0, *boundaries]
    chunks: list[str] = []
    for number, (low, high, first, last) in enumerate(zip(edges, edges[1:], starts, [*boundaries, len(rows)]), 1):
        piece = chinese[low:high].strip()
        problem = ""
        for _ in range(max(1, attempts)):
            pieces = core.split_aligned_chinese(runner(build_align_prompt(rows[first:last], piece)))
            problem = validate_alignment(pieces, last - first, piece)
            if problem is None:
                chunks.extend(pieces)
                break
        if problem:
            raise RuntimeError(
                f"第 {number} 段（第 {first + 1}–{last} 块）排版失败：{problem}（已自动重排 {attempts} 次）。请再点一次排版")
    return chunks


# ---- HTTP 直连(2026-12-01) ----
# 服务进程跑过 whisper 后,它下面任何子进程都起不了 claude.exe(连 --version 都打不出一个字),工作进程也
# 救不了。改成直接调模型网关:同一个模型、同一份提示词,输入输出与 CLI 一致,不再依赖进程能不能起来。
API_MAX_TOKENS = 32000  # 思考 + 正文一起算:185 块的正文约 7k,effort low 的思考约 9k,留足余量
_MODEL_SUFFIX_RE = re.compile(r"\[\d+[mk]\]$", re.I)  # 网关的模型名不带上下文后缀,glm-5.4[1M] → glm-5.4
API_CONNECT_RETRIES = max(1, int(os.environ.get("BILISUB_ALIGN_RETRIES", "3") or 3))  # 连不上网关的重试次数
API_CONNECT_TIMEOUT_SEC = 5  # 只用于连通性探测;真正的请求仍用调用方给的 timeout(要等模型写完)
API_RETRY_SLEEP_SEC = 2.0


def urlopen(request: Request, timeout: float):
    """直连网关,不走系统代理。

    urllib.request.urlopen 的默认 opener 在进程里第一次调用时就把系统代理设置缓存死了:服务启动时
    Clash 的系统代理开着,之后 Clash 一关,之后每次请求都是 [WinError 10061](12-01、12-02 两次实录,
    只能重启服务)。网关 open.bigmodel.cn 是国内地址,本来就不需要代理;真要走代理设
    BILISUB_ALIGN_PROXY=http://127.0.0.1:7897。
    """
    proxy = os.environ.get("BILISUB_ALIGN_PROXY", "").strip()
    handler = ProxyHandler({"http": proxy, "https": proxy} if proxy else {})
    return build_opener(handler).open(request, timeout=timeout)


def _probe_host(base: str, timeout: float) -> None:
    """请求前先探一下 TCP 连通性:这个网络偶发连接挂死(握手包无应答),直接发请求会干等到 timeout。"""
    parts = urlsplit(base)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    socket.create_connection((parts.hostname, port), timeout=timeout).close()


def load_api_config(settings_path: Path | None = None) -> tuple[str | None, str | None, str]:
    """(base_url, token, model):先读环境变量,缺的再从 ~/.claude/settings.json 的 env 段补(Claude Code 自己的网关配置)。"""
    env = dict(os.environ)
    settings_file = settings_path or Path.home() / ".claude" / "settings.json"
    if not (env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")) or not env.get("ANTHROPIC_BASE_URL"):
        try:
            for key, value in (json.loads(settings_file.read_text(encoding="utf-8")).get("env") or {}).items():
                env.setdefault(str(key), str(value))
        except (OSError, ValueError, AttributeError):
            pass  # 没有 settings.json 就按环境变量算;缺配置由调用方报错
    base = (env.get("ANTHROPIC_BASE_URL") or "").strip().rstrip("/") or None
    token = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or ""
    model = env.get("BILISUB_ALIGN_API_MODEL") or env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL") or "glm-5.4"
    return base, token or None, _MODEL_SUFFIX_RE.sub("", model.strip())


def run_via_api(prompt: str, timeout: int = ALIGN_TIMEOUT_SECONDS) -> str:
    """直接 POST 到网关的 /v1/messages(Anthropic 兼容):返回正文文本;失败给可操作提示。"""
    base, token, model = load_api_config()
    if not base or not token:
        raise RuntimeError("未配置模型网关(ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN),不能走 HTTP 排版")
    payload: dict = {
        "model": model, "max_tokens": API_MAX_TOKENS,
        # 思考不能整个关掉:关了长集(184 块)必切错段数(2026-12-01 实测 5/5 失败);用 Anthropic 的 effort 参数把
        # 思考压到低档(与 CLI 的 --effort low 等价,同一集 184/184)。网关不认这个参数时退回"关思考"。
        "output_config": {"effort": "low"},
        "messages": [{"role": "user", "content": prompt}],
    }
    headers = {
        "Content-Type": "application/json", "anthropic-version": "2023-06-01",
        "Authorization": f"Bearer {token}",
    }

    def _post(body: dict) -> dict:
        request = Request(f"{base}/v1/messages", data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        for attempt in range(1, API_CONNECT_RETRIES + 1):
            try:
                _probe_host(base, API_CONNECT_TIMEOUT_SEC)
                with urlopen(request, timeout=timeout) as response:  # noqa: S310 - 地址来自本机配置
                    return json.loads(response.read().decode("utf-8"))
            except HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:200]
                raise _ApiHttpError(exc.code, detail) from exc
            except (URLError, OSError, TimeoutError) as exc:
                reason = getattr(exc, "reason", None) or exc
                if attempt >= API_CONNECT_RETRIES:
                    raise RuntimeError(f"模型网关连接失败(已重试 {attempt} 次):{reason}") from exc
                time.sleep(API_RETRY_SLEEP_SEC)
        raise AssertionError("unreachable")

    try:
        data = _post(payload)
    except _ApiHttpError as exc:
        if exc.code == 400 and "output_config" in exc.detail.lower():  # 网关不认 effort 参数 → 关掉思考重发
            payload.pop("output_config")
            payload["thinking"] = {"type": "disabled"}
            data = _post(payload)
        else:
            raise RuntimeError(f"模型网关返回 HTTP {exc.code}:{exc.detail}") from exc
    text = "".join(part.get("text", "") for part in data.get("content") or [] if part.get("type") == "text").strip()
    stop = data.get("stop_reason")
    if not text:
        raise RuntimeError(f"模型网关没有返回文本(stop_reason={stop})")
    if stop == "max_tokens":
        raise RuntimeError(f"模型输出被 max_tokens({API_MAX_TOKENS}) 截断")
    return text


class _ApiHttpError(Exception):
    def __init__(self, code: int, detail: str) -> None:
        super().__init__(f"HTTP {code}: {detail}")
        self.code, self.detail = code, detail
