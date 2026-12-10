"""B站双语字幕工具纯逻辑测试（不触网、不要求安装 yt-dlp）。"""
from __future__ import annotations

import copy
import json
import os
import sys
import types
import importlib.util
import subprocess
import threading
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest


@pytest.fixture(autouse=True)
def isolated_translation_cache(tmp_path, monkeypatch):
    monkeypatch.setenv('BILIBILI_CACHE_DIR', str(tmp_path / 'bilibili-cache'))

BASE = Path(__file__).parents[1] / "tools" / "bilibili-subtitles"
sys.path.insert(0, str(BASE))

import subtitle_core as core  # noqa: E402
from extractor import ExtractionError, collect_tracks, extract_video  # noqa: E402
from xlsx_export import build_xlsx  # noqa: E402
from direct_generate import (  # noqa: E402
    DEFAULT_TRANSCRIBE_PROMPT,
    apply_translations,
    fill_missing_languages,
    join_parts,
    merge_captions,
    split_for_limit,
    split_methods,
    transcribe_audio,
    translate_texts,
)


def cue(start, end, text):
    return core.Caption(start, end, text)


def test_normalize_bilibili_url_accepts_video_short_and_bv():
    assert core.normalize_bilibili_url("BV1xx411c7mD").endswith("/BV1xx411c7mD")
    assert core.normalize_bilibili_url("https://www.bilibili.com/video/BV1xx411c7mD?p=2").endswith("?p=2")
    assert core.normalize_bilibili_url("b23.tv/abc123") == "https://b23.tv/abc123"
    # BV号/av号简写直接带 ?p=N 选集
    assert core.normalize_bilibili_url("BV1gK4y1o7Ni?p=4") == "https://www.bilibili.com/video/BV1gK4y1o7Ni?p=4"


def test_normalize_bilibili_url_strips_junk_params_for_cache_stability():
    # 垃圾参数剥离:缓存键稳定性(同视频同p不同来源URL必须归一成同一键)
    junk = "https://www.bilibili.com/video/BV1gK4y1o7Ni/?spm_id_from=333.788.videopod.episodes&vd_source=abc&p=6"
    assert core.normalize_bilibili_url(junk) == "https://www.bilibili.com/video/BV1gK4y1o7Ni?p=6"
    assert core.normalize_bilibili_url("https://www.bilibili.com/video/BV1gK4y1o7Ni?p=7&foo=1") == "https://www.bilibili.com/video/BV1gK4y1o7Ni?p=7"
    assert core.normalize_bilibili_url("https://www.bilibili.com/video/BV1gK4y1o7Ni/?p=8") == "https://www.bilibili.com/video/BV1gK4y1o7Ni?p=8"
    assert core.normalize_bilibili_url("https://www.bilibili.com/video/BV1gK4y1o7Ni/") == "https://www.bilibili.com/video/BV1gK4y1o7Ni"
    # 短链保持原样(后续由 yt-dlp 解析)
    assert core.normalize_bilibili_url("https://b23.tv/abc123") == "https://b23.tv/abc123"


def test_split_english_segments_cuts_at_row_bounds_under_limit():
    import app as app_module
    from types import SimpleNamespace

    def row(text):
        return SimpleNamespace(english=text, chinese="")

    rows = [row("word " * 60) for _ in range(10)]  # 每块300字符
    segments = app_module._split_english_segments(rows, limit=1000)
    assert all(len(seg) <= 1000 for seg in segments)          # 每段不超限
    assert all("\n" not in seg for seg in segments)           # 段内不换行(词典整段翻译友好)
    assert " ".join(segments).startswith(rows[0].english.strip())  # 首块原样开头
    rebuilt = " ".join(row.english.strip() for row in rows)
    assert " ".join(segments) == rebuilt                       # 段间重组=整段,不丢不重
    assert len(segments) == 4                                  # 300*10=3000字符,1000/段→4段

    short = [row("hello"), row("world")]
    assert app_module._split_english_segments(short, limit=12000) == ["hello world"]  # 短文单段
    with pytest.raises(ValueError):
        core.normalize_bilibili_url("https://example.com/video/BV1xx411c7mD")
    with pytest.raises(ValueError):
        core.normalize_bilibili_url("https://www.bilibili.com/read/cv123")


def test_parse_srt_and_vtt_cleans_markup():
    payload = """WEBVTT

1
00:00:01.250 --> 00:00:03.500 align:start
<b>Hello</b> world!

2
00:03.500 --> 00:05.000
你好，世界！
"""
    captions = core.parse_srt_or_vtt(payload)
    assert captions == [
        cue(1.25, 3.5, "Hello world!"),
        cue(3.5, 5.0, "你好，世界！"),
    ]


def test_parse_bilibili_json():
    payload = '{"body":[{"from":0.4,"to":1.8,"content":"Hi &amp; welcome"}]}'
    assert core.parse_subtitle_payload(payload, "json") == [cue(0.4, 1.8, "Hi & welcome")]


def test_detect_and_split_bilingual_track():
    captions = [cue(0, 2, "Hello everyone!\n大家好！"), cue(2, 4, "How are you? | 你好吗？")]
    assert core.detect_language_family("zh-CN", captions) == "bilingual"
    en, zh = core.split_bilingual_track(captions)
    assert [c.text for c in en] == ["Hello everyone!", "How are you?"]
    assert [c.text for c in zh] == ["大家好！", "你好吗？"]


def test_align_merges_repeated_translation_covering_two_english_cues():
    english = [cue(0, 1.8, "First sentence."), cue(1.8, 3.8, "Second sentence.")]
    chinese = [cue(0, 3.8, "第一句和第二句。")]
    rows = core.align_captions(english, chinese)
    assert len(rows) == 1
    assert rows[0].english == "First sentence. Second sentence."
    assert rows[0].chinese == "第一句和第二句。"
    assert (rows[0].start, rows[0].end) == (0, 3.8)


def test_align_keeps_unmatched_and_single_language():
    rows = core.align_captions([cue(10, 12, "Hello")], [cue(1, 2, "片头")])
    assert [(r.english, r.chinese) for r in rows] == [("", "片头"), ("Hello", "")]
    assert core.align_captions([], [cue(1, 2, "只有中文")])[0].chinese == "只有中文"


def test_whisper_captions_merge_for_reading_and_translation_apply():
    merged = merge_captions([
        cue(0, 2, "This is"), cue(2.2, 4, "one sentence."), cue(8, 10, "New part."),
    ])
    assert merged == [cue(0, 4, "This is one sentence."), cue(8, 10, "New part.")]
    rows = core.align_captions(merged, [])
    translated = apply_translations(rows, [0, 1], ["这是一个句子。", "新的部分。"], "chinese")
    assert [row.chinese for row in translated] == ["这是一个句子。", "新的部分。"]


def _install_fake_whisper(monkeypatch):
    """注入假 faster_whisper：transcribe_audio 不加载真模型即可验证调用契约。"""
    import types

    calls = {}

    class FakeWhisperModel:
        def __init__(self, model_name, **kwargs):
            calls["model"] = model_name

        def transcribe(self, audio_path, **kwargs):
            calls["kwargs"] = kwargs
            segment = types.SimpleNamespace(start=0.0, end=2.4, text=" Hello there ")
            info = types.SimpleNamespace(language="en", language_probability=0.98)
            return [segment], info

    fake = types.ModuleType("faster_whisper")
    fake.WhisperModel = FakeWhisperModel
    monkeypatch.setitem(sys.modules, "faster_whisper", fake)
    import direct_generate
    monkeypatch.setattr(direct_generate, "_MODEL_CACHE", {})  # 模型按名缓存,测试间不串
    return calls


def test_transcribe_audio_sends_generic_prompt_and_logs_progress(monkeypatch, tmp_path):
    calls = _install_fake_whisper(monkeypatch)
    logs = []
    captions = transcribe_audio(tmp_path / "a.m4a", "small.en", log=logs.append)

    assert calls["model"] == "small.en"
    assert calls["kwargs"]["language"] == "en"
    assert calls["kwargs"]["initial_prompt"] == DEFAULT_TRANSCRIBE_PROMPT
    assert "Vocabulary" not in DEFAULT_TRANSCRIBE_PROMPT and "Unit" not in DEFAULT_TRANSCRIBE_PROMPT
    assert captions == [cue(0.0, 2.4, "Hello there")]
    assert any("识别完成" in line for line in logs)


def test_transcribe_audio_reuses_loaded_model_between_calls(monkeypatch, tmp_path):
    """批量 24 集不该每集重载模型:同名模型第二次直接复用。"""
    _install_fake_whisper(monkeypatch)
    logs = []
    transcribe_audio(tmp_path / "a.m4a", "small.en", log=logs.append)
    transcribe_audio(tmp_path / "b.m4a", "small.en", log=logs.append)
    assert sum("加载 Whisper" in line for line in logs) == 1
    assert sum("复用已加载" in line for line in logs) == 1
    assert sum("识别完成" in line for line in logs) == 2


def test_transcribe_audio_accepts_custom_prompt(monkeypatch, tmp_path):
    calls = _install_fake_whisper(monkeypatch)
    transcribe_audio(tmp_path / "a.m4a", "base.en", initial_prompt="A physics lecture.")
    assert calls["kwargs"]["initial_prompt"] == "A physics lecture."


def _install_fake_ytdlp_download(monkeypatch, info, tmp_path, *, refuse_hosts=(), refusal="Recv failure"):
    """注入假 yt_dlp:extract_info(download=False) 回 info,process_ie_result 写出 source.m4a。

    refuse_hosts 里的主机会像死节点一样抛错(默认"连接被重置",refusal 可换成 404 之类)。
    返回 (seen, captured):seen = 每次 process_ie_result 的 (主机, 是否带指纹);captured = 最后一次的下载选项。
    """
    import types
    from urllib.parse import urlsplit

    import cdn_mirrors
    import extractor

    seen, captured = [], {}
    reachable = list(cdn_mirrors.MIRROR_HOSTS[:3])  # 探测结果可测:默认 ali / 08c / hw 可达

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            captured.clear()
            captured.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            assert download is False
            return copy.deepcopy(info)

        def process_ie_result(self, candidate, download):
            assert download is True
            formats = candidate.get("formats") or []
            host = urlsplit(formats[0]["url"]).hostname if formats else None
            seen.append((host, "impersonate" in self.options))
            if host in refuse_hosts:
                raise RuntimeError(f"ERROR: [download] Got error: {refusal}")
            (tmp_path / "source.m4a").write_bytes(b"audio-bytes")
            return candidate

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYoutubeDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    monkeypatch.setattr(extractor, "NETWORK_NEEDS_IMPERSONATION", False)
    monkeypatch.setattr(extractor, "chrome_impersonation", lambda: ("FAKE_TARGET", "chrome146"))
    monkeypatch.setattr(cdn_mirrors, "probe_reachable", lambda **kwargs: reachable)
    return seen, captured


DEAD_MIRROR = "upos-sz-mirrorcos.bilivideo.com"
SIGNED = "https://" + DEAD_MIRROR + "/upgcxcode/88/29/1-30216.m4s?e=ig8&deadline=1700000000"
AUDIO_INFO = {
    "title": "t",
    "formats": [
        {"id": "30216", "url": SIGNED, "http_headers": {"Referer": "https://www.bilibili.com/"}},
        {"id": "30280", "url": "https://upos-sz-estgcos.bilivideo.com/88/29/1-30280.m4s?e=ig8"},
    ],
}
VIDEO_URL = "https://www.bilibili.com/video/BV1pgtn6NENb"


def test_download_audio_prefers_lowest_bitrate_stream(monkeypatch, tmp_path):
    """转写只要音频：应选最低码率纯音频，兜底也不允许落到高清合成流。"""
    import direct_generate

    seen, captured = _install_fake_ytdlp_download(monkeypatch, {"title": "t"}, tmp_path)

    audio_path, info = direct_generate.download_audio(VIDEO_URL, tmp_path, "none")

    assert audio_path == tmp_path / "source.m4a" and info == {"title": "t"}
    assert seen == [(None, False)]  # 没有 CDN 地址就不折腾镜像、不带指纹
    segments = captured["format"].split("/")
    assert segments[0].startswith("worstaudio")  # 最低码率纯音频优先
    assert "bestaudio[acodec!=none]" in segments  # 无低码率时退而求其次
    assert all(segment != "best" for segment in segments[:-1])  # 中途不许直接选高清合成流


def test_download_audio_moves_to_reachable_mirror_when_assigned_host_is_dead(monkeypatch, tmp_path):
    """playurl 分到的镜像不通:签名地址换到探测可达的镜像再下(签名只认路径参数不认主机),并带指纹。"""
    import direct_generate

    seen, captured = _install_fake_ytdlp_download(monkeypatch, AUDIO_INFO, tmp_path, refuse_hosts={DEAD_MIRROR})

    audio_path, info = direct_generate.download_audio(VIDEO_URL, tmp_path, "none")

    assert audio_path.read_bytes() == b"audio-bytes" and info == AUDIO_INFO  # 返回的是未改写的 info
    assert seen == [("upos-sz-mirrorali.bilivideo.com", True)]  # 死主机不试,直接首个可达镜像
    assert "impersonate" in captured


def test_download_audio_keeps_assigned_host_when_it_is_reachable(monkeypatch, tmp_path):
    import cdn_mirrors
    import direct_generate

    seen, _ = _install_fake_ytdlp_download(monkeypatch, AUDIO_INFO, tmp_path)
    monkeypatch.setattr(cdn_mirrors, "probe_reachable",
                        lambda **kwargs: [DEAD_MIRROR, "upos-sz-mirrorali.bilivideo.com"])

    direct_generate.download_audio(VIDEO_URL, tmp_path, "none")

    assert seen == [(DEAD_MIRROR, False)]  # 原主机通就保持 B 站调度;网络没掐指纹就不带指纹


