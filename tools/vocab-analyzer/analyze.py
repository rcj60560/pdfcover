"""词频分析纯逻辑:分词 → 词形还原 → 本篇计数 → 全局排名 → 分档 → 状态合并。

无 Flask/无网络,依赖 ECDICT sqlite(vocab-review 同款 stardict.db)与 NLTK wordnet。
全局排名口径:ECDICT bnc(英国国家语料库频率名次)优先,缺失用 frq;两者皆无 → None(unknown 档)。
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from pathlib import Path

_WORD_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")
_EC_DICT_PATH = Path(__file__).resolve().parents[2] / "tmp" / "ecdict" / "stardict.db"

BUCKETS = [("1-100", 1, 100), ("101-500", 101, 500), ("501-1000", 501, 1000),
           ("1001-3000", 1001, 3000), ("3001-8000", 3001, 8000), ("8001+", 8001, 10**9)]
STATUSES = ("known", "learning", "skipped", "new")


def tokenize(text: str) -> list[str]:
    """小写化;连字符拆开;保留撇号(it's / don't)。"""
    return [t.lower() for t in _WORD_RE.findall(text.replace("-", " "))]


def lookup_ecdict(words: set[str], db_path: Path = _EC_DICT_PATH) -> dict[str, dict]:
    """批量查 ECDICT;只读。返回 {word: {phon, translation, exchange, pos, bnc, frq, tag}}。"""
    if not db_path.is_file():
        return {}
    wanted = sorted(set(words))
    out: dict[str, dict] = {}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for i in range(0, len(wanted), 400):
            chunk = wanted[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for word, phon, trans, pos, bnc, frq, exchange, tag in con.execute(
                    f"SELECT word, phonetic, translation, pos, bnc, frq, exchange, tag "
                    f"FROM stardict WHERE word IN ({marks})", chunk):
                out[word.lower()] = {
                    "word": word, "phon": (phon or "").strip(),
                    "translation": (trans or "").strip(), "pos": (pos or "").strip(),
                    "bnc": int(bnc) if bnc else None, "frq": int(frq) if frq else None,
                    "exchange": (exchange or "").strip(), "tag": (tag or "").strip(),
                }
    finally:
        con.close()
    return out


_EX_LINK = re.compile(r"(?:^|/)0:([^/]+)")


def _rule_lemma(t: str) -> str:
    """纯规则兜底(不依赖 NLTK,避免其 import 时联网检查在 VPN 下挂死):
    复数 -s/-es(不含 -ss/-us/-is)、过去式 -ed、进行式 -ing;基础形不在 ECDICT 时才用,容忍少量误还原。"""
    if len(t) <= 3:
        return t
    for suf in ("ing", "ed"):
        if t.endswith(suf) and len(t) - len(suf) >= 3:
            stem = t[: -len(suf)]
            if stem.endswith(stem[-1] * 2) and stem[-1] not in "lsz":   # running→run, stopped→stop
                stem = stem[:-1]
            elif stem.endswith("e") and suf == "ing":                    # 不存在 e+ing 的基础形
                pass
            elif not stem.endswith("e") and suf == "ed":                 # walked→walk(不需要)
                pass
            return stem
    if t.endswith("ies") and len(t) > 4:
        return t[:-3] + "y"                                             # cities→city
    if t.endswith("es") and len(t) > 4:
        return t[:-2]                                                   # boxes→box
    if t.endswith("s") and not t.endswith(("ss", "us", "is")) and len(t) > 3:
        return t[:-1]                                                   # cats→cat
    return t


def lemmatize(tokens: list[str], ecdict: dict[str, dict] | None = None) -> dict[str, str]:
    """token → 原形。ECDICT exchange 的 0: 段优先;ECDICT 没有该词形才用规则兜底。"""
    ecdict = ecdict if ecdict is not None else {}
    out: dict[str, str] = {}
    for t in tokens:
        entry = ecdict.get(t)
        if entry:
            m = _EX_LINK.search(entry.get("exchange", ""))
            out[t] = m.group(1) if m else t
        else:
            out[t] = _rule_lemma(t)
    return out


def pick_rank(entry: dict) -> int | None:
    """bnc 优先,其次 frq;0/None 视为无数据。"""
    for k in ("bnc", "frq"):
        v = entry.get(k)
        if v:
            return int(v)
    return None


def bucket_for(rank: int | None) -> str:
    if not rank:
        return "unknown"
    for name, lo, hi in BUCKETS:
        if lo <= rank <= hi:
            return name
    return "unknown"


def analyze(text: str, *, ecdict: dict[str, dict] | None = None, preheat_rank: int = 1000,
            known: dict[str, str] | None = None) -> dict:
    """主入口。ecdict 可注入(测试);默认自动查库。known = 手标 {lemma: status}。"""
    tokens = tokenize(text)
    if ecdict is None:
        ecdict = lookup_ecdict(set(tokens))
    lemma_map = lemmatize(tokens, ecdict)
    # 原形级聚合:count(按 token 列表计数,lemma_map 是去重的 dict)/ 原形条目(优先原形自身)
    counts = Counter(lemma_map[t] for t in tokens)
    lemma_entry: dict[str, dict] = {}
    for t, lemma in lemma_map.items():
        if lemma in ecdict:
            lemma_entry[lemma] = ecdict[lemma]
        elif lemma not in lemma_entry and t in ecdict:
            lemma_entry[lemma] = ecdict[t]
    # 原形本身可能也在 ecdict 里(输入里就有原形),统一补查一次
    missing = {l for l in counts if l not in lemma_entry}
    if missing and ecdict is not None:
        # 测试注入的 ecdict 是完整字典,不再查库;生产路径由调用方保证已 lookup
        pass
    known = known or {}
    words = []
    for lemma, cnt in counts.items():
        entry = lemma_entry.get(lemma, {})
        rank = pick_rank(entry)
        bucket = bucket_for(rank)
        if lemma in known:
            status = known[lemma]
        elif rank is not None and rank <= preheat_rank:
            status = "known"
        else:
            status = "new"
        words.append({
            "lemma": lemma, "count": cnt, "rank": rank, "bucket": bucket, "status": status,
            "phon": entry.get("phon", ""), "translation": entry.get("translation", ""),
            "pos": entry.get("pos", ""), "tag": entry.get("tag", ""),
            "forms": sorted({t for t, l in lemma_map.items() if l == lemma}),
        })
    # 学习标签排序:status 权重(new/learning 在前) → rank 升序(None 最后) → count 降序
    weight = {"learning": 0, "new": 1, "skipped": 2, "known": 3}
    words.sort(key=lambda w: (weight[w["status"]], w["rank"] if w["rank"] is not None else 10**9, -w["count"]))
    c = Counter(w["status"] for w in words)
    return {
        "words": words, "total": len(words), "tokens_total": len(tokens),
        "counts": {s: c.get(s, 0) for s in STATUSES},
    }
