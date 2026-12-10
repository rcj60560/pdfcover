"""B站字幕提取 → 中英时间轴对齐 → Markdown / Excel / SRT / MP3 朗读。"""
from __future__ import annotations

import sys
import os
import re
import json
import tempfile
import time
from datetime import datetime
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from io import BytesIO
from pathlib import Path
from threading import Lock, Thread
from uuid import uuid4

from flask import Flask, jsonify, render_template, request, send_file

import direct_generate
import subtitle_core as core
import tts_bridge
import alignment_agent
from extractor import ExtractedVideo, ExtractionError, extract_video
from xlsx_export import build_xlsx
import batch_core
import extractor

# 可注入点：测试用假实现替换，避免触网/加载模型。
TRANSCRIBE_PIPELINE = direct_generate.generate_rows_from_audio
TRANSLATE_ROWS = direct_generate.fill_missing_languages
TTS_SYNTHESIZE = tts_bridge.synthesize_chunks
RUN_ALIGN = alignment_agent.run_align  # 默认走干净的工作进程,见 alignment_agent.run_in_worker

WHISPER_INSTALL_HINT = (
    "缺少语音识别依赖，请先运行：python -m pip install -r tools/bilibili-subtitles/requirements-whisper.txt"
)


@dataclass
class TaskState:
    """后台任务（语音识别 / TTS）的进度与结果（仅内存）。"""

    phase: str = "idle"  # idle / running / done / error
    log: list[str] = field(default_factory=list)
    error: str = ""
    done: int = 0
    total: int = 0

    def public_dict(self) -> dict:
        return {
            "phase": self.phase,
            "log": self.log[-50:],
            "error": self.error,
            "done": self.done,
            "total": self.total,
        }


@dataclass
class Job:
    video: ExtractedVideo
    rows: list[core.BilingualRow] | None = None
    english_label: str = ""
    chinese_label: str = ""
    transcribe: TaskState = field(default_factory=TaskState)
    transcribe_thread: Thread | None = None
    translate: bool = True  # 语音识别后是否机器翻译；False = 仅拉英文，中文待词典对照
    raw_chinese: str = ""  # 词典精翻：右侧粘贴区保存的原始整段中文，等 Claude 排版
    tts: TaskState = field(default_factory=TaskState)
    tts_thread: Thread | None = None
    mp3_bytes: bytes | None = None


class JobStore:
    """本地临时内存缓存；不把 Cookie 或字幕落盘。"""

    def __init__(self, capacity: int = 12) -> None:
        self.capacity = capacity
        self._items: OrderedDict[str, Job] = OrderedDict()
        self._lock = Lock()

    def put(self, job: Job) -> str:
        key = uuid4().hex
        with self._lock:
            self._items[key] = job
            while len(self._items) > self.capacity:
                self._items.popitem(last=False)
        return key

    def get(self, key: str) -> Job | None:
        with self._lock:
            job = self._items.get(key)
            if job is not None:
                self._items.move_to_end(key)
            return job

    def latest(self, predicate) -> tuple[str, Job] | tuple[None, None]:
        """最近访问过且满足条件的任务（含 key），供 Claude 捞待排版材料。"""
        with self._lock:
            for key, job in reversed(self._items.items()):
                if predicate(job):
                    return key, job
        return None, None


app = Flask(__name__)
jobs = JobStore()
_transcribe_start_lock = Lock()
_tts_start_lock = Lock()
# 进程启动时刻：页面显示"服务启动于 HH:MM:SS"，用于确认是否真的重启过
_SERVER_STARTED_AT = datetime.now().strftime("%H:%M:%S")

# ---- 批量模式:批次注册表 / 批量job独立存放(不进 JobStore 的 LRU,防 216 集把自己挤掉) ----
BATCH_DIR = Path(__file__).resolve().parent / "outputs" / "batch"
BATCHES: dict[str, batch_core.Batch] = {}
BATCH_THREADS: dict[str, Thread] = {}
BATCH_JOBS: dict[str, Job] = {}
_BATCH_CANCELLED: set[str] = set()  # X删除的批次:队列线程见旗即停,持久化被守卫拦住
_batch_lock = Lock()

for _saved in batch_core.load_batches(BATCH_DIR):  # 启动即恢复(不自动跑,等用户点「恢复」)
    BATCHES[_saved.batch_id] = _saved


def _fetch_view_api(bvid: str) -> dict:
    """一次调用拿全部分P标题/时长。复用 _download_subtitle 的 普通→chrome131 指纹兜底链。"""
    url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
               "Referer": "https://www.bilibili.com/"}
    text = extractor._download_subtitle(url, headers)
    return json.loads(text)