def test_download_audio_rotates_mirrors_until_one_works(monkeypatch, tmp_path):
    import direct_generate

    seen, _ = _install_fake_ytdlp_download(
        monkeypatch, AUDIO_INFO, tmp_path, refuse_hosts={DEAD_MIRROR, "upos-sz-mirrorali.bilivideo.com"})

    direct_generate.download_audio(VIDEO_URL, tmp_path, "none")

    assert [host for host, _ in seen] == ["upos-sz-mirrorali.bilivideo.com", "upos-sz-mirror08c.bilivideo.com"]
    assert all(flag for _, flag in seen)


def test_download_audio_gives_up_after_every_reachable_mirror_refused(monkeypatch, tmp_path):
    import cdn_mirrors
    import direct_generate

    seen, _ = _install_fake_ytdlp_download(monkeypatch, AUDIO_INFO, tmp_path,
                                           refuse_hosts=set(cdn_mirrors.MIRROR_HOSTS))
    with pytest.raises(RuntimeError, match="Recv failure"):
        direct_generate.download_audio(VIDEO_URL, tmp_path, "none")
    assert len(seen) == len(cdn_mirrors.MIRROR_HOSTS)  # 可达的先试,探测不到的垫背也各试一次


def test_download_audio_does_not_rotate_on_business_errors(monkeypatch, tmp_path):
    """404(签名过期之类)换镜像也没用:立刻上抛,不把所有镜像试一遍。"""
    import cdn_mirrors
    import direct_generate

    seen, _ = _install_fake_ytdlp_download(monkeypatch, AUDIO_INFO, tmp_path,
                                           refuse_hosts={DEAD_MIRROR}, refusal="HTTP Error 404: Not Found")
    monkeypatch.setattr(cdn_mirrors, "probe_reachable", lambda **kwargs: [DEAD_MIRROR])

    with pytest.raises(RuntimeError, match="404"):
        direct_generate.download_audio(VIDEO_URL, tmp_path, "none")
    assert len(seen) == 1


def test_download_audio_switches_to_impersonation_after_network_kill(monkeypatch, tmp_path):
    """裸连被掐(10053)→ 记住"本网络需要指纹",之后一开始就带指纹;带指纹撞上随机重置再多试。"""
    import types

    import cdn_mirrors
    import direct_generate
    import extractor

    monkeypatch.setattr(extractor, "NETWORK_NEEDS_IMPERSONATION", False)
    monkeypatch.setattr(extractor, "chrome_impersonation", lambda: ("FAKE_TARGET", "chrome146"))
    monkeypatch.setattr(extractor, "RETRY_SLEEP_SEC", 0)
    monkeypatch.setattr(cdn_mirrors, "probe_reachable", lambda **kwargs: [])
    attempts = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.impersonating = "impersonate" in options

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            attempts.append(self.impersonating)
            if len(attempts) < 3:  # 裸连被掐;第一次带指纹又撞上随机重置
                raise RuntimeError(
                    "Unable to download webpage: ('Connection aborted.', "
                    "ConnectionAbortedError(10053, '你的主机中的软件中止了一个已建立的连接。', None, 10053, None))")
            return {"title": "t"}

        def process_ie_result(self, candidate, download):
            (tmp_path / "source.m4a").write_bytes(b"audio-bytes")

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYoutubeDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)

    _, info = direct_generate.download_audio(VIDEO_URL, tmp_path, "none")

    assert info == {"title": "t"} and attempts == [False, True, True]
    assert extractor.NETWORK_NEEDS_IMPERSONATION is True


def test_download_audio_bypasses_system_proxy(monkeypatch, tmp_path):
    """B 站直连,不跟系统代理:抓包工具(Fiddler)开着时是系统代理,HTTPS 被它解密后
    curl_cffi 报 curl(60),整批下不动(2026-12-08/09 两次)。"""
    import direct_generate

    seen, captured = _install_fake_ytdlp_download(monkeypatch, AUDIO_INFO, tmp_path)

    direct_generate.download_audio(VIDEO_URL, tmp_path, "none")

    assert captured["proxy"] == ""


def _fake_ytdlp_no_formats_on_impersonation(attempts, captured, info, tmp_path):
    """指纹路径一律 No video formats found(2026-12-09 B 站实测),默认连接正常。"""
    class FakeYoutubeDL:
        def __init__(self, options):
            self.impersonating = "impersonate" in options
            captured.clear()
            captured.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            attempts.append(self.impersonating)
            if self.impersonating:
                raise RuntimeError("ERROR: [BiliBili] BV1x: No video formats found!")
            return copy.deepcopy(info)

        def process_ie_result(self, candidate, download):
            (tmp_path / "source.m4a").write_bytes(b"audio-bytes")

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYoutubeDL
    return fake


def test_download_audio_falls_back_from_impersonation_on_non_network_error(monkeypatch, tmp_path):
    """进程锁在指纹模式(早先一次 SSL 报错)、而指纹这条路取不到数据:退回默认连接,开关复位。"""
    import cdn_mirrors
    import direct_generate
    import extractor

    monkeypatch.setattr(extractor, "NETWORK_NEEDS_IMPERSONATION", True)
    monkeypatch.setattr(extractor, "chrome_impersonation", lambda: ("FAKE_TARGET", "chrome146"))
    monkeypatch.setattr(extractor, "RETRY_SLEEP_SEC", 0)
    monkeypatch.setattr(cdn_mirrors, "probe_reachable", lambda **kwargs: [])
    attempts, captured = [], {}
    monkeypatch.setitem(sys.modules, "yt_dlp",
                        _fake_ytdlp_no_formats_on_impersonation(attempts, captured, AUDIO_INFO, tmp_path))

    direct_generate.download_audio(VIDEO_URL, tmp_path, "none")

    assert attempts == [True, False]
    assert extractor.NETWORK_NEEDS_IMPERSONATION is False
    assert captured["proxy"] == ""


def test_extract_video_falls_back_from_impersonation_on_non_network_error(monkeypatch):
    """字幕提取同理:指纹路径 No video formats → 回默认连接;两条路都不跟系统代理。"""
    import extractor

    monkeypatch.setattr(extractor, "NETWORK_NEEDS_IMPERSONATION", True)
    monkeypatch.setattr(extractor, "chrome_impersonation", lambda: ("FAKE_TARGET", "chrome146"))
    monkeypatch.setattr(extractor, "RETRY_SLEEP_SEC", 0)
    attempts, captured = [], {}
    monkeypatch.setitem(sys.modules, "yt_dlp", _fake_ytdlp_no_formats_on_impersonation(
        attempts, captured, {"title": "t", "duration": 1.0}, None))

    video = extract_video(VIDEO_URL)

    assert attempts == [True, False] and video.title == "t"
    assert extractor.NETWORK_NEEDS_IMPERSONATION is False
    assert captured["proxy"] == "" and "impersonate" not in captured
    assert any("退回默认连接" in w for w in video.warnings)


def test_generate_rows_cancels_at_stage_boundary_when_batch_deleted(monkeypatch, tmp_path):
    """批次被 X 删除后,正在跑的这集在"转写前"自己退(线程杀不死),不再白转一小时(2026-12-09 两路并转)。"""
    import direct_generate

    state = {"cancelled": False, "transcribed": 0, "downloaded": 0}

    def fake_download(url, temp_dir, browser):
        state["downloaded"] += 1
        path = Path(temp_dir) / "source.m4a"
        path.write_bytes(b"audio-bytes")
        state["cancelled"] = True  # 下载期间用户把批次删了
        return path, {"title": "t"}

    def fake_transcribe(audio_path, model_name, log=None, **kwargs):
        state["transcribed"] += 1
        return []

    monkeypatch.setattr(direct_generate, "download_audio", fake_download)
    monkeypatch.setattr(direct_generate, "transcribe_audio", fake_transcribe)

    with pytest.raises(RuntimeError, match="批次已删除,转写前取消"):
        direct_generate.generate_rows_from_audio(VIDEO_URL, should_cancel=lambda: state["cancelled"])

    assert state == {"cancelled": True, "transcribed": 0, "downloaded": 1}
    # 开跑前就已删除:连下载都不做
    with pytest.raises(RuntimeError, match="批次已删除,下载前取消"):
        direct_generate.generate_rows_from_audio(VIDEO_URL, should_cancel=lambda: True)
    assert state["downloaded"] == 1


def _long_episode(count):
    """合成一集:第 i 块英文 "Sentence number i here."、中文 "第i句。"——逐块中文已知,用来验证分段排版能原样拼回。"""
    rows = [core.BilingualRow(float(i), float(i + 1), f"Sentence number {i + 1} here.", "") for i in range(count)]
    return rows, [f"第{i + 1}句。" for i in range(count)]


def _fake_runner_for(per_row):
    """假的排版器:从提示词里认出"这是切点定位还是第几段的排版",按已知的逐块中文作答;
    spans 记录每次排版调用覆盖的块范围(1 起,含首尾),供断言分段确实发生了。"""
    import re as _re

    def run(prompt, timeout=None):
        boundaries = [int(b) for b in _re.findall(r"边界块编号 (\d+)", prompt)]
        if boundaries:
            run.pending = list(zip([0, *boundaries], [*boundaries, len(per_row)]))
            return "\n".join(f"{b}|{per_row[b - 1]}" for b in boundaries)
        count = int(_re.search(r"共 (\d+) 个英文字幕块", prompt).group(1))
        first, last = run.pending.pop(0)  # 每段提示词里的块编号都从 [001] 起,只能按调用顺序认段
        assert last - first == count
        run.spans.append((first + 1, last))
        return "\n\n".join(per_row[first:last])

    run.spans = []
    run.pending = []
    return run


def test_align_in_segments_locates_cuts_then_aligns_each_piece():
    """长集分段排版:620 块 → 切点定位(1 次小请求)+ 每段 ≤250 块各排一次 → 拼回与逐块中文完全一致。"""
    import alignment_agent

    rows, per_row = _long_episode(620)
    run = _fake_runner_for(per_row)
    chunks = alignment_agent.align_in_segments(rows, "".join(per_row), run=run, attempts=2)

    assert chunks == per_row
    assert run.spans == [(1, 250), (251, 500), (501, 620)]  # 787 块那种一次排不完的长集,拆成三段
    # 定位器摘的是该块中文的末尾 → 切点正好落在句子边界上(句号归前一段)
    text = "".join(per_row)
    assert alignment_agent.find_cut_positions(
        text, {250: per_row[249], 500: per_row[499]}, [250, 500]) == [
        sum(len(x) for x in per_row[:250]), sum(len(x) for x in per_row[:500])]


def test_find_cut_positions_tolerates_punctuation_and_refuses_unknown_anchor():
    """锚文本比对忽略标点;整句找不到时退一步只用末尾 6 个有效字符;还找不到、或出现在上一个切点之前 → 报错。"""
    import alignment_agent

    text = "今天讲第一课。好，然后是第二课，对吧？最后第三课！"
    # 模型把锚文本的标点改了(「对吧。」):仍定位到"吧"之后,紧跟的问号归前一段 → 正好切在"最后"之前
    assert alignment_agent.find_cut_positions(text, {2: "第二课，对吧。"}, [2]) == [text.index("最后")]
    # 锚文本开头多了译文里没有的字:整句匹配不上,用末尾 6 个有效字符"第二课对吧"兜住
    assert alignment_agent.find_cut_positions(text, {2: "首先是第二课，对吧"}, [2]) == [text.index("最后")]
    with pytest.raises(ValueError, match="边界 2 的锚文本在译文里找不到"):
        alignment_agent.find_cut_positions(text, {2: "完全不存在的锚文本内容"}, [2])
    with pytest.raises(ValueError, match="找不到"):  # 第二个边界的锚只出现在第一个切点之前 → 顺序不对,不接受
        alignment_agent.find_cut_positions("一。二。三。四。", {1: "二", 3: "一"}, [1, 3])
    assert alignment_agent.parse_cut_anchors("250|这是今天的家庭作业\n[500]｜下一次见\n500：重复也算\n废话一行") == {
        250: "这是今天的家庭作业", 500: "重复也算"}


def test_align_in_segments_reports_unlocatable_cut_and_bad_segment():
    import alignment_agent

    rows, per_row = _long_episode(620)
    good = _fake_runner_for(per_row)

    def runner_with_bad_anchor(prompt, timeout=None):  # 定位器对两个边界给的锚都是译文里没有的话
        return "250|找不到的锚文本\n500|另一段不存在的锚" if "切点定位器" in prompt else good(prompt)

    with pytest.raises(RuntimeError, match="长集分段定位失败.*锚文本在译文里找不到.*已重试 2 次"):
        alignment_agent.align_in_segments(rows, "".join(per_row), run=runner_with_bad_anchor, attempts=2)
    assert good.spans == []  # 切点没定位成,一段都不该排

    import re as _re
    align_calls = []

    def runner_with_bad_second_segment(prompt, timeout=None):  # 第 251 块开头的那一段每次都少一块
        boundaries = [int(b) for b in _re.findall(r"边界块编号 (\d+)", prompt)]
        if boundaries:
            return "\n".join(f"{b}|{per_row[b - 1]}" for b in boundaries)
        count = int(_re.search(r"共 (\d+) 个英文字幕块", prompt).group(1))
        first = int(_re.search(r"第(\d+)句", prompt).group(1))  # 这一段译文从"第几句"开始
        align_calls.append(first)
        output = "\n\n".join(per_row[first - 1:first - 1 + count])
        return output.rsplit("\n\n", 1)[0] if first == 251 else output

    with pytest.raises(RuntimeError, match=r"第 2 段（第 251–500 块）排版失败.*模型返回 249 段.*已自动重排 2 次"):
        alignment_agent.align_in_segments(rows, "".join(per_row), run=runner_with_bad_second_segment, attempts=2)
    assert align_calls == [1, 251, 251]  # 第 1 段排 1 次;第 2 段重排 2 次仍少一块;第 3 段没轮到


