"""B站音频 CDN 镜像兜底:分到的镜像不通就换一个。

2026-12-01 在 HUAXI-GUEST 网络定位:playurl 把音频分到 upos-sz-mirrorcos(广东电信节点),TLS 握手
必被重置;同一签名地址换 mirrorali / mirror08c / mirrorhw 主机都是 200——签名只认路径和参数,
不认主机(B站自己的 backup_url 就是同一地址挂多个镜像主机)。所以下载前探测哪些镜像通,
把音频地址的主机换成通的;原主机本来就通就保持原样(保留 B 站自己的调度)。

无 Flask / 无 yt-dlp:探测函数可注入,离线可测。
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from urllib.parse import urlsplit, urlunsplit

# 签名地址可能出现的 upos 镜像主机;探测顺序即兜底顺序(ali/08c/hw 在上述网络实测可用,排前面)
MIRROR_HOSTS = (
    "upos-sz-mirrorali.bilivideo.com",
    "upos-sz-mirror08c.bilivideo.com",
    "upos-sz-mirrorhw.bilivideo.com",
    "upos-sz-mirrorcos.bilivideo.com",
    "upos-sz-mirror08h.bilivideo.com",
    "upos-sz-mirrorakamai.bilivideo.com",
)
UPOS_HOST_RE = re.compile(r"^upos-[a-z0-9-]+\.bilivideo\.com$", re.I)
PROBE_TTL_SEC = 600
PROBE_TIMEOUT_SEC = 6
PROBE_GAP_SEC = 0.8     # 探测之间隔一下:连发请求的重置率明显更高(2026-12-01 实测 40% vs 10~20%)
PROBE_RETRY_SEC = 2.0   # 单个镜像首探失败后的再试间隔

_probe_cache: dict[str, object] = {}  # {"at": 时钟, "reachable": [...]}
_FORMAT_URL_KEYS = ("url", "fragment_base_url")


def is_upos_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    return bool(UPOS_HOST_RE.match(urlsplit(url).hostname or ""))


def with_host(url: str, host: str) -> str:
    """只换主机,路径/参数(含签名)原样。"""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def order_hosts(original: str, reachable: list[str], known: tuple[str, ...] = MIRROR_HOSTS) -> list[str]:
    """候选主机顺序:原主机通就排第一(保留 B 站自己的调度),其余可达镜像按探测顺序补位。

    探测不到的主机不丢,排到最后当垫背(探测本身也会被随机重置,有假阴性):原主机"不通"时也放垫背,
    万一探测错了还有机会。原主机不是 upos 镜像(mcdn / 其他站)就不碰,只返回它自己。
    """
    host = urlsplit(original).hostname or ""
    if not UPOS_HOST_RE.match(host):
        return [host]
    head = [host] if host in reachable else []
    tail = [] if host in reachable else [host]
    unreachable = [candidate for candidate in known if candidate not in reachable and candidate != host]
    return head + [c for c in reachable if c != host] + tail + unreachable


def _upos_urls(info: dict):
    """info 顶层与各格式里出现的 upos 地址(去重,保持出现顺序)。"""
    seen: set[str] = set()
    entries = [info, *(fmt for fmt in info.get("formats") or [] if isinstance(fmt, dict))]
    for entry in entries:
        for key in _FORMAT_URL_KEYS:
            url = entry.get(key)
            if is_upos_url(url) and url not in seen:
                seen.add(url)
                yield url


def original_host(info: dict) -> str | None:
    """playurl 分到的镜像主机(info 里第一个 upos 地址);没有 upos 地址返回 None。"""
    first = next(_upos_urls(info), None)
    return urlsplit(first).hostname if first else None


def candidate_hosts(info: dict, reachable: list[str]) -> list[str]:
    """下载候选主机顺序;没有 upos 地址返回空列表。"""
    first = next(_upos_urls(info), None)
    return order_hosts(first, reachable) if first else []


def rewrite_formats(info: dict, host: str) -> dict:
    """把 info 顶层与各格式里的 upos 地址都换到 host;非 upos 地址(mcdn 等)原样。就地修改并返回。"""
    for key in _FORMAT_URL_KEYS:
        if is_upos_url(info.get(key)):
            info[key] = with_host(info[key], host)
    for fmt in info.get("formats") or []:
        if isinstance(fmt, dict):
            for key in _FORMAT_URL_KEYS:
                if is_upos_url(fmt.get(key)):
                    fmt[key] = with_host(fmt[key], host)
    return info


def reset_probe_cache() -> None:
    _probe_cache.clear()


def _default_probe(host: str, impersonate: str | None) -> bool:
    from curl_cffi import requests as chrome_requests

    response = chrome_requests.get(f"https://{host}/", impersonate=impersonate or "chrome", timeout=PROBE_TIMEOUT_SEC)
    return bool(response.status_code)  # 根路径没签名会回 959/403,有 HTTP 响应就算通;重置/超时才抛异常


def probe_reachable(
    probe: Callable[[str], bool] | None = None,
    *,
    impersonate: str | None = None,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    ttl: float = PROBE_TTL_SEC,
) -> list[str]:
    """逐个镜像探测可达性,结果缓存 ttl 秒。探测函数缺席(没装 curl_cffi)返回空列表=不换主机。"""
    cached_at = _probe_cache.get("at")
    if cached_at is not None and now() - float(cached_at) < ttl:
        return list(_probe_cache["reachable"])  # type: ignore[index]

    if probe is None:
        try:
            import curl_cffi  # noqa: F401 - 没装就探测不了,等于不换主机
        except ImportError:
            return []
        probe = lambda host: _default_probe(host, impersonate)  # noqa: E731 - 闭包绑定 impersonate
    reachable: list[str] = []
    for host in MIRROR_HOSTS:
        if _probe_twice(probe, host, sleep):
            reachable.append(host)
        sleep(PROBE_GAP_SEC)  # 连发会把重置率推高,探测之间也隔一下
    _probe_cache.update(at=now(), reachable=reachable)
    return reachable


def _probe_twice(probe: Callable[[str], bool], host: str, sleep: Callable[[float], None]) -> bool:
    """探测一次失败隔 PROBE_RETRY_SEC 再试一次(此类网络对通的镜像也会随机重置,单次失败不可信)。"""
    for attempt in range(2):
        try:
            if probe(host):
                return True
        except Exception:  # noqa: BLE001 - 探测失败=不通,任何异常都不该拖垮下载
            pass
        if attempt == 0:
            sleep(PROBE_RETRY_SEC)
    return False