def _tts_deps_missing() -> str | None:
    return tts_bridge.missing_tts_dependency()


def _run_tts(job: Job, lang: str, voice: str, rate: str) -> None:
    state = job.tts

    def say(message: str) -> None:
        state.log.append(str(message))
        if len(state.log) > 400:
            del state.log[:200]

    try:
        text = tts_bridge.rows_to_speech_text(job.rows or [], lang)
        if not text:
            raise RuntimeError("没有可朗读的字幕内容")
        say(f"[tts] 朗读文本 {len(text)} 字符，分片合成中（借用 text2mp3 的 edge-tts 核心）…")

        def progress(done: int, total: int) -> None:
            state.done, state.total = done, total
            say(f"      合成进度 {done}/{total}")

        with tempfile.TemporaryDirectory(prefix="bili-tts-") as temp:
            job.mp3_bytes = TTS_SYNTHESIZE(
                text, voice, rate, "+0Hz", work_dir=Path(temp), progress=progress)
        state.error = ""
        state.phase = "done"
    except Exception as exc:  # 后台线程兜底：失败原因进状态，供页面展示
        state.error = str(exc) or exc.__class__.__name__
        state.phase = "error"


def _whisper_deps_missing() -> str | None:
    """语音识别链路依赖检查；缺失时返回给用户的安装提示。"""
    try:
        import requests  # noqa: F401
        import bs4  # noqa: F401
        import faster_whisper  # noqa: F401
    except ImportError:
        return WHISPER_INSTALL_HINT
    return None


def derive_transcribe_stage(lines: list[str]) -> dict:
    """从管线日志标记推断当前步骤，供前端步骤条高亮。

    step：0 未知 / 1 下载音频 / 2 Whisper 转写 / 3 机器翻译；完成态由 phase 决定。
    """
    step = 0
    detail = ""
    for line in lines:
        if "[2/5]" in line:
            step = max(step, 1)
        elif "[3/5]" in line or "识别完成" in line:
            step = max(step, 2)
        elif "[4/5]" in line:
            step = max(step, 3)
        match = re.search(r"翻译进度 (\d+)/(\d+)", line)
        if match:
            detail = f"翻译 {match.group(1)}/{match.group(2)}"
    return {"step": step, "detail": detail}


def _run_transcribe(job: Job, url: str, browser: str, model_name: str, translate: bool = True) -> None:
    state = job.transcribe

    def say(message: str) -> None:
        state.log.append(str(message))
        if len(state.log) > 400:
            del state.log[:200]

    try:
        result = TRANSCRIBE_PIPELINE(url, browser, model_name, log=say)
    except Exception as exc:  # 后台线程兜底：失败原因进状态，供页面展示
        state.error = str(exc) or exc.__class__.__name__
        state.phase = "error"
        return

    # 转写已落盘；翻译失败时连同成功的部分译文一起保留。
    job.rows = result.rows
    if translate:
        try:
            rows, methods = TRANSLATE_ROWS(result.rows, log=say)
            chinese_missing = False
        except Exception as exc:
            rows, methods = result.rows, []
            if isinstance(exc, direct_generate.PartialTranslationError):
                rows, methods = exc.rows or rows, exc.methods
            chinese_missing = True
            say(f"      中文翻译失败：{exc}")
            say(f"      处理建议：{direct_generate.translation_failure_hint(exc)}")
            say("      已保留英文转写和成功译文；恢复后可点『重试翻译』补齐缺失部分")
    else:
        rows, methods = result.rows, []
        chinese_missing = False
        say("      已按选项跳过机器翻译：中文留空，待词典整段对照后回填")

    english_text, chinese_text = direct_generate.split_methods(result.methods + methods)
    job.rows = rows
    job.english_label = english_text or "语音识别"
    if not translate:
        job.chinese_label = "待词典对照"
    else:
        job.chinese_label = ((chinese_text + '；' if chinese_text else '') + "翻译失败（已有内容已保留）" if chinese_missing
                             else chinese_text or "机器翻译")
    state.error = ""
    state.phase = "done"


def _rows_missing_translation(rows: list[core.BilingualRow]) -> bool:
    return any(
        (row.english and not row.chinese) or (row.chinese and not row.english)
        for row in rows
    )