def test_auto_align_segments_long_episodes(monkeypatch):
    """页面一键排版:超过单次上限的长集自动分段,结果照常回填到每一行。"""
    import alignment_agent

    web = _load_web()
    monkeypatch.setattr(web, "ALIGN_ATTEMPTS", 2)
    monkeypatch.setattr(alignment_agent, "ALIGN_SINGLE_MAX_ROWS", 3)
    monkeypatch.setattr(alignment_agent, "ALIGN_SEGMENT_ROWS", 2)
    rows, per_row = _long_episode(5)
    job = web.Job(video=_no_track_video())
    job.rows = rows
    job_id = web.jobs.put(job)
    run = _fake_runner_for(per_row)
    monkeypatch.setattr(web, "RUN_ALIGN", run)

    response = web.app.test_client().post(f"/api/jobs/{job_id}/auto-align", json={"text": "".join(per_row)})

    assert response.status_code == 200, response.get_json()
    assert response.get_json()["count"] == 5 and "长集分段排版完成" in response.get_json()["notice"]
    assert [row.chinese for row in web.jobs.get(job_id).rows] == per_row
    assert run.spans == [(1, 2), (3, 4), (5, 5)]


def test_run_align_fails_fast_on_gateway_429(monkeypatch):
    """网关 429(额度用完/限流):立刻把原因抛给页面,不再回退到命令行通道白等几分钟(2026-12-09 的"没动静")。"""
    import alignment_agent

    fallbacks = []

    def quota(prompt, timeout):
        raise RuntimeError("模型网关返回 HTTP 429:{\"error\":{\"message\":\"[1308][已达到 5 小时使用上限，18:28 后可继续使用。]\"}}")

    monkeypatch.setattr(alignment_agent, "run_via_api", quota)
    monkeypatch.setattr(alignment_agent, "run_in_worker", lambda prompt, timeout: fallbacks.append("worker"))
    monkeypatch.setattr(alignment_agent, "run_claude_align", lambda prompt, timeout: fallbacks.append("inline"))
    monkeypatch.delenv("BILISUB_ALIGN_MODE", raising=False)

    with pytest.raises(RuntimeError, match="HTTP 429.*18:28 后可继续使用"):
        alignment_agent.run_align("p")
    assert fallbacks == []


def test_download_audio_raises_last_network_error_after_max_attempts(monkeypatch, tmp_path):
    import types

    import cdn_mirrors
    import direct_generate
    import extractor

    monkeypatch.setattr(extractor, "NETWORK_NEEDS_IMPERSONATION", False)
    monkeypatch.setattr(extractor, "chrome_impersonation", lambda: ("FAKE_TARGET", "chrome146"))
    monkeypatch.setattr(extractor, "RETRY_SLEEP_SEC", 0)
    monkeypatch.setattr(cdn_mirrors, "probe_reachable", lambda **kwargs: [])
    attempts = []

    class FakeYoutubeDL:
        def __init__(self, options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            attempts.append(1)
            raise RuntimeError("ConnectionAbortedError(10053, None)")

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYoutubeDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)

    with pytest.raises(RuntimeError, match="10053"):
        direct_generate.download_audio(VIDEO_URL, tmp_path, "none")
    assert len(attempts) == extractor.NETWORK_ATTEMPTS


def test_cdn_mirrors_order_hosts_keeps_reachable_original_first():
    import cdn_mirrors

    ali, octc = "upos-sz-mirrorali.bilivideo.com", "upos-sz-mirror08c.bilivideo.com"
    dead = cdn_mirrors.order_hosts(SIGNED, [ali, octc])
    assert dead[:2] == [ali, octc] and dead[2] == DEAD_MIRROR  # 可达镜像先试;死主机不丢,排垫背
    assert dead[3:] == [h for h in cdn_mirrors.MIRROR_HOSTS if h not in (ali, octc, DEAD_MIRROR)]
    alive = cdn_mirrors.order_hosts(cdn_mirrors.with_host(SIGNED, octc), [ali, octc])
    assert alive[:2] == [octc, ali]  # 原主机通就排第一
    assert cdn_mirrors.order_hosts(SIGNED, []) == [DEAD_MIRROR] + [  # 探测不了:原主机优先,其余按表
        h for h in cdn_mirrors.MIRROR_HOSTS if h != DEAD_MIRROR]
    mcdn = "https://xy123.mcdn.bilivideo.cn:4483/a.m4s?e=1"
    assert cdn_mirrors.order_hosts(mcdn, [ali]) == ["xy123.mcdn.bilivideo.cn"]  # 非 upos 主机不碰
    assert cdn_mirrors.order_hosts(mcdn, []) == ["xy123.mcdn.bilivideo.cn"]


def test_cdn_mirrors_rewrite_swaps_only_upos_hosts():
    import cdn_mirrors

    info = {
        "url": SIGNED,
        "formats": [
            {"id": "30216", "url": SIGNED, "http_headers": {"Referer": "https://www.bilibili.com/"}},
            {"id": "hls", "fragment_base_url": "https://" + DEAD_MIRROR + "/c/seg-"},
            {"id": "mcdn", "url": "https://xy123.mcdn.bilivideo.cn:4483/a.m4s?e=1"},
        ],
    }
    out = cdn_mirrors.rewrite_formats(copy.deepcopy(info), "upos-sz-mirrorali.bilivideo.com")
    assert out["url"] == "https://upos-sz-mirrorali.bilivideo.com/upgcxcode/88/29/1-30216.m4s?e=ig8&deadline=1700000000"
    assert out["formats"][0]["url"] == out["url"]
    assert out["formats"][0]["http_headers"] == {"Referer": "https://www.bilibili.com/"}
    assert out["formats"][1]["fragment_base_url"] == "https://upos-sz-mirrorali.bilivideo.com/c/seg-"
    assert out["formats"][2]["url"] == "https://xy123.mcdn.bilivideo.cn:4483/a.m4s?e=1"  # mcdn 不是 upos 镜像
    assert info["formats"][0]["url"] == SIGNED  # 入参原件不动(deepcopy 由调用方做)


def test_cdn_mirrors_candidate_hosts_scan_formats():
    import cdn_mirrors

    assert cdn_mirrors.candidate_hosts(AUDIO_INFO, reachable=["upos-sz-mirrorali.bilivideo.com"])[:2] == [
        "upos-sz-mirrorali.bilivideo.com", DEAD_MIRROR]  # 可达的在前,原主机垫背
    assert cdn_mirrors.candidate_hosts({"formats": [{"url": "https://other.example/a.m4s"}]}, reachable=["x"]) == []
    assert cdn_mirrors.candidate_hosts({}, reachable=[]) == []
    assert cdn_mirrors.original_host(AUDIO_INFO) == DEAD_MIRROR


def test_cdn_mirrors_probe_reachable_caches_until_ttl():
    import cdn_mirrors

    calls = []

    def probe(host):
        calls.append(host)
        return "mirrorali" in host or "mirrorcos" in host

    clock = {"now": 1000.0}
    cdn_mirrors.reset_probe_cache()
    first = cdn_mirrors.probe_reachable(probe, now=lambda: clock["now"], sleep=lambda s: None)
    assert first == ["upos-sz-mirrorali.bilivideo.com", DEAD_MIRROR]
    assert calls == [h for h in cdn_mirrors.MIRROR_HOSTS for _ in range(1 if h in first else 2)]  # 不通的才探第二次
    calls.clear()
    clock["now"] += 5
    assert cdn_mirrors.probe_reachable(probe, now=lambda: clock["now"], sleep=lambda s: None) == first  # ttl 内不重探
    assert calls == []
    clock["now"] += cdn_mirrors.PROBE_TTL_SEC
    cdn_mirrors.probe_reachable(probe, now=lambda: clock["now"], sleep=lambda s: None)
    assert len(calls) == 6 + 4  # 过期重探:6 个镜像各一次 + 4 个不通的再探一次


def test_cdn_mirrors_probe_reachable_treats_probe_errors_as_unreachable():
    import cdn_mirrors

    cdn_mirrors.reset_probe_cache()
    reachable = cdn_mirrors.probe_reachable(lambda host: 1 / 0 if "cos" in host else True, sleep=lambda s: None)
    assert DEAD_MIRROR not in reachable and "upos-sz-mirrorali.bilivideo.com" in reachable


def test_cdn_mirrors_probe_retries_once_before_declaring_unreachable():
    """通的镜像也会被随机重置:首探失败隔一下再探一次,两次都败才算不通。"""
    import cdn_mirrors

    cdn_mirrors.reset_probe_cache()
    calls, sleeps = [], []

    def probe(host):
        calls.append(host)
        return not (host == "upos-sz-mirrorali.bilivideo.com" and calls.count(host) == 1)

    reachable = cdn_mirrors.probe_reachable(probe, sleep=sleeps.append)
    assert "upos-sz-mirrorali.bilivideo.com" in reachable
    assert calls.count("upos-sz-mirrorali.bilivideo.com") == 2 and calls.count(DEAD_MIRROR) == 1
    assert cdn_mirrors.PROBE_RETRY_SEC in sleeps and sleeps.count(cdn_mirrors.PROBE_GAP_SEC) == len(cdn_mirrors.MIRROR_HOSTS)


def test_chrome_impersonation_picks_newest_chrome_from_ytdlp_table(monkeypatch):
    """指纹版本不写死:取 yt-dlp 指纹表(已按最新桌面 Chrome 优先排序)的第一项;curl_cffi 缺席返回 (None, None)。"""
    import types

    import extractor
    from yt_dlp.networking.impersonate import ImpersonateTarget

    fake = types.ModuleType("yt_dlp.networking._curlcffi")
    fake.CurlCFFIRH = types.SimpleNamespace(_SUPPORTED_IMPERSONATE_TARGET_MAP={
        ImpersonateTarget("chrome", "146", "macos", "26"): "chrome146",
        ImpersonateTarget("chrome", "142", "macos", "26"): "chrome142",
        ImpersonateTarget("safari", "26.0", "macos", "26"): "safari260",
    })
    monkeypatch.setitem(sys.modules, "yt_dlp.networking._curlcffi", fake)
    monkeypatch.setattr(extractor, "_IMPERSONATION", {})
    target, curl_name = extractor.chrome_impersonation()
    assert (target.client, target.version, curl_name) == ("chrome", "146", "chrome146")

    monkeypatch.setattr(extractor, "_IMPERSONATION", {})
    monkeypatch.setitem(sys.modules, "yt_dlp.networking._curlcffi", None)  # None 在 sys.modules 里 = 导入即失败
    assert extractor.chrome_impersonation() == (None, None)


def test_fetch_as_chrome_retries_random_resets(monkeypatch):
    """掐指纹的网络对合法指纹也随机重置:应连试几次,并把最后的网络错误原样抛出。"""
    import extractor

    monkeypatch.setattr(extractor, "_IMPERSONATION", {})
    monkeypatch.setattr(extractor, "chrome_impersonation", lambda: ("FAKE_TARGET", "chrome146"))
    monkeypatch.setattr(extractor, "RETRY_SLEEP_SEC", 0)
    calls = []

    class FakeResponse:
        status_code = 200
        content = b"ok"
        encoding = "utf-8"

        def raise_for_status(self):
            pass

    def fake_get(url, headers, impersonate, timeout):
        calls.append(impersonate)
        if len(calls) < 3:
            raise RuntimeError("Failed to perform, curl: (35) Recv failure: Connection was reset")
        return FakeResponse()

    monkeypatch.setattr(extractor, "chrome_requests", types.SimpleNamespace(get=fake_get))
    assert extractor._fetch_as_chrome("https://api.bilibili.com/x", {"Referer": "https://www.bilibili.com/"}) == "ok"
    assert calls == ["chrome146"] * 3


def test_generate_rows_from_audio_downloads_transcribes_and_returns_rows(monkeypatch, tmp_path):
    import direct_generate

    logs = []
    fake_audio = tmp_path / "fake.m4a"
    fake_audio.write_bytes(b"audio-bytes")
    monkeypatch.setattr(direct_generate, "download_audio", lambda url, temp_dir, browser: (
        fake_audio,
        {"title": "English Video", "webpage_url": "https://www.bilibili.com/video/BV1pgtn6NENb"},
    ))
    monkeypatch.setattr(direct_generate, "transcribe_audio",
                        lambda audio_path, model_name, **kwargs: [cue(0, 2, "Hello world.")])

    result = direct_generate.generate_rows_from_audio(
        "https://www.bilibili.com/video/BV1pgtn6NENb", "none", "small.en", log=logs.append)

    assert result.title == "English Video"
    assert result.source_url.endswith("BV1pgtn6NENb")
    assert result.rows == [core.BilingualRow(0, 2, "Hello world.", "")]
    assert result.methods == ["English：faster-whisper small.en 机器识别"]
    assert any("下载" in line for line in logs)


