"""词频分析工具纯逻辑测试(离线,不触网)。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BASE = Path(__file__).parents[1] / "tools" / "vocab-analyzer"
sys.path.insert(0, str(BASE))

import analyze as az  # noqa: E402


def test_tokenize_lowercases_and_keeps_apostrophes():
    toks = az.tokenize("Mr. Jones, of the Manor Farm, had locked the hen-houses. It's OVER.")
    assert toks[0] == "mr" and "jones" in toks and "it's" in toks and "over" in toks
    assert "hen" in toks and "houses" in toks  # 连字符拆开


def test_lemmatize_uses_ecdict_exchange_first(monkeypatch):
    fake = {"lurched": {"exchange": "0:lurch/1:pd"}, "walked": {"exchange": "0:walk/1:pd"},
            "cities": {"exchange": "0:city/1:s"}, "the": {"exchange": ""}}
    monkeypatch.setattr(az, "lookup_ecdict", lambda words: {w: fake[w] for w in words if w in fake})
    lemmas = az.lemmatize(["lurched", "walked", "cities", "the", "unknownword"])
    assert lemmas == {"lurched": "lurch", "walked": "walk", "cities": "city", "the": "the", "unknownword": "unknownword"}


def test_lemmatize_rule_fallback_when_no_ecdict():
    lemmas = az.lemmatize(["running", "dogs", "cities", "boxes", "walked", "stopped", "class", "the"])
    assert lemmas["running"] == "run"      # 双写去一个
    assert lemmas["dogs"] == "dog"
    assert lemmas["cities"] == "city"      # -ies → y
    assert lemmas["boxes"] == "box"
    assert lemmas["walked"] == "walk"
    assert lemmas["stopped"] == "stop"
    assert lemmas["class"] == "class"      # -ss 不去
    assert lemmas["the"] == "the"


def test_analyze_counts_and_ranks():
    text = "the cat sat. the dog ran. the cat ran."
    r = az.analyze(text, ecdict={}, preheat_rank=1000)
    words = {w["lemma"]: w for w in r["words"]}
    assert words["the"]["count"] == 3 and words["cat"]["count"] == 2 and words["ran"]["count"] == 2
    assert r["total"] == 5  # the cat sat dog ran(不规则动词规则不覆盖,保持原形)
    assert r["tokens_total"] == 9
    # 无频率数据的词 → rank None → bucket "unknown"
    assert words["cat"]["rank"] is None and words["cat"]["bucket"] == "unknown"
    # 排序:学习标签 = 未标+学习中,按 (rank 为 None 放最后, rank, -count)
    assert r["words"][0]["lemma"] == "the"


def test_bucket_boundaries():
    assert az.bucket_for(1) == "1-100"
    assert az.bucket_for(100) == "1-100"
    assert az.bucket_for(101) == "101-500"
    assert az.bucket_for(500) == "101-500"
    assert az.bucket_for(501) == "501-1000"
    assert az.bucket_for(1000) == "501-1000"
    assert az.bucket_for(1001) == "1001-3000"
    assert az.bucket_for(8001) == "8001+"
    assert az.bucket_for(None) == "unknown"
    assert az.bucket_for(0) == "unknown"  # frq=0 视为无数据


def test_status_preheat_and_manual_override():
    ecdict = {"the": {"frq": 1, "bnc": 1}, "majestic": {"frq": 10534, "bnc": 8000}}
    text = "the majestic the"
    r = az.analyze(text, ecdict=ecdict, preheat_rank=1000, known={"majestic": "learning"})
    words = {w["lemma"]: w for w in r["words"]}
    assert words["the"]["status"] == "known"          # 预热
    assert words["majestic"]["status"] == "learning"   # 手标优先于预热
    assert r["counts"] == {"known": 1, "learning": 1, "skipped": 0, "new": 0}


def test_status_new_when_not_preheated_and_unmarked():
    ecdict = {"scullery": {"frq": 33371}}
    r = az.analyze("scullery", ecdict=ecdict, preheat_rank=1000)
    w = r["words"][0]
    assert w["status"] == "new" and w["rank"] == 33371 and w["bucket"] == "8001+"


def test_rank_prefers_bnc_then_frq():
    assert az.pick_rank({"bnc": 500, "frq": 9000}) == 500
    assert az.pick_rank({"bnc": None, "frq": 9000}) == 9000
    assert az.pick_rank({"bnc": 0, "frq": 0}) is None
    assert az.pick_rank({}) is None