def _run_retranslate(job: Job) -> None:
    """对已转写结果补跑机器翻译；失败时保留现有内容，任务仍可下载。"""
    state = job.transcribe

    def say(message: str) -> None:
        state.log.append(str(message))
        if len(state.log) > 400:
            del state.log[:200]

    say("[4/5] 重试机器翻译：补齐缺失语言")
    try:
        rows, methods = TRANSLATE_ROWS(job.rows or [], log=say)
    except Exception as exc:
        if isinstance(exc, direct_generate.PartialTranslationError):
            job.rows = exc.rows or job.rows
            english_text, chinese_text = direct_generate.split_methods(exc.methods)
            if english_text:
                job.english_label = _merge_label(job.english_label, english_text)
            if chinese_text:
                job.chinese_label = _merge_label(job.chinese_label, chinese_text)
            _mark_missing_labels(job)
        say(f"      重试翻译失败：{exc}")
        say(f"      处理建议：{direct_generate.translation_failure_hint(exc)}")
        state.error = ""  # 已有结果仍可下载，不算任务失败
        state.phase = "done"
        return
    english_text, chinese_text = direct_generate.split_methods(methods)
    job.rows = rows
    if english_text:
        job.english_label = _merge_label(job.english_label, english_text)
    if chinese_text:
        job.chinese_label = _merge_label(job.chinese_label, chinese_text)
    state.error = ""
    state.phase = "done"


def _merge_label(previous: str, current: str) -> str:
    labels = [label for label in previous.split('；') if label and '翻译失败' not in label]
    return '；'.join(dict.fromkeys([*labels, *current.split('；')]))


def _mark_missing_labels(job: Job) -> None:
    rows = job.rows or []
    marker = '翻译失败（仍有缺失内容）'
    if any(row.english and not row.chinese for row in rows):
        job.chinese_label = _merge_label(job.chinese_label, marker)
    if any(row.chinese and not row.english for row in rows):
        job.english_label = _merge_label(job.english_label, marker)


def _video_public(video: ExtractedVideo) -> dict:
    return {
        "title": video.title,
        "source_url": video.source_url,
        "uploader": video.uploader,
        "duration": video.duration,
        "duration_text": core.format_timestamp(video.duration, milliseconds=False),
    }


def _build_batch_job(title: str, url: str, duration: float, result) -> Job:
    """批量集的 Job 组装:队列完成与重启后按缓存重建共用。"""
    job = Job(video=ExtractedVideo(
        title=title, source_url=url, uploader="",
        duration=float(duration), tracks=(), warnings=()))
    job.rows = result.rows
    english_text, _ = direct_generate.split_methods(result.methods)
    job.english_label = english_text or "语音识别"
    job.chinese_label = "待词典对照"
    job.transcribe.phase = "done"
    job.transcribe.total = len(result.rows)
    job.transcribe.done = len(result.rows)
    return job


def _rehydrate_batch_job(job_id: str) -> Job | None:
    """服务重启后批量job只剩指针:按转写缓存重建(命中即秒回)。

    2026-11-20 踩坑:批次文件里 done 项的 job_id 指向的 Job 只在内存,
    重启即 404,「去处理/排版」全断。缓存键=归一化URL,稳定可重放。
    """
    for batch in BATCHES.values():
        item = next((i for i in batch.items if i.job_id == job_id), None)
        if item is None or item.status != "done":
            continue
        url = f"{batch.source_url}?p={item.p}"
        try:
            result = TRANSCRIBE_PIPELINE(
                url, "none", "small.en",
                log=lambda m: print(f"[rehydrate p{item.p}] {m}", flush=True))
        except Exception as exc:  # noqa: BLE001 - 重建失败降级为原404口径
            print(f"[rehydrate p{item.p}] 失败: {exc}", flush=True)
            continue
        job = _build_batch_job(item.title, url, item.duration, result)
        with _batch_lock:
            BATCH_JOBS[job_id] = job
        return job
    return None


def _job_or_error(job_id: str) -> Job:
    job = jobs.get(job_id) or BATCH_JOBS.get(job_id)
    if job is None:
        job = _rehydrate_batch_job(job_id)  # 批量job重启后按缓存懒重建
    if job is None:
        raise LookupError("任务已过期，请重新读取字幕")
    return job


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify(ok=True, started_at=_SERVER_STARTED_AT,
                   translation_email_configured=bool(os.environ.get('MYMEMORY_EMAIL', '').strip()))


@app.post("/api/inspect")
def inspect_video():
    data = request.get_json(silent=True) or {}
    try:
        video = extract_video(str(data.get("url") or ""), str(data.get("browser") or "none"))
    except (ExtractionError, ValueError) as exc:
        return jsonify(ok=False, error=str(exc)), 400
    job_id = jobs.put(Job(video=video))
    return jsonify(
        ok=True,
        job_id=job_id,
        video=_video_public(video),
        tracks=[track.public_dict() for track in video.tracks],
        suggested=core.suggested_track_ids(video.tracks),
        warnings=list(video.warnings),
        can_transcribe=not video.tracks,
    )