def test_generate_cli_writes_outputs_via_audio_pipeline(monkeypatch, tmp_path):
    import direct_generate

    monkeypatch.setattr(direct_generate, "rows_from_native_tracks", lambda url, browser: None)
    fake_audio = tmp_path / "a.m4a"
    fake_audio.write_bytes(b"audio-bytes")
    monkeypatch.setattr(direct_generate, "download_audio", lambda url, temp_dir, browser: (
        fake_audio,
        {"title": "CLI 标题", "webpage_url": "https://www.bilibili.com/video/BV1pgtn6NENb"},
    ))
    monkeypatch.setattr(direct_generate, "transcribe_audio",
                        lambda audio_path, model_name, **kwargs: [cue(0, 2, "Hello there.")])
    monkeypatch.setattr(direct_generate, "fill_missing_languages", lambda rows, backends=None: (
        [core.BilingualRow(0, 2, "Hello there.", "你好。")], ["中文：Fake 机器翻译"],
    ))

    md_path, xlsx_path = direct_generate.generate("BV1pgtn6NENb", tmp_path)

    assert md_path.exists() and xlsx_path.exists()
    content = md_path.read_text(encoding="utf-8")
    assert "Hello there." in content and "你好。" in content
    assert "faster-whisper" in content and "Fake" in content


def test_generate_without_translate_skips_backends_and_marks_pending(monkeypatch, tmp_path):
    """--no-translate（词典精翻流程）：不碰机器翻译后端，md 标注中文待词典对照。"""
    import direct_generate

    monkeypatch.setattr(direct_generate, "rows_from_native_tracks", lambda url, browser: None)
    fake_audio = tmp_path / "a.m4a"
    fake_audio.write_bytes(b"audio-bytes")
    monkeypatch.setattr(direct_generate, "download_audio", lambda url, temp_dir, browser: (
        fake_audio, {"title": "CLI 标题", "webpage_url": "https://www.bilibili.com/video/BV1pgtn6NENb"},
    ))
    monkeypatch.setattr(direct_generate, "transcribe_audio",
                        lambda audio_path, model_name, **kwargs: [cue(0, 2, "Hello there.")])

    def forbidden(rows, backends=None, log=None):
        raise AssertionError("translate=False 不应调用机器翻译后端")

    monkeypatch.setattr(direct_generate, "fill_missing_languages", forbidden)

    md_path, xlsx_path = direct_generate.generate("BV1pgtn6NENb", tmp_path, translate=False)

    content = md_path.read_text(encoding="utf-8")
    assert "**Hello there.**" in content
    assert "待词典对照" in content
    assert "机器翻译" not in content
    assert xlsx_path.exists()


def test_build_rows_from_same_bilingual_track():
    captions = (cue(0, 2, "Welcome home.\n欢迎回家。"),)
    track = core.SubtitleTrack("x", "zh-CN", "双语", "manual", "bilingual", captions)
    rows = core.build_bilingual_rows(track, track)
    assert rows == [core.BilingualRow(0, 2, "Welcome home.", "欢迎回家。")]


def test_split_for_limit_keeps_short_text_whole():
    assert split_for_limit("Short one.", 480) == ["Short one."]


def test_split_for_limit_chunks_long_text_at_sentence_bounds():
    text = "First sentence here. Second one follows! Third, short. "
    chunks = split_for_limit(text, 25)
    assert all(len(chunk) <= 25 for chunk in chunks)
    assert len(chunks) > 1
    assert "".join(chunks) == text


def test_split_for_limit_hard_splits_unsplittable_text():
    text = "很" * 1200
    chunks = split_for_limit(text, 480)
    assert all(len(chunk) <= 480 for chunk in chunks)
    assert "".join(chunks) == text


def test_join_parts_is_cjk_aware():
    assert join_parts(["Hello.", "World."]) == "Hello. World."
    assert join_parts(["你好。", "世界。"]) == "你好。世界。"


def test_translate_texts_reports_backend_failure_reason_via_log():
    """切换后端时要把真实异常原因送进日志回调，而不是只说"不可用"。"""
    import direct_generate

    lines: list[str] = []

    def broken(text: str) -> str:
        raise RuntimeError("HTTP 429 限流（测试）")

    backends = [("Fake", broken, 480), ("Backup", lambda text: "ok", 480)]
    values, label = direct_generate.translate_texts(
        ["hi"], "en", "zh-CN", backends=backends, retries=1, log=lines.append)

    assert values == ["ok"] and "Backup" in label
    assert any("Fake" in line and "429" in line for line in lines)


def test_translate_texts_failure_includes_last_backend_error():
    """全部后端失败时，最终报错要带上最后一个后端的真实原因。"""
    import direct_generate

    def broken(text: str) -> str:
        raise RuntimeError("MyMemory 额度告警：YOU USED ALL AVAILABLE FREE TRANSLATIONS")

    with pytest.raises(RuntimeError) as excinfo:
        direct_generate.translate_texts(["hi"], "en", "zh-CN",
                                         backends=[("Only", broken, 480)], retries=1)
    assert "额度告警" in str(excinfo.value)


def test_translation_failure_hint_maps_causes_to_actions():
    import direct_generate

    quota = direct_generate.translation_failure_hint(
        RuntimeError("MyMemory 额度告警：YOU USED ALL"))
    assert "MYMEMORY_EMAIL" in quota

    generic = direct_generate.translation_failure_hint(RuntimeError("连接超时"))
    assert "重试翻译" in generic and "HTTPS_PROXY" in generic


def test_translate_texts_paces_requests_under_rate_limit(monkeypatch):
    """逐条请求间加 0.3s 节流，稳低于 MyMemory 的 5 请求/秒限制。"""
    import direct_generate

    sleeps: list[float] = []
    monkeypatch.setattr(direct_generate.time, "sleep", lambda s: sleeps.append(s))

    values, _ = direct_generate.translate_texts(
        ["a", "b", "c"], "en", "zh-CN",
        backends=[("B", lambda text: "ok", 480)], retries=1)

    assert values == ["ok"] * 3
    assert sleeps.count(0.3) == 2  # 第一条前不等待，之后每条前节流


def test_translate_texts_paces_between_chunks_of_long_text(monkeypatch):
    import direct_generate

    sleeps: list[float] = []
    monkeypatch.setattr(direct_generate.time, "sleep", lambda s: sleeps.append(s))

    direct_generate.translate_texts(
        ["word " * 200], "en", "zh-CN",  # 超过 480 字符会分片
        backends=[("B", lambda text: "ok", 480)], retries=1)

    assert sleeps.count(0.3) >= 1  # 同一条字幕的分片之间也节流


def test_translate_retries_wait_longer_on_rate_limit(monkeypatch):
    """限流类错误用 10s/20s 长退避，而不是默认的 1.5s/3s。"""
    import direct_generate

    sleeps: list[float] = []
    monkeypatch.setattr(direct_generate.time, "sleep", lambda s: sleeps.append(s))
    attempts: list[str] = []

    def flaky(text: str) -> str:
        attempts.append(text)
        if len(attempts) < 3:
            raise RuntimeError("Server Error: You made too many requests to the server")
        return "ok"

    values, _ = direct_generate.translate_texts(
        ["hi"], "en", "zh-CN", backends=[("B", flaky, 480)], retries=3)

    assert values == ["ok"]
    assert 10.0 in sleeps and 20.0 in sleeps
    assert 1.5 not in sleeps and 3.0 not in sleeps


def test_translate_retries_keep_short_backoff_for_other_errors(monkeypatch):
    import direct_generate

    sleeps: list[float] = []
    monkeypatch.setattr(direct_generate.time, "sleep", lambda s: sleeps.append(s))
    attempts: list[str] = []

    def flaky(text: str) -> str:
        attempts.append(text)
        if len(attempts) < 3:
            raise RuntimeError("connection reset")
        return "ok"

    values, _ = direct_generate.translate_texts(
        ["hi"], "en", "zh-CN", backends=[("B", flaky, 480)], retries=3)

    assert values == ["ok"]
    assert 1.5 in sleeps and 3.0 in sleeps
    assert all(seconds < 10 for seconds in sleeps)


def test_translate_texts_falls_back_when_first_backend_unreachable():
    def broken(_text):
        raise RuntimeError("no network")

    def working(text):
        return f"译[{text}]"

    translations, label = translate_texts(
        ["a", "b"], "en", "zh-CN",
        backends=[("Google", broken, 4500), ("MyMemory", working, 480)],
        retries=1, retry_sleep=0,
    )
    assert translations == ["译[a]", "译[b]"]
    assert label == "MyMemory"


def test_translate_texts_switches_backend_mid_run():
    calls = {"flaky": 0}

    def flaky(_text):
        calls["flaky"] += 1
        if calls["flaky"] > 1:
            raise RuntimeError("died mid-run")
        return "一"

    def working(_text):
        return "二"

    translations, label = translate_texts(
        ["a", "b", "c"], "en", "zh-CN",
        backends=[("G", flaky, 100), ("M", working, 100)],
        retries=1, retry_sleep=0,
    )
    assert translations == ["一", "二", "二"]
    assert label == "G / M"


def test_translate_texts_chunks_texts_over_backend_limit():
    calls = []

    def working(text):
        calls.append(text)
        return "句。"

    # Distinct chunks exercise splitting; repeated chunks now intentionally hit cache.
    long_text = "".join(f"Sentence number {index} here. " for index in range(30))
    translations, _label = translate_texts(
        [long_text], "en", "zh-CN",
        backends=[("X", working, 100)],
        retries=1, retry_sleep=0,
    )
    assert len(calls) > 1 and all(len(call) <= 100 for call in calls)
    assert "".join(calls) == long_text
    assert translations == ["句。" * len(calls)]


def test_translate_texts_raises_when_all_backends_fail():
    def broken(_text):
        raise RuntimeError("down")

    with pytest.raises(RuntimeError, match="翻译后端"):
        translate_texts(
            ["a"], "en", "zh-CN",
            backends=[("G", broken, 100), ("M", broken, 100)],
            retries=1, retry_sleep=0,
        )


def test_fill_missing_languages_reports_backend_label():
    def working(text):
        return "你好。"

    rows = [core.BilingualRow(0, 2, "Hello.", "")]
    filled, methods = fill_missing_languages(rows, backends=[("MyMemory", working, 480)])
    assert filled[0].chinese == "你好。"
    assert methods and "MyMemory" in methods[0] and "机器翻译" in methods[0]


def test_fill_missing_languages_reports_progress_via_log():
    logs = []
    rows = [core.BilingualRow(0, 2, "Hello.", ""), core.BilingualRow(2, 4, "World.", "")]

    def working(_text):
        return "你好。"

    filled, _methods = fill_missing_languages(
        rows, backends=[("Fake", working, 480)], log=logs.append)

    assert [row.chinese for row in filled] == ["你好。", "你好。"]
    assert any("2/2" in line for line in logs)


def test_build_backends_skips_unreachable_google(monkeypatch):
    pytest.importorskip("requests")
    pytest.importorskip("bs4")
    import direct_generate

    monkeypatch.setattr(direct_generate, "_google_reachable", lambda timeout=3.0: False)
    backends = direct_generate._build_backends("en", "zh-CN", probe=True)
    assert [backend[0] for backend in backends] == ["MyMemory"]

    monkeypatch.setattr(direct_generate, "_google_reachable", lambda timeout=3.0: True)
    backends = direct_generate._build_backends("en", "zh-CN", probe=True)
    assert [backend[0] for backend in backends] == ["Google Translate", "MyMemory"]


def test_split_methods_separates_language_labels():
    methods = [
        "English：faster-whisper small.en 机器识别",
        "中文：MyMemory 机器翻译",
        "English：faster-whisper small.en 机器识别",  # 重复项应被去重
    ]
    assert split_methods(methods) == (
        "faster-whisper small.en 机器识别",
        "MyMemory 机器翻译",
    )
    assert split_methods([]) == ("", "")


def _install_fake_ytdlp(monkeypatch, info, warning=""):
    """注入假 yt_dlp：extract_video 不触网即可测各种 info/warning 组合。"""
    import types

    class FakeYoutubeDL:
        def __init__(self, options):
            self._logger = options.get("logger")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download):
            if warning:
                self._logger.warning(warning)
            return info

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYoutubeDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)


def test_extract_video_without_tracks_returns_video_for_transcription(monkeypatch):
    info = {
        "title": "English Talk",
        "webpage_url": "https://www.bilibili.com/video/BV1pgtn6NENb",
        "duration": 120,
        "subtitles": {},
        "automatic_captions": {},
    }
    _install_fake_ytdlp(monkeypatch, info)
    video = extract_video("BV1pgtn6NENb")
    assert video.tracks == ()
    assert video.title == "English Talk"
    assert any("语音识别" in warning or "Whisper" in warning for warning in video.warnings)


def test_extract_video_still_raises_when_login_required(monkeypatch):
    info = {"title": "t", "subtitles": {}, "automatic_captions": {}}
    _install_fake_ytdlp(monkeypatch, info, warning="Please login to view subtitles")
    with pytest.raises(ExtractionError, match="登录"):
        extract_video("BV1pgtn6NENb", "none")


def test_extract_video_returns_empty_tracks_when_logged_in(monkeypatch):
    info = {"title": "t", "subtitles": {}, "automatic_captions": {}}
    _install_fake_ytdlp(monkeypatch, info, warning="Please login to view subtitles")
    video = extract_video("BV1pgtn6NENb", "edge")
    assert video.tracks == ()


def test_friendly_error_maps_bilibili_412_to_retry_hint():
    from extractor import _friendly_error

    message = _friendly_error(RuntimeError("HTTP Error 412: Precondition Failed"), "none")
    assert "稍后再试" in message and "登录状态" in message


