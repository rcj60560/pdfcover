"""通过 yt-dlp 读取 B 站视频元数据与字幕；不下载视频/音频。"""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from typing import Any
from urllib.request import Request, urlopen

from subtitle_core import (
    SubtitleTrack,
    detect_language_family,
    language_label,
    normalize_bilibili_url,
    parse_subtitle_payload,
)

try:
    from curl_cffi import requests as chrome_requests  # 掐指纹的网络的解药;没装则相关兜底自动关闭
except ImportError:
    chrome_requests = None  # type: ignore[assignment]


class ExtractionError(RuntimeError):
    pass


@dataclass(frozen=True)
class ExtractedVideo:
    title: str
    source_url: str
    uploader: str
    duration: float
    tracks: tuple[SubtitleTrack, ...]
    warnings: tuple[str, ...] = ()


class _CaptureLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def debug(self, message: str) -> None:
        pass

    def info(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        if message:
            self.warnings.append(str(message))

    def error(self, message: str) -> None:
        if message:
            self.warnings.append(str(message))


def _first_video(info: dict[str, Any]) -> dict[str, Any]:
    entries = info.get("entries")
    if entries:
        return next((entry for entry in entries if isinstance(entry, dict)), info)
    return info


# ---- 指纹/重试(2026-12-01):掐指纹的网络对合法指纹也会随机重置,且"需要指纹"一旦发现就全程带着 ----
# 实测(HUAXI-GUEST):单请求间隔 1.5~4s 时重置率约 10~20%,连发 burst 时约 40%;yt-dlp 一次提取本身
# 就是 5 个请求的 burst,所以按"单次尝试约四成失败"估:5 次全败约 1%,再往上有批量层的 3 次重试兜底。
NETWORK_ATTEMPTS = 5
RETRY_SLEEP_SEC = 2.0         # 重试间隔拉长一点:紧接着连发只会把重置率推高
NETWORK_NEEDS_IMPERSONATION = False  # 本网络掐裸连指纹:首次被掐后置 True,后续请求一开始就带指纹
_IMPERSONATION: dict[str, Any] = {}  # chrome_impersonation() 的进程内缓存


def _download_subtitle(url: str, headers: dict[str, str] | None = None) -> str:
    if url.startswith("//"):
        url = "https:" + url
    request_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://www.bilibili.com/",
        **(headers or {}),
    }
    if not NETWORK_NEEDS_IMPERSONATION:
        try:
            request = Request(url, headers=request_headers)
            with urlopen(request, timeout=20) as response:  # noqa: S310 - URL 来自 yt-dlp 的字幕元数据
                raw = response.read()
                charset = response.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, errors="replace")
        except Exception as exc:
            # 部分网络(如某些手机热点)会掐非最新Chrome的TLS指纹;直连失败换Chrome指纹再试
            if not _connection_killed(str(exc)):
                raise
            note_network_blocked()
    return _fetch_as_chrome(url, request_headers)