@app.post("/api/generate")
def generate():
    data = request.get_json(silent=True) or {}
    try:
        job = _job_or_error(str(data.get("job_id") or ""))
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    by_id = {track.id: track for track in job.video.tracks}
    english_id = str(data.get("english_track") or "")
    chinese_id = str(data.get("chinese_track") or "")
    if english_id and english_id not in by_id:
        return jsonify(ok=False, error="英文字幕轨不存在，请重新读取"), 400
    if chinese_id and chinese_id not in by_id:
        return jsonify(ok=False, error="中文字幕轨不存在，请重新读取"), 400
    english = by_id.get(english_id)
    chinese = by_id.get(chinese_id)
    try:
        rows = core.build_bilingual_rows(english, chinese)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if not rows:
        return jsonify(ok=False, error="选择的字幕轨没有有效内容"), 400

    job.rows = rows
    job.english_label = english.label if english else ""
    job.chinese_label = chinese.label if chinese else ""
    has_english = any(row.english for row in rows)
    has_chinese = any(row.chinese for row in rows)
    notice = ""
    if not has_english:
        notice = "当前没有英文字幕轨，英文列将留空。"
    elif not has_chinese:
        notice = "当前没有中文字幕轨，中文列将留空。"
    return jsonify(
        ok=True,
        rows=[row.public_dict() for row in rows],
        count=len(rows),
        has_english=has_english,
        has_chinese=has_chinese,
        notice=notice,
    )


@app.post("/api/jobs/<job_id>/transcribe")
def start_transcribe(job_id: str):
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    missing = _whisper_deps_missing()
    if missing:
        return jsonify(ok=False, error=missing), 400
    data = request.get_json(silent=True) or {}
    browser = str(data.get("browser") or "none")
    model_name = str(data.get("model") or "small.en")
    translate = bool(data.get("translate", True))
    with _transcribe_start_lock:
        if job.transcribe.phase == "running":
            return jsonify(ok=False, error="识别任务正在进行中，请等待完成"), 409
        job.transcribe.phase = "running"
        job.transcribe.error = ""
        job.transcribe.log = []
        job.translate = translate
        thread = Thread(
            target=_run_transcribe,
            args=(job, job.video.source_url, browser, model_name, translate),
            daemon=True,
        )
        job.transcribe_thread = thread
        thread.start()
    return jsonify(ok=True)


@app.post("/api/jobs/<job_id>/retranslate")
def start_retranslate(job_id: str):
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    rows = job.rows or []
    if not rows:
        return jsonify(ok=False, error="请先完成语音识别，再重试翻译"), 400
    if not _rows_missing_translation(rows):
        return jsonify(ok=False, error="当前内容没有需要补翻的部分"), 400
    with _transcribe_start_lock:
        if job.transcribe.phase == "running":
            return jsonify(ok=False, error="任务正在进行中，请等待完成"), 409
        job.transcribe.phase = "running"
        job.transcribe.error = ""
        job.transcribe.log = []
        thread = Thread(target=_run_retranslate, args=(job,), daemon=True)
        job.transcribe_thread = thread
        thread.start()
    return jsonify(ok=True)


@app.get("/api/jobs/<job_id>/transcribe/status")
def transcribe_status(job_id: str):
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    payload = {"ok": True, **job.transcribe.public_dict()}
    stage = derive_transcribe_stage(job.transcribe.log)
    if job.transcribe.phase == "done":
        stage = {"step": 4, "detail": ""}
    payload["stage"] = stage
    if job.transcribe.phase == "done" and job.rows:
        rows = job.rows
        payload.update(
            rows=[row.public_dict() for row in rows],
            count=len(rows),
            has_english=any(row.english for row in rows),
            has_chinese=any(row.chinese for row in rows),
            translation_missing=_rows_missing_translation(rows),
            notice=("内容由语音识别与机器翻译生成，供学习对照，非作者原字幕。"
                    if job.translate else
                    "内容由语音识别生成；中文待词典整段对照后回填，非作者原字幕。"),
        )
    return jsonify(payload)


@app.get("/api/tts/voices")
def tts_voices():
    """语音列表来自 text2mp3 的 tts_core（单一数据源，两边下拉一致）。"""
    try:
        tts_core = tts_bridge.load_tts_core()
    except RuntimeError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, voices=[
        {"label": label, "id": voice_id} for label, voice_id in tts_core.VOICES.items()
    ])