def test_collect_tracks_ignores_danmaku_and_deduplicates():
    srt = "1\n00:00:00,000 --> 00:00:01,000\nHello there\n"
    info = {
        "subtitles": {
            "danmaku": [{"data": "<i>xml</i>", "ext": "xml"}],
            "en-US": [{"data": srt, "ext": "srt"}],
        },
        "automatic_captions": {"en-US": [{"data": srt, "ext": "srt"}]},
    }
    tracks = collect_tracks(info)
    assert len(tracks) == 1
    assert tracks[0].family == "english" and tracks[0].captions[0].text == "Hello there"


def test_markdown_is_bilingual_subtitle_style():
    rows = [core.BilingualRow(1.2, 3.4, "Hello.", "你好。")]
    text = core.render_markdown("标题", "https://www.bilibili.com/video/BV1pgtn6NENb", rows, "English", "中文")
    assert text.startswith("# 标题\n")
    assert "`00:00:01 → 00:00:03`" in text
    assert "**Hello.**" in text and "你好。" in text


def test_render_srt_is_standard_bilingual_format():
    rows = [
        core.BilingualRow(1.2, 3.4, "Hello world.", "你好，世界"),
        core.BilingualRow(3.4, 5.0, "Second line.", ""),
    ]
    text = core.render_srt(rows)
    blocks = text.strip().split("\n\n")
    assert len(blocks) == 2
    assert blocks[0].splitlines() == [
        "1",
        "00:00:01,200 --> 00:00:03,400",
        "Hello world.",
        "你好，世界",
    ]
    assert blocks[1].splitlines() == [
        "2",
        "00:00:03,400 --> 00:00:05,000",
        "Second line.",
    ]
    assert text.endswith("\n")


def test_render_srt_pads_hours_and_holds_long_durations():
    rows = [core.BilingualRow(0, 3661.5, "Long video.", "长视频。")]
    lines = core.render_srt(rows).strip().splitlines()
    assert lines[1] == "00:00:00,000 --> 01:01:01,500"
    assert lines[2] == "Long video."


def test_xlsx_package_has_readable_sheet_freeze_filter_and_time_style():
    rows = [core.BilingualRow(1.25, 3.5, "Hello world", "你好，世界")]
    data = build_xlsx("视频标题", "https://www.bilibili.com/video/BV1pgtn6NENb", rows)
    with ZipFile(BytesIO(data)) as archive:
        assert archive.testzip() is None
        names = set(archive.namelist())
        assert {"xl/workbook.xml", "xl/styles.xml", "xl/worksheets/sheet1.xml"} <= names
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        assert sheet.find(".//m:pane", ns).attrib["ySplit"] == "3"
        assert sheet.find(".//m:autoFilter", ns).attrib["ref"] == "A3:E4"
        cells = {cell.attrib["r"]: cell for cell in sheet.findall(".//m:c", ns)}
        assert cells["B4"].attrib["s"] == "5"
        assert float(cells["B4"].find("m:v", ns).text) == pytest.approx(1.25 / 86400)


def test_xlsx_uses_shared_strings_and_theme_for_viewer_compatibility():
    rows = [core.BilingualRow(1.0, 2.5, "Hello world", "你好，世界")]
    data = build_xlsx("视频标题", "https://www.bilibili.com/video/BV1pgtn6NENb", rows)
    with ZipFile(BytesIO(data)) as archive:
        names = set(archive.namelist())
        assert "xl/sharedStrings.xml" in names
        assert "xl/theme/theme1.xml" in names
        content_types = archive.read("[Content_Types].xml").decode("utf-8")
        assert "spreadsheetml.sharedStrings+xml" in content_types
        assert "theme+xml" in content_types
        rels = archive.read("xl/_rels/workbook.xml.rels").decode("utf-8")
        assert "sharedStrings.xml" in rels and "theme1.xml" in rels
        sheet = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert 't="inlineStr"' not in sheet, "轻量查看器不支持 inlineStr，应全部走 sharedStrings"
        shared = archive.read("xl/sharedStrings.xml").decode("utf-8")
        for value in ("视频标题", "序号", "English", "Hello world", "你好，世界"):
            assert value in shared


def test_web_generate_and_download_endpoints():
    from extractor import ExtractedVideo

    spec = importlib.util.spec_from_file_location("bilibili_subtitles_web", BASE / "app.py")
    assert spec and spec.loader
    web = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = web
    spec.loader.exec_module(web)

    track = core.SubtitleTrack(
        "bilingual:1", "zh-CN", "中英双语", "manual", "bilingual",
        (cue(0, 2, "Hello there.\n你好。"),),
    )
    video = ExtractedVideo(
        "接口测试视频", "https://www.bilibili.com/video/BV1xx411c7mD",
        "tester", 2.0, (track,),
    )
    job_id = web.jobs.put(web.Job(video))
    client = web.app.test_client()

    generated = client.post("/api/generate", json={
        "job_id": job_id,
        "english_track": track.id,
        "chinese_track": track.id,
    })
    assert generated.status_code == 200
    body = generated.get_json()
    assert body["count"] == 1 and body["has_english"] and body["has_chinese"]

    markdown = client.get(f"/api/jobs/{job_id}/download/md")
    assert markdown.status_code == 200
    assert "Hello there." in markdown.get_data(as_text=True)
    workbook = client.get(f"/api/jobs/{job_id}/download/xlsx")
    assert workbook.status_code == 200
    with ZipFile(BytesIO(workbook.data)) as archive:
        assert archive.testzip() is None


def _load_web():
    spec = importlib.util.spec_from_file_location("bilibili_subtitles_web", BASE / "app.py")
    assert spec and spec.loader
    web = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = web
    spec.loader.exec_module(web)
    return web


def _no_track_video(title="无字幕英文视频"):
    from extractor import ExtractedVideo

    return ExtractedVideo(title, "https://www.bilibili.com/video/BV1pgtn6NENb", "tester", 10.0, ())


def test_rows_to_speech_text_picks_column_and_skips_empty():
    import tts_bridge

    rows = [
        core.BilingualRow(0, 2, "Hello there.", "你好。"),
        core.BilingualRow(2, 4, "", "只有中文"),
    ]
    assert tts_bridge.rows_to_speech_text(rows, "english") == "Hello there."
    assert tts_bridge.rows_to_speech_text(rows, "chinese") == "你好。 只有中文"
    assert tts_bridge.rows_to_speech_text([], "english") == ""
    with pytest.raises(ValueError):
        tts_bridge.rows_to_speech_text(rows, "japanese")


def test_missing_tts_dependency_reports_hint_when_core_absent(monkeypatch):
    import tts_bridge

    def broken():
        raise RuntimeError("缺模块")

    monkeypatch.setattr(tts_bridge, "load_tts_core", broken)
    assert tts_bridge.missing_tts_dependency() == "缺模块"
    assert tts_bridge.missing_tts_dependency() is not None


def test_missing_tts_dependency_none_when_available():
    import tts_bridge

    if tts_bridge.missing_tts_dependency() is None:
        return  # 依赖齐全
    pytest.skip("edge-tts 未安装，跳过可用分支")


def test_synthesize_chunks_splits_concatenates_and_reports_progress(tmp_path):
    import tts_bridge
    from direct_generate import split_for_limit

    synthesized = []

    async def fake_synth(text, voice, rate, pitch, mp3_path, translation=""):
        synthesized.append(text)
        mp3_path.write_bytes(f"[{text}]".encode("utf-8"))
        return mp3_path.with_suffix(".json")

    text = "Sentence one here. Sentence two follows! Third one? "
    progress_calls = []
    data = tts_bridge.synthesize_chunks(
        text, "en-US-AvaMultilingualNeural", "+0%", "+0Hz",
        limit=25, work_dir=tmp_path, synthesize=fake_synth,
        progress=lambda done, total: progress_calls.append((done, total)),
    )

    chunks = split_for_limit(text, 25)
    assert len(chunks) >= 2
    assert synthesized == chunks
    expected = "".join(f"[{chunk}]" for chunk in chunks).encode("utf-8")
    assert data == expected
    assert progress_calls == [(index, len(chunks)) for index in range(1, len(chunks) + 1)]
    # 临时分片不留在工作目录之外，工作目录内合成完只剩分片文件（由调用方清理）
    assert sorted(p.name for p in tmp_path.glob("part-*.mp3")) == [
        f"part-{index:03d}.mp3" for index in range(1, len(chunks) + 1)
    ]


def test_transcribe_job_lifecycle_and_srt_download(monkeypatch):
    from direct_generate import AudioPipelineResult

    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    monkeypatch.setattr(web, "_whisper_deps_missing", lambda: None)

    def fake_pipeline(url, browser, model_name, log=None):
        if log:
            log("[2/5] 下载临时音频（测试）")
        return AudioPipelineResult(
            title="无字幕英文视频",
            source_url="https://www.bilibili.com/video/BV1pgtn6NENb",
            rows=[core.BilingualRow(0, 2, "Hello there.", "")],
            methods=["English：faster-whisper small.en 机器识别"],
        )

    monkeypatch.setattr(web, "TRANSCRIBE_PIPELINE", fake_pipeline)
    monkeypatch.setattr(web, "TRANSLATE_ROWS", lambda rows, log=None: (
        [core.BilingualRow(0, 2, "Hello there.", "你好。")], ["中文：Fake 机器翻译"],
    ))

    client = web.app.test_client()
    started = client.post(f"/api/jobs/{job_id}/transcribe", json={"browser": "none"})
    assert started.status_code == 200 and started.get_json()["ok"]

    web.jobs.get(job_id).transcribe_thread.join(timeout=5)

    body = client.get(f"/api/jobs/{job_id}/transcribe/status").get_json()
    assert body["phase"] == "done" and body["error"] == ""
    assert body["count"] == 1 and body["has_english"] and body["has_chinese"]
    assert any("下载临时音频" in line for line in body["log"])
    assert body["stage"]["step"] == 4

    srt = client.get(f"/api/jobs/{job_id}/download/srt")
    assert srt.status_code == 200
    text = srt.get_data(as_text=True)
    assert "00:00:00,000 --> 00:00:02,000" in text
    assert "Hello there." in text and "你好。" in text

    markdown = client.get(f"/api/jobs/{job_id}/download/md")
    assert markdown.status_code == 200
    assert "faster-whisper" in markdown.get_data(as_text=True)


def test_transcribe_job_reports_pipeline_error(monkeypatch):
    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    monkeypatch.setattr(web, "_whisper_deps_missing", lambda: None)

    def broken(url, browser, model_name, log=None):
        raise RuntimeError("下载音频失败（测试）")

    monkeypatch.setattr(web, "TRANSCRIBE_PIPELINE", broken)
    client = web.app.test_client()
    assert client.post(f"/api/jobs/{job_id}/transcribe", json={}).status_code == 200
    web.jobs.get(job_id).transcribe_thread.join(timeout=5)

    body = client.get(f"/api/jobs/{job_id}/transcribe/status").get_json()
    assert body["phase"] == "error"
    assert "下载音频失败（测试）" in body["error"]


def test_transcribe_keeps_rows_when_translation_fails(monkeypatch):
    """翻译失败不应拖垮整个任务：保留英文转写结果，日志给出可操作提示。"""
    from direct_generate import AudioPipelineResult

    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    monkeypatch.setattr(web, "_whisper_deps_missing", lambda: None)
    monkeypatch.setattr(web, "TRANSCRIBE_PIPELINE", lambda url, browser, model_name, log=None: AudioPipelineResult(
        "t", "https://www.bilibili.com/video/BV1pgtn6NENb",
        [core.BilingualRow(0, 2, "Hello there.", "")],
        ["English：faster-whisper small.en 机器识别"],
    ))

    def broken_translation(rows, log=None):
        raise RuntimeError("所有翻译后端均失败：MyMemory 额度告警：YOU USED ALL")

    monkeypatch.setattr(web, "TRANSLATE_ROWS", broken_translation)

    client = web.app.test_client()
    assert client.post(f"/api/jobs/{job_id}/transcribe", json={}).status_code == 200
    web.jobs.get(job_id).transcribe_thread.join(timeout=5)

    body = client.get(f"/api/jobs/{job_id}/transcribe/status").get_json()
    assert body["phase"] == "done" and body["error"] == ""
    assert body["has_english"] is True and body["has_chinese"] is False
    assert any("翻译失败" in line for line in body["log"])
    assert any("MYMEMORY_EMAIL" in line for line in body["log"])
    assert "翻译失败" in web.jobs.get(job_id).chinese_label

    srt = client.get(f"/api/jobs/{job_id}/download/srt")
    assert srt.status_code == 200 and "Hello there." in srt.get_data(as_text=True)


def test_transcribe_without_translate_stays_english_only(monkeypatch):
    """translate=false：识别完成后直接出结果，不触发机器翻译，标注待词典对照。"""
    from direct_generate import AudioPipelineResult

    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    monkeypatch.setattr(web, "_whisper_deps_missing", lambda: None)
    monkeypatch.setattr(web, "TRANSCRIBE_PIPELINE", lambda url, browser, model_name, log=None: AudioPipelineResult(
        "t", "https://www.bilibili.com/video/BV1pgtn6NENb",
        [core.BilingualRow(0, 2, "Hello there.", "")],
        ["English：faster-whisper small.en 机器识别"],
    ))

    def forbidden(rows, log=None):
        raise AssertionError("translate=false 不应触发机器翻译")

    monkeypatch.setattr(web, "TRANSLATE_ROWS", forbidden)

    client = web.app.test_client()
    started = client.post(f"/api/jobs/{job_id}/transcribe",
                          json={"browser": "none", "translate": False})
    assert started.status_code == 200 and started.get_json()["ok"]
    web.jobs.get(job_id).transcribe_thread.join(timeout=5)

    body = client.get(f"/api/jobs/{job_id}/transcribe/status").get_json()
    assert body["phase"] == "done" and body["error"] == ""
    assert body["count"] == 1 and body["has_english"] and not body["has_chinese"]
    assert "机器翻译" not in body["notice"]
    assert "待词典对照" in web.jobs.get(job_id).chinese_label

    markdown = client.get(f"/api/jobs/{job_id}/download/md").get_data(as_text=True)
    assert "Hello there." in markdown and "待词典对照" in markdown


