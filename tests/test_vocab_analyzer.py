"""词频分析工具纯逻辑测试(离线,不触网)。"""
from __future__ import annotations

import sys
import csv
import importlib.util
from io import StringIO
from pathlib import Path
import sqlite3

import pytest

BASE = Path(__file__).parents[1] / "tools" / "vocab-analyzer"
sys.path.insert(0, str(BASE))

import analyze as az  # noqa: E402


def test_article_review_and_export_workflow(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("vocab_analyzer_web_test", BASE / "app.py")
    web = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(web)
    texts = tmp_path / "texts"
    texts.mkdir()
    for name in ("KNOWN_PATH", "SETTINGS_PATH", "REVIEW_PATH"):
        monkeypatch.setattr(web, name, tmp_path / f"{name}.json")
    monkeypatch.setattr(web, "TEXTS_DIR", texts)
    dictionary = tmp_path / "frequency # examples.db"
    with sqlite3.connect(dictionary) as db:
        db.execute("CREATE TABLE stardict (word, phonetic, translation, pos, bnc, frq, exchange, tag)")
        db.executemany("INSERT INTO stardict VALUES (?, '', ?, '', ?, ?, ?, '')", [
            ("run", "跑步", 450, 450, ""), ("ran", "跑步", 500, 500, "0:run"),
            ("evidence", "证据", 2500, 2500, ""),
        ])
    lookup = az.lookup_ecdict
    monkeypatch.setattr(az, "lookup_ecdict", lambda words: lookup(words, dictionary))
    monkeypatch.setattr(web, "EC_DICT_PATH", dictionary)
    client = web.app.test_client()
    a = client.post("/api/analyze", json={
        "title": "Section A", "markdown": True,
        "text": "---\nauthor: metadata\n---\nThey ran and found **evidence**. [Evidence](https://example.com).\n```js\nignoredCode()\n```",
    }).get_json()
    assert a["dictionary_available"]
    first = {w["lemma"]: w for w in a["words"]}
    assert first["evidence"]["count"] == 2
    assert first["run"]["status"] == "known"
    assert not {"metadata", "ignoredcode", "example"}.intersection(first)
    assert client.post("/api/mark", json={
        "text_id": a["text_id"], "lemma": "run", "status": "unfamiliar",
    }).get_json()["word"]["status"] == "new"
    client.post("/api/mark", json={"text_id": a["text_id"], "lemma": "evidence", "status": "known"})

    b = client.post("/api/analyze", json={
        "title": "Section B", "text": "The children ran to collect the evidence.",
    }).get_json()
    second = {w["lemma"]: w for w in b["words"]}
    assert second["run"]["status"] == "new"
    assert second["evidence"]["status"] == "known"
    path_a = f'/api/texts/{a["text_id"]}/selection/'
    path_b = f'/api/texts/{b["text_id"]}/selection/'
    selected = {"lemmas": ["run", "run"]}
    for path in (path_a, path_b, path_a):
        assert client.post(path + "review", json=selected).get_json()["count"] == 1
    assert client.post(path_b + "review", json={"lemmas": ["alien"]}).status_code == 400
    assert client.post(path_b + "eudic", json=selected).get_data(as_text=True) == "run\n"
    anki = client.post(path_b + "anki", json=selected)
    assert anki.status_code == 200
    rows = list(csv.reader(StringIO(anki.get_data(as_text=True).split("\n", 3)[3]), delimiter="\t"))
    assert rows == [["run", "跑步<br>The children ran to collect the evidence.<br>Section B"]]
    pool = client.get("/review/vocab.json").get_json()["words"]
    assert len(pool) == 1 and pool[0]["w"] == "run"
    assert [s["from"] for s in pool[0]["sents"]] == ["Section A", "Section B"]
    assert client.get("/review/").status_code == 200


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