@app.post("/api/jobs/<job_id>/tts")
def start_tts(job_id: str):
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    if not job.rows:
        return jsonify(ok=False, error="请先生成字幕，再转成音频"), 400
    data = request.get_json(silent=True) or {}
    lang = str(data.get("lang") or "english")
    if lang not in {"english", "chinese"}:
        return jsonify(ok=False, error=f"不支持的朗读语言：{lang}"), 400
    voice = str(data.get("voice") or tts_bridge.load_tts_core().DEFAULT_VOICE)
    try:
        valid_voices = tts_bridge.load_tts_core().VOICES.values()
    except RuntimeError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if voice not in valid_voices:
        return jsonify(ok=False, error=f"未知语音：{voice}"), 400
    missing = _tts_deps_missing()
    if missing:
        return jsonify(ok=False, error=missing), 400
    try:
        rate = tts_bridge.format_rate(int(data.get("rate") or 0))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="语速需要是 -50 到 100 的整数"), 400

    with _tts_start_lock:
        if job.tts.phase == "running":
            return jsonify(ok=False, error="合成任务正在进行中，请等待完成"), 409
        job.tts.phase = "running"
        job.tts.error = ""
        job.tts.log = []
        job.tts.done = 0
        job.tts.total = 0
        thread = Thread(target=_run_tts, args=(job, lang, voice, rate), daemon=True)
        job.tts_thread = thread
        thread.start()
    return jsonify(ok=True)


@app.get("/api/jobs/<job_id>/tts/status")
def tts_status(job_id: str):
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    return jsonify(ok=True, **job.tts.public_dict())


@app.get("/api/jobs/<job_id>/plain-text")
def plain_text(job_id: str):
    """词典精翻流程用：英文整段（空格拼接、无换行），复制给词典整段翻译。
    词典单次整段翻译有字符上限（欧路约 15000，含空格），超限时前端改用分段复制。"""
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return str(exc), 404
    if not job.rows:
        return jsonify(ok=False, error="请先生成预览"), 400
    english = " ".join(row.english for row in job.rows if row.english)
    return jsonify(
        english=english,
        segments=_split_english_segments(job.rows),
        chinese="".join(row.chinese for row in job.rows if row.chinese),
    )


DICT_SEGMENT_LIMIT = 12000  # 欧路整段翻译上限约 15000 字符（含空格），留余量按字幕块切


def _split_english_segments(rows, limit: int = DICT_SEGMENT_LIMIT) -> list[str]:
    """把空格拼接的英文按字幕块切成多段：每段不超 limit 字符，且段内保持不换行。
    只在块边界下刀，句子语义天然完整；单块超限（极罕见）自成一段不硬切。"""
    segments: list[str] = []
    current: list[str] = []
    size = 0
    for row in rows:
        text = (row.english or "").strip()
        if not text:
            continue
        cost = len(text) + (1 if current else 0)  # 空格拼接后的真实长度
        if current and size + cost > limit:
            segments.append(" ".join(current))
            current, size = [text], len(text)
        else:
            current.append(text)
            size += cost
    if current:
        segments.append(" ".join(current))
    return segments


@app.post("/api/jobs/<job_id>/import-chinese")
def import_chinese(job_id: str):
    """把 Claude 排版返回的对齐中文（块间空行分隔）回填到各字幕块。"""
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    rows = job.rows or []
    if not rows:
        return jsonify(ok=False, error="请先完成识别或生成，再导入对齐中文"), 400
    data = request.get_json(silent=True) or {}
    chunks = core.split_aligned_chinese(str(data.get("text") or ""))
    if len(chunks) != len(rows):
        return jsonify(ok=False, error=(
            f"段数不匹配：粘贴了 {len(chunks)} 段，当前字幕 {len(rows)} 条。"
            "请检查复制是否完整（首尾段最容易丢），修好后重新粘贴。")), 400
    job.rows = [replace(row, chinese=chunk) for row, chunk in zip(rows, chunks, strict=True)]
    job.chinese_label = "欧路词典对照"
    job.raw_chinese = ""  # 已消费:清掉待排版标记,让下一集浮出(2026-11-23 多集排队堵死教训)
    return jsonify(
        ok=True,
        rows=[row.public_dict() for row in job.rows],
        count=len(job.rows),
        notice="已导入词典对齐中文，下载 md / Excel 即为最终双语稿。",
    )


@app.post("/api/jobs/<job_id>/raw-chinese")
def save_raw_chinese(job_id: str):
    """右侧粘贴区：保存词典整段原始中文，等 Claude 排版回填。"""
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify(ok=False, error="粘贴内容为空，请先复制词典译文"), 400
    job.raw_chinese = text
    return jsonify(ok=True, saved_chars=len(text))