def test_split_aligned_chinese_joins_blank_line_chunks():
    """对齐中文粘贴格式：块间空行分隔，块内换行合并（中文不用空格）。"""
    text = "第一块可能包含\n内部换行。\n\n第二块。\n\n\n第三块。"
    assert core.split_aligned_chinese(text) == ["第一块可能包含内部换行。", "第二块。", "第三块。"]
    assert core.split_aligned_chinese("   \n  ") == []


def test_split_aligned_chinese_keeps_spaces_inside_english_phrases():
    """中英混排块:英文词间空格必须留着(词汇表、过渡词清单、英文例句全是这种块)。

    2026-11-30 踩坑:早先版把块内所有空白都抹掉,"on the other hand" 进来变成
    "ontheotherhand"、"Although the weather was bad" 变 "Althoughtheweatherwasbad",
    已上线各集里只要中文行带多词英文就全中招。
    """
    text = "比如 however、nevertheless、on the other hand。\n\n我不能出去玩。Although the weather was bad, she enjoyed the trip."
    assert core.split_aligned_chinese(text) == [
        "比如 however、nevertheless、on the other hand。",
        "我不能出去玩。Although the weather was bad, she enjoyed the trip.",
    ]


def test_split_aligned_chinese_repairs_hard_wrapped_english_but_not_chinese():
    """块内硬换行:断在两个英文单词之间补回空格;中文之间的空白照旧抹掉。"""
    text = "比如  on the other\nhand 这样的词。\n\n我不能出去\n在院子里玩。\n\n第三  块  多空格。"
    assert core.split_aligned_chinese(text) == [
        "比如 on the other hand 这样的词。",
        "我不能出去在院子里玩。",
        "第三块多空格。",
    ]


def _job_with_rows(web):
    job = web.Job(video=_no_track_video())
    job.rows = [
        core.BilingualRow(0, 2, "Hello there.", ""),
        core.BilingualRow(2, 4, "Bye now.", ""),
    ]
    job.english_label = "faster-whisper small.en 机器识别"
    job.chinese_label = "待词典对照"
    return job


def test_plain_text_endpoint_returns_unwrapped_english_join():
    """复制英文全文：空格拼接、无换行，丢给词典整段翻译用。"""
    web = _load_web()
    job_id = web.jobs.put(_job_with_rows(web))
    client = web.app.test_client()

    response = client.get(f"/api/jobs/{job_id}/plain-text")

    assert response.status_code == 200
    body = response.get_json()
    assert body["english"] == "Hello there. Bye now."
    assert "\n" not in body["english"]


def test_import_chinese_fills_rows_and_download_becomes_bilingual():
    """导入对齐中文：段数吻合则逐块回填，下载 md 变双语稿并改标注。"""
    web = _load_web()
    job_id = web.jobs.put(_job_with_rows(web))
    client = web.app.test_client()

    imported = client.post(f"/api/jobs/{job_id}/import-chinese",
                           json={"text": "你好呀。\n\n再见啦。"})
    assert imported.status_code == 200
    body = imported.get_json()
    assert body["ok"] and body["count"] == 2
    assert [row["chinese"] for row in body["rows"]] == ["你好呀。", "再见啦。"]

    markdown = client.get(f"/api/jobs/{job_id}/download/md")
    assert markdown.status_code == 200
    text = markdown.get_data(as_text=True)
    assert "Hello there." in text and "你好呀。" in text
    assert "欧路词典对照" in text and "待词典对照" not in text


def test_import_chinese_rejects_count_mismatch():
    """段数不匹配：400 并同时报出两边的数量，方便定位复制缺漏。"""
    web = _load_web()
    job_id = web.jobs.put(_job_with_rows(web))
    client = web.app.test_client()

    response = client.post(f"/api/jobs/{job_id}/import-chinese", json={"text": "只有一段。"})
    assert response.status_code == 400
    error = response.get_json()["error"]
    assert "1" in error and "2" in error


def test_raw_chinese_save_and_align_latest_material():
    """右侧粘贴区:保存词典原始中文;Claude 从 align/latest 取最近待排版任务。"""
    web = _load_web()
    job_id = web.jobs.put(_job_with_rows(web))
    client = web.app.test_client()

    saved = client.post(f"/api/jobs/{job_id}/raw-chinese", json={"text": "你好呀。再见啦。"})
    assert saved.status_code == 200 and saved.get_json()["ok"]

    material = client.get("/api/align/latest")
    assert material.status_code == 200
    body = material.get_json()
    assert body["job_id"] == job_id
    assert body["count"] == 2
    assert [row["english"] for row in body["rows"]] == ["Hello there.", "Bye now."]
    assert body["raw_chinese"] == "你好呀。再见啦。"


def test_align_latest_prefers_most_recent_and_skips_empty():
    """多个任务时取最近保存过原始中文的那个;没有待排版任务时 404。"""
    web = _load_web()
    client = web.app.test_client()

    empty = client.get("/api/align/latest")
    assert empty.status_code == 404

    first = web.jobs.put(_job_with_rows(web))
    client.post(f"/api/jobs/{first}/raw-chinese", json={"text": "第一份。"})

    second = web.jobs.put(_job_with_rows(web))
    client.post(f"/api/jobs/{second}/raw-chinese", json={"text": "第二份。"})

    body = client.get("/api/align/latest").get_json()
    assert body["job_id"] == second and body["raw_chinese"] == "第二份。"


def test_rows_endpoint_returns_current_state_for_refresh():
    """「应用排版结果」刷新:导入回填后,rows 端点能取到双语行。"""
    web = _load_web()
    job_id = web.jobs.put(_job_with_rows(web))
    client = web.app.test_client()

    before = client.get(f"/api/jobs/{job_id}/rows")
    assert before.status_code == 200
    assert before.get_json()["count"] == 2
    assert all(row["chinese"] == "" for row in before.get_json()["rows"])

    client.post(f"/api/jobs/{job_id}/import-chinese", json={"text": "你好呀。\n\n再见啦。"})
    after = client.get(f"/api/jobs/{job_id}/rows").get_json()
    assert [row["chinese"] for row in after["rows"]] == ["你好呀。", "再见啦。"]


def test_build_align_prompt_contains_blocks_and_rules():
    import alignment_agent

    rows = [
        core.BilingualRow(0, 2, "Hello there.", ""),
        core.BilingualRow(2, 4, "Bye now.", ""),
    ]
    prompt = alignment_agent.build_align_prompt(rows, "你好呀。再见啦。")
    assert "2 个" in prompt or "共 2" in prompt
    assert "Hello there." in prompt and "Bye now." in prompt
    assert "你好呀。再见啦。" in prompt
    assert "空一行" in prompt  # 输出格式规则必须在提示里
    assert "最后一句必须完整落在最后一段" in prompt and "不得截断" in prompt  # 2026-12-01 用户要求
    assert "不得合并成一段" in prompt


def test_build_command_pins_low_effort_so_headless_run_ignores_global_effort(monkeypatch):
    """无头排版显式 --effort low。

    全局 effortLevel(xhigh/max)会被无头会话原样继承:GLM 把 32k 输出预算全花在"逐块推演"上,
    Lesson B 这类长集正文还没开始就被 max_tokens 掐断(2026-11-28 008 集两次失败实录,
    成功的集也都在 26k~30k 思考 token 的悬崖边)。机械切分不需要 xhigh。
    """
    import alignment_agent

    monkeypatch.delenv("BILISUB_ALIGN_MODEL", raising=False)
    monkeypatch.delenv("BILISUB_ALIGN_EFFORT", raising=False)
    command = alignment_agent._build_command("claude")
    assert command == ["claude", "-p", "--output-format", "text", "--effort", "low", "--model", "haiku"]

    monkeypatch.setenv("BILISUB_ALIGN_EFFORT", "medium")
    command = alignment_agent._build_command("claude")
    assert command[command.index("--effort") + 1] == "medium"

    # 置空 = 不传 --effort,完全跟随本机全局配置
    monkeypatch.setenv("BILISUB_ALIGN_EFFORT", "")
    command = alignment_agent._build_command("claude")
    assert "--effort" not in command and command[-2:] == ["--model", "haiku"]


def test_build_command_wraps_cmd_shim(monkeypatch):
    import alignment_agent

    monkeypatch.delenv("BILISUB_ALIGN_MODEL", raising=False)
    monkeypatch.delenv("BILISUB_ALIGN_EFFORT", raising=False)
    command = alignment_agent._build_command(r"C:\npm\claude.CMD")
    assert command[:2] == ["cmd", "/c"] and command[2] == r"C:\npm\claude.CMD"
    assert "--effort" in command


def test_run_claude_align_model_less_retry_keeps_effort(monkeypatch):
    """快档模型别名不被网关认识 → 去掉 --model 裸跑重试时,--effort 必须还在。"""
    import alignment_agent

    calls = []

    def fake_run(command, prompt, timeout):
        calls.append(command)
        if "--model" in command:
            return subprocess.CompletedProcess(command, 1, "", "unknown model")
        return subprocess.CompletedProcess(command, 0, "你好呀。", "")

    monkeypatch.setattr(alignment_agent, "_run", fake_run)
    monkeypatch.setattr(alignment_agent.shutil, "which", lambda name: r"C:\npm\claude.CMD")
    monkeypatch.delenv("BILISUB_ALIGN_MODEL", raising=False)
    monkeypatch.delenv("BILISUB_ALIGN_EFFORT", raising=False)

    assert alignment_agent.run_claude_align("prompt") == "你好呀。"
    assert len(calls) == 2
    assert "--model" in calls[0] and "--model" not in calls[1]
    assert calls[1][calls[1].index("--effort") + 1] == "low"


def test_run_in_worker_spawns_clean_process_and_returns_output(monkeypatch):
    """排版在干净的工作进程里跑:提示词走 stdin,结果走 stdout,超时多给一段收尸时间。"""
    import alignment_agent

    seen = []

    def fake_run(command, prompt, timeout):
        seen.append((command, prompt, timeout))
        return subprocess.CompletedProcess(command, 0, "\n第一块\n\n第二块\n", "")

    monkeypatch.setattr(alignment_agent, "_run", fake_run)
    assert alignment_agent.run_in_worker("整段提示词", timeout=300) == "第一块\n\n第二块"
    (command, prompt, timeout), = seen
    assert command[0] == sys.executable and command[-2:] == [str(alignment_agent.WORKER_SCRIPT), "300"]
    assert prompt == "整段提示词" and timeout == 300 + alignment_agent.WORKER_GRACE_SEC


def test_run_in_worker_surfaces_worker_failure_and_timeout(monkeypatch):
    import alignment_agent

    monkeypatch.setattr(alignment_agent, "_run", lambda command, prompt, timeout: subprocess.CompletedProcess(
        command, 2, "", "claude 调用失败：退出码 0"))
    with pytest.raises(RuntimeError, match="退出码 0"):
        alignment_agent.run_in_worker("p")

    def hang(command, prompt, timeout):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(alignment_agent, "_run", hang)
    with pytest.raises(RuntimeError, match="排版超时"):
        alignment_agent.run_in_worker("p", timeout=5)


def test_run_align_prefers_http_then_falls_back_to_worker_and_inline(monkeypatch):
    """入口链:HTTP 直连 → claude 工作进程 → 进程内直调;BILISUB_ALIGN_MODE 可强制某一条。"""
    import alignment_agent

    calls = []
    monkeypatch.setattr(alignment_agent, "run_via_api", lambda prompt, timeout: calls.append("api") or "A")
    monkeypatch.setattr(alignment_agent, "run_in_worker", lambda prompt, timeout: calls.append("worker") or "W")
    monkeypatch.setattr(alignment_agent, "run_claude_align", lambda prompt, timeout: calls.append("inline") or "I")
    monkeypatch.delenv("BILISUB_ALIGN_MODE", raising=False)
    assert alignment_agent.run_align("p") == "A" and calls == ["api"]

    def api_down(prompt, timeout):
        calls.append("api")
        raise RuntimeError("模型网关返回 HTTP 502")

    def worker_down(prompt, timeout):
        calls.append("worker")
        raise RuntimeError("claude 调用失败：退出码 0")

    calls.clear()
    monkeypatch.setattr(alignment_agent, "run_via_api", api_down)
    assert alignment_agent.run_align("p") == "W" and calls == ["api", "worker"]
    calls.clear()
    monkeypatch.setattr(alignment_agent, "run_in_worker", worker_down)
    assert alignment_agent.run_align("p") == "I" and calls == ["api", "worker", "inline"]
    calls.clear()
    monkeypatch.setattr(alignment_agent, "run_claude_align", worker_down)
    with pytest.raises(RuntimeError, match="502.*退出码 0"):
        alignment_agent.run_align("p")

    calls.clear()
    monkeypatch.setenv("BILISUB_ALIGN_MODE", "cli")
    monkeypatch.setattr(alignment_agent, "run_in_worker", lambda prompt, timeout: calls.append("worker") or "W")
    assert alignment_agent.run_align("p") == "W" and calls == ["worker"]  # cli 模式:不碰 HTTP
    calls.clear()
    monkeypatch.setenv("BILISUB_ALIGN_MODE", "inline")
    monkeypatch.setattr(alignment_agent, "run_claude_align", lambda prompt, timeout: calls.append("inline") or "I")
    assert alignment_agent.run_align("p") == "I" and calls == ["inline"]


