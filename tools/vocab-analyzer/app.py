"""词频分析工具 —— Flask 后端。

端点:
  GET  /                         页面
  POST /api/analyze {text}       → 分析结果(words/total/counts)+ text_id
  POST /api/mark {lemma,status}  → 持久化手标(known/learning/skipped);status="new" 清除手标
  GET  /api/settings             → {preheat_rank}
  POST /api/settings {preheat_rank} → 重算当前文本状态并返回
分析过的文本落 outputs/texts/<id>.txt;手标落 outputs/known_words.json。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from flask import Flask, jsonify, render_template, request

import analyze as az
from config import KNOWN_PATH, OUT_DIR, SETTINGS_PATH, TEXTS_DIR

app = Flask(__name__)
OUT_DIR.mkdir(parents=True, exist_ok=True)
TEXTS_DIR.mkdir(parents=True, exist_ok=True)

_STATE: dict = {"text_id": "", "text": "", "ecdict": {}}   # 当前会话的文本(单用户本地工具)


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _dump_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _known() -> dict[str, str]:
    return _load_json(KNOWN_PATH, {})


def _settings() -> dict:
    return {"preheat_rank": 1000, **_load_json(SETTINGS_PATH, {})}


def _run(text: str) -> dict:
    ecdict = az.lookup_ecdict(set(az.tokenize(text)))
    _STATE.update(text=text, ecdict=ecdict)
    r = az.analyze(text, ecdict=ecdict, preheat_rank=_settings()["preheat_rank"], known=_known())
    r["text_id"] = _STATE["text_id"]
    return r


@app.post("/api/analyze")
def api_analyze():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    if len(text) < 20:
        return jsonify(ok=False, error="请粘贴至少一段文本(20 字符以上)"), 400
    text_id = hashlib.md5(text.encode("utf-8")).hexdigest()[:10]
    _STATE["text_id"] = text_id
    (TEXTS_DIR / f"{text_id}.txt").write_text(text, encoding="utf-8")
    return jsonify(ok=True, **_run(text))


@app.post("/api/mark")
def api_mark():
    data = request.get_json(silent=True) or {}
    lemma = str(data.get("lemma") or "").strip().lower()
    status = str(data.get("status") or "").strip()
    if not lemma or status not in (*az.STATUSES,):
        return jsonify(ok=False, error="参数错误"), 400
    known = _known()
    if status == "new":
        known.pop(lemma, None)
    else:
        known[lemma] = status
    _dump_json(KNOWN_PATH, known)
    # 返回当前文本重算后的该词 + 计数,前端局部刷新
    if _STATE["text"]:
        r = az.analyze(_STATE["text"], ecdict=_STATE["ecdict"], preheat_rank=_settings()["preheat_rank"], known=known)
        word = next((w for w in r["words"] if w["lemma"] == lemma), None)
        return jsonify(ok=True, word=word, counts=r["counts"])
    return jsonify(ok=True)


@app.get("/api/settings")
def api_settings_get():
    return jsonify(ok=True, **_settings())


@app.post("/api/settings")
def api_settings_set():
    data = request.get_json(silent=True) or {}
    try:
        v = int(data.get("preheat_rank"))
        assert 0 <= v <= 50000
    except (TypeError, ValueError, AssertionError):
        return jsonify(ok=False, error="预热阈值需为 0-50000 的整数"), 400
    _dump_json(SETTINGS_PATH, {"preheat_rank": v})
    if not _STATE["text"]:
        return jsonify(ok=True, preheat_rank=v)
    r = az.analyze(_STATE["text"], ecdict=_STATE["ecdict"], preheat_rank=v, known=_known())
    return jsonify(ok=True, preheat_rank=v, words=r["words"], counts=r["counts"])


@app.get("/api/texts")
def api_texts():
    items = []
    for p in sorted(TEXTS_DIR.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True):
        items.append({"id": p.stem, "preview": p.read_text(encoding="utf-8")[:60], "size": p.stat().st_size})
    return jsonify(ok=True, texts=items[:30])


@app.post("/api/texts/<text_id>/open")
def api_text_open(text_id: str):
    p = TEXTS_DIR / f"{text_id}.txt"
    if not p.is_file():
        return jsonify(ok=False, error="文本不存在"), 404
    _STATE["text_id"] = text_id
    text = p.read_text(encoding="utf-8")
    ecdict = az.lookup_ecdict(set(az.tokenize(text)))
    _STATE.update(text=text, ecdict=ecdict)
    r = az.analyze(text, ecdict=ecdict, preheat_rank=_settings()["preheat_rank"], known=_known())
    return jsonify(ok=True, text=text, **r)


@app.get("/")
def index():
    return render_template("index.html")


if __name__ == "__main__":
    print(f"vocab-analyzer → http://127.0.0.1:8700")
    app.run(host="127.0.0.1", port=8700, debug=False)