@app.get("/api/align/latest")
def align_latest():
    """Claude 捞最近一个待排版任务：英文块 + 词典原始中文（本地页面流程）。"""
    key, job = jobs.latest(lambda item: bool(item.raw_chinese.strip()))
    if key is None:
        # 批量job在独立字典不在LRU库里,补扫(否则批量集的兜底排版通道断裂)
        with _batch_lock:
            for k, j in reversed(list(BATCH_JOBS.items())):
                if j.raw_chinese.strip():
                    key, job = k, j
                    break
    if not key or job is None or not job.rows:
        return jsonify(ok=False, error="当前没有待排版的任务（需先保存词典中文）"), 404
    return jsonify(
        job_id=key,
        title=job.video.title,
        source_url=job.video.source_url,
        count=len(job.rows),
        rows=[row.public_dict() for row in job.rows],
        raw_chinese=job.raw_chinese,
    )


@app.get("/api/jobs/<job_id>/rows")
def job_rows(job_id: str):
    """「应用排版结果」刷新：取当前任务的最新双语行。"""
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return str(exc), 404
    if not job.rows:
        return jsonify(ok=False, error="请先生成预览"), 400
    return jsonify(rows=[row.public_dict() for row in job.rows], count=len(job.rows))


ALIGN_ATTEMPTS = max(1, int(os.environ.get("BILISUB_ALIGN_ATTEMPTS", "3") or 3))  # 段数不对/结尾截断自动重排的次数


@app.post("/api/jobs/<job_id>/auto-align")
def auto_align(job_id: str):
    """页面一键排版：无头 claude 切分 → 段数校验 → 回填，全程不离开页面。

    段数不等或最后一句被截断(2026-12-01 实测约三成概率,长集更甚)不立刻报错,自动重排,最多 ALIGN_ATTEMPTS 次。
    超过 ALIGN_SINGLE_MAX_ROWS 块的长集走分段排版(先定位切点,再逐段排,见 alignment_agent.align_in_segments)。
    """
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    rows = job.rows or []
    if not rows:
        return jsonify(ok=False, error="请先完成识别或生成，再一键排版"), 400
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify(ok=False, error="粘贴内容为空，请先复制词典译文"), 400
    job.raw_chinese = text  # 同时留底，CC 兜底通道（align/latest）可用
    if len(rows) > alignment_agent.ALIGN_SINGLE_MAX_ROWS:
        # 长集一次排不完(输出额度全被思考吃掉,2026-12-10 实测):分段定位切点、逐段排版
        try:
            chunks = alignment_agent.align_in_segments(rows, text, RUN_ALIGN, attempts=ALIGN_ATTEMPTS)
        except RuntimeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        job.rows = [replace(row, chinese=chunk) for row, chunk in zip(rows, chunks, strict=True)]
        job.chinese_label = "欧路词典对照"
        return jsonify(
            ok=True,
            rows=[row.public_dict() for row in job.rows],
            count=len(job.rows),
            notice="长集分段排版完成，「下载 Markdown」即为最终双语稿。",
        )
    prompt = alignment_agent.build_align_prompt(rows, text)
    problem = ""
    for attempt in range(ALIGN_ATTEMPTS):
        try:
            output = RUN_ALIGN(prompt)
        except RuntimeError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        chunks = core.split_aligned_chinese(output)
        problem = alignment_agent.validate_alignment(chunks, len(rows), text)
        if problem is None:
            job.rows = [replace(row, chinese=chunk) for row, chunk in zip(rows, chunks, strict=True)]
            job.chinese_label = "欧路词典对照"
            return jsonify(
                ok=True,
                rows=[row.public_dict() for row in job.rows],
                count=len(job.rows),
                notice="一键排版完成，「下载 Markdown」即为最终双语稿。",
            )
    return jsonify(ok=False, error=(
        f"{problem}（已自动重排 {ALIGN_ATTEMPTS} 次）。请再点一次排版；"
        "仍失败可改用「保存，交给 Claude 排版」走对话排版。")), 400


@app.get("/api/jobs/<job_id>/download/<kind>")
def download(job_id: str, kind: str):
    try:
        job = _job_or_error(job_id)
    except LookupError as exc:
        return str(exc), 404
    if not job.rows:
        return "请先生成预览", 400

    basename = core.sanitize_filename(job.video.title) + "-双语字幕"
    if kind == "md":
        content = core.render_markdown(
            job.video.title,
            job.video.source_url,
            job.rows,
            job.english_label,
            job.chinese_label,
        ).encode("utf-8")
        return send_file(
            BytesIO(content), mimetype="text/markdown; charset=utf-8",
            as_attachment=True, download_name=basename + ".md",
        )
    if kind == "xlsx":
        content = build_xlsx(job.video.title, job.video.source_url, job.rows)
        return send_file(
            BytesIO(content),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True, download_name=basename + ".xlsx",
        )
    if kind == "srt":
        content = core.render_srt(job.rows).encode("utf-8")
        return send_file(
            BytesIO(content), mimetype="application/x-subrip; charset=utf-8",
            as_attachment=True, download_name=basename + ".srt",
        )
    if kind == "mp3":
        if not job.mp3_bytes:
            return "请先合成音频", 400
        return send_file(
            BytesIO(job.mp3_bytes), mimetype="audio/mpeg",
            as_attachment=True, download_name=basename + "-朗读.mp3",
        )
    return "只支持 md / xlsx / srt / mp3", 404