def _fetch_as_chrome(url: str, headers: dict[str, str], attempts: int = NETWORK_ATTEMPTS) -> str:
    """模拟最新 Chrome 指纹请求;此类网络对合法指纹也会随机重置(2026-12-01 实测约三成),所以连试几次。"""
    _, curl_name = chrome_impersonation()
    if not curl_name:
        raise RuntimeError("当前网络要求浏览器TLS指纹，请先 pip install curl_cffi")
    last_error: Exception | None = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(RETRY_SLEEP_SEC)
        try:
            response = chrome_requests.get(url, headers=headers, impersonate=curl_name, timeout=20)
            response.raise_for_status()
            return response.content.decode(response.encoding or "utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001 - 只有非网络类错误(HTTP 4xx/5xx)才不值得重试
            last_error = exc
            if not _connection_killed(str(exc)):
                raise
    assert last_error is not None
    raise last_error


def _connection_killed(message: str) -> bool:
    """链路掐TLS指纹的特征:连接被本机中止/重置/SSL失败,而非B站返回的业务错误"""
    lower = message.lower()
    return any(
        key in lower
        for key in (
            "10053",
            "10054",
            "connection aborted",
            "connection was aborted",
            "recv failure",
            "connectionreset",
            "ssl",
            "timed out",
            "timeout",
        )
    )


def _apply_chrome_impersonate(options: dict[str, Any]) -> bool:
    """把 yt-dlp 选项切到最新 Chrome 指纹(依赖 curl_cffi);不可用时返回 False"""
    target, _ = chrome_impersonation()
    if target is None:
        return False
    options["impersonate"] = target
    return True


def note_network_blocked() -> None:
    global NETWORK_NEEDS_IMPERSONATION  # 进程级开关:同一网络下后续请求都省掉一次裸连尝试
    NETWORK_NEEDS_IMPERSONATION = True


def note_network_normal() -> None:
    """指纹路径拿到的是"非网络类"失败(如 No video formats found):问题不在线路而在指纹这条路,
    进程级开关复位、后续回到默认连接。2026-12-09:B 站对 curl_cffi 指纹一律取不到格式,而进程
    因早先一次 SSL 报错一直锁在指纹模式,整批全败。"""
    global NETWORK_NEEDS_IMPERSONATION
    NETWORK_NEEDS_IMPERSONATION = False


def chrome_impersonation() -> tuple[Any, str | None]:
    """(yt-dlp 的 ImpersonateTarget, curl_cffi 的 impersonate 名)。

    指纹版本不写死:yt-dlp 的 curl_cffi 指纹表已按"最新桌面 Chrome 优先"排好序,取第一个 chrome 项
    (2026-12 是 chrome146;此前写死的 chrome131 在 HUAXI-GUEST 网络已被一起掐掉)。
    没装 curl_cffi 返回 (None, None)。
    """
    if _IMPERSONATION:
        return _IMPERSONATION["target"], _IMPERSONATION["curl"]
    target: Any = None
    curl_name: str | None = None
    try:
        from yt_dlp.networking._curlcffi import CurlCFFIRH

        table = CurlCFFIRH._SUPPORTED_IMPERSONATE_TARGET_MAP  # noqa: SLF001 - yt-dlp 没有公开的等价查询
        target = next((item for item in table if item.client == "chrome"), None)
        raw = table.get(target) if target is not None else None
        curl_name = raw if isinstance(raw, str) else None  # curl_cffi<0.11 时表里是枚举,不认
    except Exception:  # noqa: BLE001 - yt-dlp 内部结构变了就当没有指纹模拟
        target = curl_name = None
    _IMPERSONATION.update(target=target, curl=curl_name)
    return target, curl_name


def _entry_payload(entry: dict[str, Any], headers: dict[str, str]) -> tuple[str, str]:
    data = entry.get("data")
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace"), str(entry.get("ext") or "")
    if isinstance(data, str):
        return data, str(entry.get("ext") or "")
    url = entry.get("url")
    if isinstance(url, str) and url:
        return _download_subtitle(url, headers), str(entry.get("ext") or "")
    return "", str(entry.get("ext") or "")


def collect_tracks(info: dict[str, Any]) -> list[SubtitleTrack]:
    """把 yt-dlp info_dict 里的 manual/automatic 字幕统一成可消费轨道。"""
    headers = {str(k): str(v) for k, v in (info.get("http_headers") or {}).items()}
    tracks: list[SubtitleTrack] = []
    fingerprints: set[tuple] = set()
    for field, kind in (("subtitles", "manual"), ("automatic_captions", "automatic")):
        groups = info.get(field) or {}
        if not isinstance(groups, dict):
            continue
        for lang, entries in groups.items():
            if str(lang).lower() in {"danmaku", "live_chat", "comments"}:
                continue
            if not isinstance(entries, list):
                continue
            for entry_index, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    continue
                try:
                    payload, ext = _entry_payload(entry, headers)
                except OSError:
                    continue
                captions = parse_subtitle_payload(payload, ext)
                if not captions:
                    continue
                fingerprint = tuple((c.start, c.end, c.text) for c in captions)
                if fingerprint in fingerprints:
                    continue
                fingerprints.add(fingerprint)
                family = detect_language_family(str(lang), captions)
                raw_name = str(entry.get("name") or "").strip()
                label = raw_name or language_label(str(lang), family, kind)
                tracks.append(SubtitleTrack(
                    id=f"{kind}:{lang}:{entry_index}",
                    lang=str(lang),
                    label=label,
                    kind=kind,
                    family=family,
                    captions=tuple(captions),
                ))
    family_order = {"bilingual": 0, "english": 1, "chinese": 2, "unknown": 3}
    return sorted(tracks, key=lambda track: (family_order.get(track.family, 9), track.kind, track.lang))


def _friendly_error(exc: Exception, browser: str) -> str:
    message = str(exc).strip() or exc.__class__.__name__
    lower = message.lower()
    if "could not copy" in lower or "database is locked" in lower:
        return f"无法读取 {browser} 登录状态：请先完全关闭浏览器后重试"
    if "decrypt" in lower or "dpapi" in lower:
        return f"无法解密 {browser} Cookie；可先选择“不读取登录状态”重试"
    if "unsupported url" in lower:
        return "yt-dlp 无法识别这个链接，请确认它是有效的 B 站视频页"
    if "429" in lower or "rate limit" in lower or "352" in lower or "412" in lower or "precondition failed" in lower:
        return "B站请求过于频繁或被风控拦截，请稍后再试；也可以选择浏览器登录状态重试"
    return f"读取 B 站视频失败：{message}"


def extract_video(url: str, cookie_browser: str = "none") -> ExtractedVideo:
    normalized_url = normalize_bilibili_url(url)
    browser = (cookie_browser or "none").lower()
    if browser not in {"none", "chrome", "edge", "firefox"}:
        raise ExtractionError("不支持的浏览器登录状态")
    try:
        import yt_dlp
    except ImportError as exc:
        raise ExtractionError("缺少 yt-dlp，请先运行：pip install -r requirements.txt") from exc

    logger = _CaptureLogger()
    options: dict[str, Any] = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": False,
        "logger": logger,
        "noplaylist": True,
        "playlistend": 1,
        "ignore_no_formats_error": True,
        "socket_timeout": 20,
        "retries": 2,
        "extractor_retries": 2,
        "cachedir": False,
        # B 站直连,不跟系统代理:抓包工具(Fiddler)开着时是系统代理,HTTPS 被它解密,
        # curl_cffi 的 CA 包不认它的根证书 → curl(60),整批下不动(2026-12-08/09 两次)
        "proxy": "",
    }
    if browser != "none":
        # yt-dlp 官方接口格式：(browser, profile, keyring, container)
        options["cookiesfrombrowser"] = (browser, None, None, None)

    def _attempt(opts: dict[str, Any]):
        with yt_dlp.YoutubeDL(opts) as downloader:
            return downloader.extract_info(normalized_url, download=False)

    if NETWORK_NEEDS_IMPERSONATION and _apply_chrome_impersonate(options):
        logger.warnings.append("本网络会重置默认连接，已直接使用 Chrome 指纹")
    raw_info: Any = None
    last_error: Exception | None = None
    flushed_dns = False
    for attempt in range(NETWORK_ATTEMPTS):
        if attempt:
            time.sleep(RETRY_SLEEP_SEC)
        try:
            raw_info = _attempt(options)
            break
        except Exception as exc:
            killed = _connection_killed(str(exc))
            if not killed and "impersonate" not in options:
                raise ExtractionError(_friendly_error(exc, browser)) from exc
            last_error = exc
            if not killed:
                # 指纹路径拿到"非网络类"失败:退回默认连接再试,不让进程一条道走到黑
                note_network_normal()
                options.pop("impersonate", None)
                logger.warnings.append("Chrome 指纹路径取不到数据，已退回默认连接重试")
                continue
            note_network_blocked()
            if "impersonate" not in options and _apply_chrome_impersonate(options):
                # 部分网络会掐非最新Chrome的TLS指纹,连接被中止时自动换Chrome指纹重试
                logger.warnings.append("默认连接被网络重置，已自动切换 Chrome 指纹重试")
            elif attempt == NETWORK_ATTEMPTS - 2 and not flushed_dns:
                # VPN/网络切换后的过渡期:DNS缓存里是旧网络的解析,刷掉再试
                flushed_dns = True
                try:
                    subprocess.run(["ipconfig", "/flushdns"], capture_output=True, timeout=10)
                    logger.warnings.append("已刷新 DNS 缓存（网络切换过渡期），再试一次")
                except (OSError, subprocess.SubprocessError):
                    pass
    if raw_info is None:
        assert last_error is not None
        raise ExtractionError(_friendly_error(last_error, browser)) from last_error
    if not isinstance(raw_info, dict):
        raise ExtractionError("没有读到有效的视频信息")

    info = _first_video(raw_info)
    tracks = collect_tracks(info)
    if not tracks:
        needs_login = any("login" in warning.lower() or "登录" in warning for warning in logger.warnings)
        if needs_login and browser == "none":
            raise ExtractionError("B站要求登录后才能读取该视频字幕，请选择 Chrome / Edge / Firefox 登录状态后重试")
        # 无字幕轨不再是死路：返回空轨道视频，网页模式据此提供语音识别入口。
        logger.warnings.append(
            "视频没有可提取的字幕轨；画面烧录的文字不属于字幕轨，可用语音识别（Whisper）从音频生成。"
        )

    try:
        duration = float(info.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return ExtractedVideo(
        title=str(info.get("title") or "B站视频字幕"),
        source_url=str(info.get("webpage_url") or normalized_url),
        uploader=str(info.get("uploader") or ""),
        duration=duration,
        tracks=tuple(tracks),
        warnings=tuple(dict.fromkeys(logger.warnings)),
    )