def _clear_anthropic_env(monkeypatch):
    for key in [k for k in os.environ if k.startswith("ANTHROPIC_") or k == "BILISUB_ALIGN_API_MODEL"]:
        monkeypatch.delenv(key, raising=False)


def test_load_api_config_reads_env_then_settings_json(monkeypatch, tmp_path):
    """网关配置:环境变量优先,缺的从 ~/.claude/settings.json 的 env 段补;模型名去掉 [1M] 后缀。"""
    import alignment_agent

    _clear_anthropic_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gw.example/api/")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "glm-5.4[1M]")
    assert alignment_agent.load_api_config(tmp_path / "none.json") == ("https://gw.example/api", "tok", "glm-5.4")

    for key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
        monkeypatch.delenv(key)
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://from-settings", "ANTHROPIC_AUTH_TOKEN": "st",
                                            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "m2"}}), encoding="utf-8")
    assert alignment_agent.load_api_config(settings) == ("https://from-settings", "st", "m2")
    assert alignment_agent.load_api_config(tmp_path / "missing.json") == (None, None, "glm-5.4")  # 都没有:base 为 None
    monkeypatch.setenv("BILISUB_ALIGN_API_MODEL", "override")
    assert alignment_agent.load_api_config(settings)[2] == "override"


class _FakeApiResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def test_run_via_api_posts_bearer_token_and_returns_text(monkeypatch):
    import alignment_agent

    captured = {}

    def fake_urlopen(request, timeout):
        captured.update(url=request.full_url, headers=dict(request.header_items()),
                        body=json.loads(request.data.decode("utf-8")), timeout=timeout)
        return _FakeApiResponse({"content": [{"type": "text", "text": "\n第一块\n\n第二块\n"}], "stop_reason": "end_turn"})

    monkeypatch.setattr(alignment_agent, "urlopen", fake_urlopen)
    monkeypatch.setattr(alignment_agent, "load_api_config", lambda: ("https://gw.example/api", "tok", "glm-5.4"))
    monkeypatch.setattr(alignment_agent, "_probe_host", lambda base, timeout: None)  # 测试不触网:跳过连通性探测
    assert alignment_agent.run_via_api("提示词", timeout=120) == "第一块\n\n第二块"
    assert captured["url"] == "https://gw.example/api/v1/messages"
    assert captured["headers"]["Authorization"] == "Bearer tok"
    assert captured["body"]["model"] == "glm-5.4" and captured["body"]["output_config"] == {"effort": "low"}
    assert "thinking" not in captured["body"]  # 思考整个关掉会让长集切错段数,只压低不关闭
    assert captured["body"]["messages"] == [{"role": "user", "content": "提示词"}]
    assert captured["timeout"] == 120


def test_run_via_api_falls_back_to_disabled_thinking_when_gateway_rejects_effort(monkeypatch):
    import alignment_agent

    bodies = []

    def fake_urlopen(request, timeout):
        body = json.loads(request.data.decode("utf-8"))
        bodies.append(body)
        if "output_config" in body:
            raise HTTPError(request.full_url, 400, "Bad Request", {}, BytesIO(b'{"error":"unknown field: output_config"}'))
        return _FakeApiResponse({"content": [{"type": "text", "text": "好"}], "stop_reason": "end_turn"})

    monkeypatch.setattr(alignment_agent, "urlopen", fake_urlopen)
    monkeypatch.setattr(alignment_agent, "load_api_config", lambda: ("https://gw.example/api", "tok", "glm-5.4"))
    monkeypatch.setattr(alignment_agent, "_probe_host", lambda base, timeout: None)  # 测试不触网:跳过连通性探测
    assert alignment_agent.run_via_api("p") == "好"
    assert len(bodies) == 2 and "output_config" not in bodies[1] and bodies[1]["thinking"] == {"type": "disabled"}


def test_run_via_api_surfaces_gateway_errors(monkeypatch):
    import alignment_agent

    monkeypatch.setattr(alignment_agent, "load_api_config", lambda: ("https://gw.example/api", "tok", "glm-5.4"))
    monkeypatch.setattr(alignment_agent, "_probe_host", lambda base, timeout: None)  # 测试不触网:跳过连通性探测
    monkeypatch.setattr(alignment_agent, "urlopen", lambda request, timeout: (_ for _ in ()).throw(
        HTTPError(request.full_url, 401, "Unauthorized", {}, BytesIO(b'{"error":"bad key"}'))))
    with pytest.raises(RuntimeError, match="HTTP 401.*bad key"):
        alignment_agent.run_via_api("p")

    monkeypatch.setattr(alignment_agent, "urlopen", lambda request, timeout: (_ for _ in ()).throw(URLError("refused")))
    with pytest.raises(RuntimeError, match="连接失败"):
        alignment_agent.run_via_api("p")

    monkeypatch.setattr(alignment_agent, "urlopen", lambda request, timeout: _FakeApiResponse(
        {"content": [{"type": "text", "text": "半截"}], "stop_reason": "max_tokens"}))
    with pytest.raises(RuntimeError, match="截断"):
        alignment_agent.run_via_api("p")

    monkeypatch.setattr(alignment_agent, "load_api_config", lambda: (None, None, "glm-5.4"))
    with pytest.raises(RuntimeError, match="未配置模型网关"):
        alignment_agent.run_via_api("p")


def test_urlopen_bypasses_system_proxy_unless_configured(monkeypatch):
    """默认不走系统代理:urllib 的默认 opener 会把启动时的代理设置缓存死,Clash 一关就全是 10061。"""
    import urllib.request

    import alignment_agent

    captured = {}

    class _Opener:
        def open(self, request, timeout):
            captured["timeout"] = timeout
            return "resp"

    def fake_build_opener(*handlers):
        captured["proxies"] = handlers[0].proxies
        return _Opener()

    dead_proxy = {"https": "http://127.0.0.1:7897", "http": "http://127.0.0.1:7897"}
    monkeypatch.setattr(urllib.request, "getproxies", lambda: dead_proxy)
    monkeypatch.setattr(alignment_agent, "build_opener", fake_build_opener)
    monkeypatch.delenv("BILISUB_ALIGN_PROXY", raising=False)
    request = alignment_agent.Request("https://gw.example/v1/messages", data=b"{}", method="POST")
    assert alignment_agent.urlopen(request, 30) == "resp"
    assert captured == {"proxies": {}, "timeout": 30}

    monkeypatch.setenv("BILISUB_ALIGN_PROXY", "http://127.0.0.1:7897")
    alignment_agent.urlopen(request, 5)
    assert captured["proxies"] == dead_proxy


def test_run_via_api_retries_when_gateway_connection_hangs(monkeypatch):
    """连接被拒/挂死自动重试,不把一次网络抖动直接报成排版失败。"""
    import alignment_agent

    probes = []
    calls = []

    def flaky_probe(base, timeout):
        probes.append(base)
        if len(probes) < 3:
            raise ConnectionRefusedError(10061, "由于目标计算机积极拒绝，无法连接。")

    monkeypatch.setattr(alignment_agent, "API_RETRY_SLEEP_SEC", 0)
    monkeypatch.setattr(alignment_agent, "_probe_host", flaky_probe)
    monkeypatch.setattr(alignment_agent, "load_api_config", lambda: ("https://gw.example/api", "tok", "glm-5.4"))
    monkeypatch.setattr(alignment_agent, "urlopen", lambda request, timeout: calls.append(request.full_url) or _FakeApiResponse(
        {"content": [{"type": "text", "text": "好"}], "stop_reason": "end_turn"}))
    assert alignment_agent.run_via_api("p") == "好"
    assert len(probes) == 3 and len(calls) == 1

    monkeypatch.setattr(alignment_agent, "_probe_host", lambda base, timeout: None)
    monkeypatch.setattr(alignment_agent, "urlopen", lambda request, timeout: (_ for _ in ()).throw(URLError("timed out")))
    with pytest.raises(RuntimeError, match="已重试 3 次"):
        alignment_agent.run_via_api("p")


def test_align_worker_reports_missing_claude_on_stderr():
    """工作进程独立可跑:找不到 claude 时 stderr 给原因、退出码 2(不触网,PATH 清空即可)。"""
    import alignment_agent

    env = {k: v for k, v in os.environ.items() if k.upper() != "PATH"}
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(alignment_agent.WORKER_SCRIPT), "5"], input="hi",
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=60,
    )
    assert result.returncode == 2 and "未找到 claude 命令" in result.stderr


def test_validate_alignment_flags_count_mismatch_and_truncated_ending():
    import alignment_agent

    raw = "你好呀。再见啦。明天见，同学们。"
    ok = ["你好呀。", "再见啦。", "明天见，同学们。"]
    assert alignment_agent.validate_alignment(ok, 3, raw) is None
    assert "模型返回 2 段，当前字幕 3 条" in alignment_agent.validate_alignment(ok[:2], 3, raw)
    # 最后一句被截断(模型把结尾丢了) → 必须抓住
    truncated = ["你好呀。", "再见啦。", "明天见"]
    problem = alignment_agent.validate_alignment(truncated, 3, raw)
    assert problem and "最后一句被截断" in problem and "明天见，同学们" in problem
    # 改错字/标点差异不算截断(规则允许修硬伤):结尾有效字符一致即可
    fixed = ["你好呀。", "再见啦！", "明天见，同学们。"]
    assert alignment_agent.validate_alignment(fixed, 3, raw) is None
    assert alignment_agent.validate_alignment(["只有一段"], 3, raw)  # 段数先报,不越界取 chunks[-1]


def test_auto_align_retries_until_count_and_ending_match(monkeypatch):
    """段数不对/结尾截断不立刻报错:自动重排,直到合格(最多 ALIGN_ATTEMPTS 次),失败再汇总原因。"""
    web = _load_web()
    monkeypatch.setattr(web, "ALIGN_ATTEMPTS", 3)
    job_id = web.jobs.put(_job_with_rows(web))
    outputs = iter(["你好呀。再见啦。", "你好呀。\n\n再见", "你好呀。\n\n再见啦。"])
    calls = []

    def flaky(prompt, timeout=None):
        calls.append(1)
        return next(outputs)

    monkeypatch.setattr(web, "RUN_ALIGN", flaky)
    response = web.app.test_client().post(f"/api/jobs/{job_id}/auto-align", json={"text": "你好呀。再见啦。"})
    assert response.status_code == 200 and response.get_json()["count"] == 2
    assert len(calls) == 3  # 第 1 次段数错、第 2 次结尾截断、第 3 次才合格
    assert [row.chinese for row in web.jobs.get(job_id).rows] == ["你好呀。", "再见啦。"]

    monkeypatch.setattr(web, "RUN_ALIGN", lambda prompt, timeout=None: "只有一段。")
    failed = web.app.test_client().post(f"/api/jobs/{job_id}/auto-align", json={"text": "你好呀。再见啦。"})
    assert failed.status_code == 400
    assert "已自动重排 3 次" in failed.get_json()["error"]
    assert [row.chinese for row in web.jobs.get(job_id).rows] == ["你好呀。", "再见啦。"]  # 失败不污染已有排版


def test_auto_align_runs_agent_and_fills_rows(monkeypatch):
    """页面一键排版:调本机 claude 无头切分,段数校验后回填,响应即渲染数据。"""
    web = _load_web()
    job_id = web.jobs.put(_job_with_rows(web))

    def fake_align(prompt, timeout=None):
        assert "Hello there." in prompt
        return "你好呀。\n\n再见啦。"

    monkeypatch.setattr(web, "RUN_ALIGN", fake_align)
    client = web.app.test_client()

    response = client.post(f"/api/jobs/{job_id}/auto-align", json={"text": "你好呀。再见啦。"})
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] and body["count"] == 2
    assert [row["chinese"] for row in body["rows"]] == ["你好呀。", "再见啦。"]
    # 原始中文同时落盘到任务上,CC 兜底通道(align/latest)仍可用
    assert web.jobs.get(job_id).raw_chinese == "你好呀。再见啦。"

    markdown = client.get(f"/api/jobs/{job_id}/download/md")
    assert "欧路词典对照" in markdown.get_data(as_text=True)


def test_auto_align_surfaces_count_mismatch_and_agent_error(monkeypatch):
    web = _load_web()
    job_id = web.jobs.put(_job_with_rows(web))
    client = web.app.test_client()

    monkeypatch.setattr(web, "ALIGN_ATTEMPTS", 2)
    attempts = []
    monkeypatch.setattr(web, "RUN_ALIGN", lambda prompt, timeout=None: attempts.append(1) or "只有一段。")
    mismatch = client.post(f"/api/jobs/{job_id}/auto-align", json={"text": "你好呀。再见啦。"})
    assert mismatch.status_code == 400 and len(attempts) == 2  # 自动重排到上限才报错
    assert "1" in mismatch.get_json()["error"] and "2" in mismatch.get_json()["error"]

    def broken(prompt, timeout=None):
        raise RuntimeError("claude 命令不可用，请确认已安装并在 PATH")

    monkeypatch.setattr(web, "RUN_ALIGN", broken)
    failed = client.post(f"/api/jobs/{job_id}/auto-align", json={"text": "你好呀。再见啦。"})
    assert failed.status_code == 400
    assert "claude" in failed.get_json()["error"]
    # 失败不污染任务:行内容保持原样
    assert web.jobs.get(job_id).chinese_label == "待词典对照"


