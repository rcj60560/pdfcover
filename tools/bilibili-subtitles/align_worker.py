"""一键排版的工作进程:在没加载过 whisper 的干净 Python 进程里起 claude CLI。

2026-12-01 实录:服务进程跑过 faster-whisper(ctranslate2 / Intel OpenMP)之后,它再起的 claude 子进程
1 秒就退、退出码 0、无任何输出;同一份材料在新进程里 185 段照常排完。触发条件没坐实,所以干脆把
claude 调用挪到这个子进程里做——服务进程自己加载过什么都不再影响排版。

stdin 进整段提示词,stdout 出排版结果;失败/超时 stderr 给原因、退出码 2。
用法: python align_worker.py [超时秒数]
"""
from __future__ import annotations

import sys

import alignment_agent


def main() -> int:
    timeout = int(sys.argv[1]) if len(sys.argv) > 1 else alignment_agent.ALIGN_TIMEOUT_SECONDS
    prompt = sys.stdin.buffer.read().decode("utf-8")
    try:
        output = alignment_agent.run_claude_align(prompt, timeout=timeout)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    sys.stdout.buffer.write(output.encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