def _batch_public(batch: batch_core.Batch) -> dict:
    done = sum(1 for i in batch.items if i.status == "done")
    failed = sum(1 for i in batch.items if i.status == "failed")
    thread = BATCH_THREADS.get(batch.batch_id)
    return {
        "batch_id": batch.batch_id, "title": batch.title, "state": batch.state,
        "total": len(batch.items), "done": done, "failed": failed,
        "resumable": batch.state == "running" and (thread is None or not thread.is_alive()),
        "created_at": batch.created_at,
    }


def _persist(batch: batch_core.Batch) -> None:
    if batch.batch_id in _BATCH_CANCELLED:
        return  # 已被X删除:不许把文件写回来
    with _batch_lock:
        batch_core.save_batch(batch, BATCH_DIR)


def _keep_awake(on: bool = True) -> None:
    """批量线程存活期间阻止系统自动睡眠(不点亮屏幕)。ES_CONTINUOUS 在调用线程存活期间有效,
    线程结束自动失效。2026-12-08/09 教训:电源计划"接通电源 5 分钟不动就进入待机",一夜之间批量
    被反复睡眠打断,86 分钟音频的转写 wall clock 走了 14 小时(真正在算的只有约 1 小时)。非 Windows 空操作。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x00000001 if on else 0))
    except Exception:
        pass


def _start_batch_thread(batch: batch_core.Batch) -> bool:
    with _batch_lock:
        thread = BATCH_THREADS.get(batch.batch_id)
        if thread is not None and thread.is_alive():
            return False  # 已有线程在跑,绝不双起

        def _say_dummy(message):  # 批量集内日志走服务控制台;阅读页日志区留空
            print(f"[batch {batch.batch_id}] {message}", flush=True)

        def _pipeline(url: str):
            return TRANSCRIBE_PIPELINE(url, "none", "small.en", log=_say_dummy,
                                       should_cancel=lambda: batch.batch_id in _BATCH_CANCELLED)

        def _job_factory(item, result):
            url = f"{batch.source_url}?p={item.p}"
            job = _build_batch_job(item.title, url, item.duration, result)
            with _batch_lock:
                key = uuid4().hex
                BATCH_JOBS[key] = job
            return key

        def _run_batch():
            _keep_awake()  # 批量跑着的时候别让电脑睡(线程结束自动解除)
            batch_core.run_batch(
                batch, pipeline=_pipeline, job_factory=_job_factory, sleep=time.sleep,
                on_persist=_persist, should_stop=lambda: batch.batch_id in _BATCH_CANCELLED)

        thread = Thread(target=_run_batch, daemon=True)
        BATCH_THREADS[batch.batch_id] = thread
    thread.start()
    return True


@app.post("/api/batch/list")  # 注意:与 GET /api/batch/list 同路径不同方法,Flask 各自注册
def batch_list_episodes():
    data = request.get_json(silent=True) or {}
    try:
        bvid = batch_core.extract_bvid(str(data.get("url") or ""))
        title, items = batch_core.parse_view_api(_fetch_view_api(bvid))
    except (ValueError, RuntimeError, OSError) as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, title=title, total=len(items),
                   items=[{"p": i.p, "title": i.title, "duration": i.duration} for i in items])


@app.get("/api/batch/list")
def batch_list_saved():
    return jsonify(ok=True, batches=[_batch_public(b) for b in BATCHES.values()])


@app.post("/api/batch/start")
def batch_start():
    data = request.get_json(silent=True) or {}
    ps = data.get("ps") or []
    if not isinstance(ps, list) or not ps or not all(isinstance(p, int) for p in ps):
        return jsonify(ok=False, error="请先勾选至少一集"), 400
    try:
        bvid = batch_core.extract_bvid(str(data.get("url") or ""))
        title, items = batch_core.parse_view_api(_fetch_view_api(bvid))
    except (ValueError, RuntimeError, OSError) as exc:
        return jsonify(ok=False, error=str(exc)), 400
    by_p = {i.p: i for i in items}
    missing = [p for p in ps if p not in by_p]
    if missing:
        return jsonify(ok=False, error=f"这些集数在合集里不存在:{','.join(map(str, missing))}"), 400
    batch = batch_core.Batch(
        batch_id=uuid4().hex, source_url=f"https://www.bilibili.com/video/{bvid}",
        title=title, interval_sec=max(10, min(600, int(data.get("interval") or 60))),
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    batch.items = [batch_core.BatchItem(p=p, title=by_p[p].title, duration=by_p[p].duration)
                   for p in sorted(set(ps))]
    BATCHES[batch.batch_id] = batch
    _persist(batch)
    _start_batch_thread(batch)
    return jsonify(ok=True, batch_id=batch.batch_id, total=len(batch.items))


def _batch_or_error(batch_id: str) -> batch_core.Batch:
    batch = BATCHES.get(batch_id)
    if batch is None:
        raise LookupError("批次不存在或已过期")
    return batch


@app.get("/api/batch/<batch_id>")
def batch_detail(batch_id: str):
    try:
        batch = _batch_or_error(batch_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    return jsonify(ok=True, batch=asdict_public(batch))


def asdict_public(batch: batch_core.Batch) -> dict:
    d = batch_core.batch_to_json(batch)
    return d


@app.post("/api/batch/<batch_id>/retry")
def batch_retry(batch_id: str):
    try:
        batch = _batch_or_error(batch_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    data = request.get_json(silent=True) or {}
    try:
        p = int(data.get("p"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="缺少集数 p"), 400
    item = next((i for i in batch.items if i.p == p), None)
    if item is None:
        return jsonify(ok=False, error=f"批次里没有第 {p} 集"), 400
    if item.status == "running":
        return jsonify(ok=False, error="这一集正在处理中"), 409
    item.status, item.error, item.attempts = "queued", "", 0
    _persist(batch)
    thread = BATCH_THREADS.get(batch_id)
    if batch.state == "finished":
        batch.state = "running"
        _persist(batch)
    if thread is None or not thread.is_alive():
        _start_batch_thread(batch)
    return jsonify(ok=True)


@app.post("/api/batch/<batch_id>/resume")
def batch_resume(batch_id: str):
    try:
        batch = _batch_or_error(batch_id)
    except LookupError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    if not any(i.status == "queued" for i in batch.items):
        return jsonify(ok=False, error="没有待处理的集数"), 400
    thread = BATCH_THREADS.get(batch_id)
    if thread is not None and thread.is_alive():
        return jsonify(ok=True)  # 已在跑,幂等
    _start_batch_thread(batch)
    return jsonify(ok=True)


@app.post("/api/batch/<batch_id>/delete")
def batch_delete(batch_id: str):
    """X删除:批次文件、内存登记、该批各集的转写缓存一并清掉(用户拍板的A语义)。

    队列线程不强杀——置取消旗,当前集跑完后在循环边界自行退出;_persist 的守卫
    保证已删批次不会被线程把文件写回来。
    """
    batch = BATCHES.get(batch_id)
    if batch is None:
        return jsonify(ok=False, error="批次不存在"), 404
    _BATCH_CANCELLED.add(batch_id)
    from translation_store import default_store
    store = default_store()
    for item in batch.items:  # 清转写缓存:键口径与 generate_rows_from_audio 完全一致
        url = core.normalize_bilibili_url(f"{batch.source_url}?p={item.p}")
        key = json.dumps([url, "small.en", direct_generate.DEFAULT_TRANSCRIBE_PROMPT],
                         ensure_ascii=False)
        try:
            store.delete("audio-transcript-v1", key)
        except (OSError, ValueError):
            pass  # 缓存清理尽力而为,不阻塞批次删除
    job_ids = [item.job_id for item in batch.items if item.job_id]
    with _batch_lock:
        for job_id in job_ids:
            BATCH_JOBS.pop(job_id, None)
        BATCHES.pop(batch_id, None)
        BATCH_THREADS.pop(batch_id, None)
    (BATCH_DIR / f"{batch_id}.json").unlink(missing_ok=True)
    return jsonify(ok=True)


def _shutdown_server() -> None:
    """延迟 0.5 秒退出整个进程：先让响应送达前端；后台线程均为 daemon，随之结束。"""
    def _exit() -> None:
        time.sleep(0.5)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)
    Thread(target=_exit, daemon=True).start()


@app.post("/api/shutdown")
def shutdown():
    """页面「停止服务」入口：本地单机工具，退出即彻底关闭（内存任务随之丢弃）。"""
    _shutdown_server()
    return jsonify(ok=True)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8600
    app.run(host="127.0.0.1", port=port, debug=False)