def test_generate_cli_keeps_outputs_when_translation_fails(monkeypatch, tmp_path):
    import direct_generate

    monkeypatch.setattr(direct_generate, "rows_from_native_tracks", lambda url, browser: None)
    fake_audio = tmp_path / "a.m4a"
    fake_audio.write_bytes(b"audio-bytes")
    monkeypatch.setattr(direct_generate, "download_audio", lambda url, temp_dir, browser: (
        fake_audio, {"title": "CLI 标题", "webpage_url": "https://www.bilibili.com/video/BV1pgtn6NENb"},
    ))
    monkeypatch.setattr(direct_generate, "transcribe_audio",
                        lambda audio_path, model_name, **kwargs: [cue(0, 2, "Hello there.")])

    def broken(rows, backends=None, log=None):
        raise RuntimeError("所有翻译后端均失败：MyMemory 额度告警：YOU USED ALL")

    monkeypatch.setattr(direct_generate, "fill_missing_languages", broken)

    md_path, xlsx_path = direct_generate.generate("BV1pgtn6NENb", tmp_path)

    assert md_path.exists() and xlsx_path.exists()
    content = md_path.read_text(encoding="utf-8")
    assert "Hello there." in content
    assert "翻译失败" in content  # 生成说明里标注中文缺失原因


def test_transcribe_rejects_duplicate_start(monkeypatch):
    from direct_generate import AudioPipelineResult

    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    monkeypatch.setattr(web, "_whisper_deps_missing", lambda: None)
    monkeypatch.setattr(web, "TRANSLATE_ROWS", lambda rows, log=None: (list(rows), []))
    release = threading.Event()
    pipeline_started = threading.Event()

    def slow_pipeline(url, browser, model_name, log=None):
        pipeline_started.set()
        release.wait(5)
        return AudioPipelineResult(
            "t", "https://www.bilibili.com/video/BV1pgtn6NENb",
            [core.BilingualRow(0, 1, "Hi", "")], [],
        )

    monkeypatch.setattr(web, "TRANSCRIBE_PIPELINE", slow_pipeline)
    client = web.app.test_client()
    assert client.post(f"/api/jobs/{job_id}/transcribe", json={}).status_code == 200
    assert pipeline_started.wait(5)
    duplicate = client.post(f"/api/jobs/{job_id}/transcribe", json={})
    assert duplicate.status_code == 409
    release.set()
    web.jobs.get(job_id).transcribe_thread.join(timeout=5)


def test_transcribe_rejects_when_dependencies_missing(monkeypatch):
    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    monkeypatch.setattr(web, "_whisper_deps_missing", lambda: "缺少 faster-whisper（测试）")
    client = web.app.test_client()
    response = client.post(f"/api/jobs/{job_id}/transcribe", json={})
    assert response.status_code == 400
    assert "faster-whisper" in response.get_json()["error"]


def test_transcribe_unknown_job_returns_404():
    web = _load_web()
    client = web.app.test_client()
    assert client.post("/api/jobs/nope/transcribe", json={}).status_code == 404
    assert client.get("/api/jobs/nope/transcribe/status").status_code == 404


def test_retranslate_fills_missing_chinese_after_failure(monkeypatch):
    """翻译失败的任务：重试翻译成功后补齐中文，无需重跑 Whisper。"""
    web = _load_web()
    job = web.Job(video=_no_track_video())
    job.rows = [core.BilingualRow(0, 2, "Hello there.", "")]
    job.english_label = "语音识别"
    job.chinese_label = "翻译失败（已保留英文转写）"
    job.transcribe.phase = "done"
    job_id = web.jobs.put(job)

    monkeypatch.setattr(web, "TRANSLATE_ROWS", lambda rows, log=None: (
        [core.BilingualRow(0, 2, "Hello there.", "你好。")], ["中文：Fake 机器翻译"],
    ))

    client = web.app.test_client()
    assert client.post(f"/api/jobs/{job_id}/retranslate", json={}).status_code == 200
    web.jobs.get(job_id).transcribe_thread.join(timeout=5)

    body = client.get(f"/api/jobs/{job_id}/transcribe/status").get_json()
    assert body["phase"] == "done" and body["has_chinese"] is True
    assert "Fake" in web.jobs.get(job_id).chinese_label

    srt = client.get(f"/api/jobs/{job_id}/download/srt")
    assert "你好。" in srt.get_data(as_text=True)


def test_retranslate_failure_keeps_job_usable(monkeypatch):
    """重试翻译再失败：任务保持可下载，日志给出原因和建议。"""
    web = _load_web()
    job = web.Job(video=_no_track_video())
    job.rows = [core.BilingualRow(0, 2, "Hello there.", "")]
    job.chinese_label = "翻译失败（已保留英文转写）"
    job.transcribe.phase = "done"
    job_id = web.jobs.put(job)

    def broken(rows, log=None):
        raise RuntimeError("所有翻译后端均失败：MyMemory 额度告警（测试）")

    monkeypatch.setattr(web, "TRANSLATE_ROWS", broken)

    client = web.app.test_client()
    assert client.post(f"/api/jobs/{job_id}/retranslate", json={}).status_code == 200
    web.jobs.get(job_id).transcribe_thread.join(timeout=5)

    body = client.get(f"/api/jobs/{job_id}/transcribe/status").get_json()
    assert body["phase"] == "done" and body["has_chinese"] is False
    assert any("重试翻译失败" in line for line in body["log"])
    assert any("MYMEMORY_EMAIL" in line for line in body["log"])


def test_retranslate_rejects_invalid_states():
    web = _load_web()
    client = web.app.test_client()
    assert client.post("/api/jobs/nope/retranslate", json={}).status_code == 404

    empty_id = web.jobs.put(web.Job(video=_no_track_video()))
    response = client.post(f"/api/jobs/{empty_id}/retranslate", json={})
    assert response.status_code == 400 and "请先完成语音识别" in response.get_json()["error"]

    full = web.Job(video=_no_track_video())
    full.rows = [core.BilingualRow(0, 2, "Hi", "你好")]
    full.transcribe.phase = "done"
    full_id = web.jobs.put(full)
    response = client.post(f"/api/jobs/{full_id}/retranslate", json={})
    assert response.status_code == 400 and "没有需要补翻" in response.get_json()["error"]

    busy = web.Job(video=_no_track_video())
    busy.rows = [core.BilingualRow(0, 2, "Hi", "")]
    busy.transcribe.phase = "running"
    busy_id = web.jobs.put(busy)
    assert client.post(f"/api/jobs/{busy_id}/retranslate", json={}).status_code == 409


def test_shutdown_endpoint_exits_server(monkeypatch):
    """停止服务接口：确认收到请求即返回 ok，并触发进程退出（测试中替换为记录）。"""
    web = _load_web()
    calls = []
    monkeypatch.setattr(web, "_shutdown_server", lambda: calls.append(True))

    client = web.app.test_client()
    response = client.post("/api/shutdown", json={})

    assert response.status_code == 200 and response.get_json()["ok"] is True
    assert calls == [True]


def test_health_reports_server_start_time():
    """/api/health 带进程启动时间，页面用它显示"服务启动于 HH:MM:SS"验证重启。"""
    web = _load_web()
    client = web.app.test_client()

    body = client.get("/api/health").get_json()

    assert body["ok"] is True
    started = body["started_at"]
    assert isinstance(started, str) and len(started) == 8
    hours, minutes, seconds = started.split(":")
    assert 0 <= int(hours) <= 23 and 0 <= int(minutes) < 60 and 0 <= int(seconds) < 60


def test_inspect_returns_transcribable_video_without_tracks(monkeypatch):
    web = _load_web()
    monkeypatch.setattr(web, "extract_video", lambda url, browser: _no_track_video("纯英文口播"))
    client = web.app.test_client()
    response = client.post("/api/inspect", json={
        "url": "https://www.bilibili.com/video/BV1pgtn6NENb", "browser": "none",
    })
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] and body["tracks"] == []
    assert body["can_transcribe"] is True


def test_derive_transcribe_stage_steps_and_translation_detail():
    web = _load_web()
    assert web.derive_transcribe_stage(["[2/5] 下载临时音频（最终不会保留）"])["step"] == 1
    assert web.derive_transcribe_stage(["[3/5] 加载 Whisper small.en"])["step"] == 2
    stage = web.derive_transcribe_stage([
        "[2/5] 下载临时音频",
        "      识别完成：120 个片段 → 40 条阅读字幕",
        "[4/5] 翻译英文 → 中文：40 条",
        "      翻译进度 12/40",
    ])
    assert stage["step"] == 3
    assert stage["detail"] == "翻译 12/40"
    assert web.derive_transcribe_stage([]) == {"step": 0, "detail": ""}


def test_tts_job_lifecycle_and_mp3_download(monkeypatch):
    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video("TTS 视频")))
    web.jobs.get(job_id).rows = [core.BilingualRow(0, 2, "Hello there.", "你好。")]
    monkeypatch.setattr(web, "_tts_deps_missing", lambda: None)

    calls = {}

    def fake_synthesize(text, voice, rate, pitch, work_dir, progress=None):
        calls.update(text=text, voice=voice, rate=rate, pitch=pitch)
        if progress:
            progress(1, 2)
            progress(2, 2)
        return b"ID3-fake-mp3-bytes"

    monkeypatch.setattr(web, "TTS_SYNTHESIZE", fake_synthesize)

    client = web.app.test_client()
    started = client.post(f"/api/jobs/{job_id}/tts", json={
        "lang": "english", "voice": "en-US-AvaMultilingualNeural", "rate": -10,
    })
    assert started.status_code == 200 and started.get_json()["ok"]
    web.jobs.get(job_id).tts_thread.join(timeout=5)

    body = client.get(f"/api/jobs/{job_id}/tts/status").get_json()
    assert body["phase"] == "done" and body["error"] == ""
    assert body["done"] == 2 and body["total"] == 2
    assert calls["text"] == "Hello there."
    assert calls["rate"] == "-10%" and calls["pitch"] == "+0Hz"

    mp3 = client.get(f"/api/jobs/{job_id}/download/mp3")
    assert mp3.status_code == 200
    assert mp3.data == b"ID3-fake-mp3-bytes"
    assert mp3.mimetype == "audio/mpeg"
    assert ".mp3" in mp3.headers.get("Content-Disposition", "")


def test_tts_rejects_when_no_rows(monkeypatch):
    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    monkeypatch.setattr(web, "_tts_deps_missing", lambda: None)
    client = web.app.test_client()
    response = client.post(f"/api/jobs/{job_id}/tts", json={"lang": "english"})
    assert response.status_code == 400
    assert "字幕" in response.get_json()["error"]


def test_tts_rejects_invalid_language_and_voice(monkeypatch):
    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    web.jobs.get(job_id).rows = [core.BilingualRow(0, 2, "Hi", "你好")]
    monkeypatch.setattr(web, "_tts_deps_missing", lambda: None)
    client = web.app.test_client()
    bad_lang = client.post(f"/api/jobs/{job_id}/tts", json={"lang": "japanese"})
    assert bad_lang.status_code == 400
    bad_voice = client.post(f"/api/jobs/{job_id}/tts", json={"lang": "english", "voice": "voice-not-exist"})
    assert bad_voice.status_code == 400


def test_tts_rejects_when_dependencies_missing(monkeypatch):
    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    web.jobs.get(job_id).rows = [core.BilingualRow(0, 2, "Hi", "你好")]
    monkeypatch.setattr(web, "_tts_deps_missing", lambda: "缺少 edge-tts（测试）")
    client = web.app.test_client()
    response = client.post(f"/api/jobs/{job_id}/tts", json={"lang": "english"})
    assert response.status_code == 400
    assert "edge-tts" in response.get_json()["error"]


def test_tts_rejects_duplicate_start(monkeypatch):
    web = _load_web()
    job_id = web.jobs.put(web.Job(video=_no_track_video()))
    web.jobs.get(job_id).rows = [core.BilingualRow(0, 2, "Hi", "你好")]
    monkeypatch.setattr(web, "_tts_deps_missing", lambda: None)
    release = threading.Event()
    started = threading.Event()

    def slow_synthesize(text, voice, rate, pitch, work_dir, progress=None):
        started.set()
        release.wait(5)
        return b"mp3"

    monkeypatch.setattr(web, "TTS_SYNTHESIZE", slow_synthesize)
    client = web.app.test_client()
    assert client.post(f"/api/jobs/{job_id}/tts", json={"lang": "english"}).status_code == 200
    assert started.wait(5)
    assert client.post(f"/api/jobs/{job_id}/tts", json={"lang": "english"}).status_code == 409
    release.set()
    web.jobs.get(job_id).tts_thread.join(timeout=5)


def test_tts_unknown_job_returns_404():
    web = _load_web()
    client = web.app.test_client()
    assert client.post("/api/jobs/nope/tts", json={}).status_code == 404
    assert client.get("/api/jobs/nope/tts/status").status_code == 404


def test_tts_voices_endpoint_lists_text2mp3_voices():
    web = _load_web()
    client = web.app.test_client()
    response = client.get("/api/tts/voices")
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] and len(body["voices"]) >= 10
    assert any("Ava" in voice["id"] for voice in body["voices"])
    assert all(set(voice) == {"label", "id"} for voice in body["voices"])


def test_manifest_discovers_bilibili_subtitles():
    sys.path.insert(0, str(Path(__file__).parents[1]))
    from launcher.manifest import load_tools

    tools = {tool.slug: tool for tool in load_tools(Path(__file__).parents[1] / "tools")}
    tool = tools["bilibili-subtitles"]
    assert tool.name == "B站双语字幕"
    assert tool.port == 8600 and tool.status == "ready"
