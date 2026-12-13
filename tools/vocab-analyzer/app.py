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
import csv
from html import escape
from io import StringIO
import json
from pathlib import Path
import re
from threading import Lock

from flask import Flask, Response, jsonify, render_template, request, send_from_directory

import analyze as az
from articles import add_examples, markdown_text
from config import EC_DICT_PATH, KNOWN_PATH, OUT_DIR, PORT, SETTINGS_PATH, TEXTS_DIR, TOOL_DIR

app = Flask(__name__)
OUT_DIR.mkdir(parents=True, exist_ok=True)
TEXTS_DIR.mkdir(parents=True, exist_ok=True)

_STATE: dict = {"text_id": "", "text": "", "ecdict": {}}   # 当前会话的文本(单用户本地工具)
_WRITE_LOCK = Lock()
REVIEW_PATH = OUT_DIR / "review_words.json"
REVIEW_WEB = TOOL_DIR.parent / "vocab-review" / "web"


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


def _title(text_id: str) -> str:
    return _load_json(TEXTS_DIR / f"{text_id}.json", {}).get("title") or f"文章 {text_id}"


def _result(text: str, text_id: str, ecdict: dict) -> dict:
    result = az.analyze(text, ecdict=ecdict, preheat_rank=_settings()["preheat_rank"], known=_known())
    title = _title(text_id)
    add_examples(text, title, result["words"])
    return dict(result, text_id=text_id, title=title, text=text, dictionary_available=EC_DICT_PATH.is_file())


def _run(text: str, text_id: str) -> dict:
    ecdict = az.lookup_ecdict(set(az.tokenize(text)))
    _STATE.update(text_id=text_id, text=text, ecdict=ecdict)
    return _result(text, text_id, ecdict)


def _read_text(text_id: str) -> str | None:
    if not re.fullmatch(r"[0-9a-f]{10,16}", text_id):
        return None
    try:
        return (TEXTS_DIR / f"{text_id}.txt").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


@app.post("/api/analyze")
def api_analyze():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    title = " ".join(str(data.get("title") or "").split())[:160]
    if len(text) > 500_000:
        return jsonify(ok=False, error="文章太长，请分段导入（每篇最多 50 万字符）"), 400
    if data.get("markdown") is True:
        text = markdown_text(text)
    if len(text) < 20:
        return jsonify(ok=False, error="请粘贴至少一段文本(20 字符以上)"), 400
    text_id = hashlib.sha256(f"{title}\0{text}".encode("utf-8")).hexdigest()[:16]
    with _WRITE_LOCK:
        if title:
            _dump_json(TEXTS_DIR / f"{text_id}.json", {"title": title})
        (TEXTS_DIR / f"{text_id}.txt").write_text(text, encoding="utf-8")
    return jsonify(ok=True, **_run(text, text_id))


@app.post("/api/mark")
def api_mark():
    data = request.get_json(silent=True) or {}
    lemma = str(data.get("lemma") or "").strip().lower()
    status = str(data.get("status") or "").strip()
    text_id = data.get("text_id")
    text = _read_text(text_id) if isinstance(text_id, str) else None
    if text_id is not None and text is None:
        return jsonify(ok=False, error="文本不存在"), 404
    if not lemma or status not in (*az.STATUSES, "unfamiliar"):
        return jsonify(ok=False, error="参数错误"), 400
    with _WRITE_LOCK:
        known = _known()
        if status == "new":
            known.pop(lemma, None)
        else:
            known[lemma] = "new" if status == "unfamiliar" else status
        _dump_json(KNOWN_PATH, known)
    # 返回当前文本重算后的该词 + 计数,前端局部刷新
    if text is not None:
        r = _result(text, text_id, az.lookup_ecdict(set(az.tokenize(text))))
        word = next((w for w in r["words"] if w["lemma"] == lemma), None)
        return jsonify(ok=True, word=word, counts=r["counts"])
    if _STATE["text"]:
        r = _result(_STATE["text"], _STATE["text_id"], _STATE["ecdict"])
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
    with _WRITE_LOCK:
        _dump_json(SETTINGS_PATH, {"preheat_rank": v})
    text_id = data.get("text_id")
    text = _read_text(text_id) if isinstance(text_id, str) else None
    if text is not None:
        r = _result(text, text_id, az.lookup_ecdict(set(az.tokenize(text))))
        return jsonify(ok=True, preheat_rank=v, words=r["words"], counts=r["counts"])
    if not _STATE["text"]:
        return jsonify(ok=True, preheat_rank=v)
    r = _result(_STATE["text"], _STATE["text_id"], _STATE["ecdict"])
    return jsonify(ok=True, preheat_rank=v, words=r["words"], counts=r["counts"])


@app.get("/api/texts")
def api_texts():
    items = []
    for p in sorted(TEXTS_DIR.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True):
        title = _load_json(p.with_suffix(".json"), {}).get("title")
        items.append({"id": p.stem, "title": title, "preview": p.read_text(encoding="utf-8")[:60], "size": p.stat().st_size})
    return jsonify(ok=True, texts=items[:30])


@app.post("/api/texts/<text_id>/open")
def api_text_open(text_id: str):
    text = _read_text(text_id)
    if text is None:
        return jsonify(ok=False, error="文本不存在"), 404
    return jsonify(ok=True, **_run(text, text_id))


@app.post("/api/texts/<text_id>/selection/<action>")
def selection(text_id: str, action: str):
    text = _read_text(text_id)
    if text is None:
        return jsonify(ok=False, error="文本不存在"), 404
    data = request.get_json(silent=True) or {}
    lemmas = data.get("lemmas")
    if not isinstance(lemmas, list) or not lemmas or not all(isinstance(w, str) for w in lemmas):
        return jsonify(ok=False, error="请至少选择一个单词"), 400
    requested = set(lemmas)
    result = _result(text, text_id, az.lookup_ecdict(set(az.tokenize(text))))
    words = [w for w in result["words"] if w["lemma"] in requested]
    if {w["lemma"] for w in words} != requested:
        return jsonify(ok=False, error="选择包含本文以外的词，请刷新文章"), 400
    if action == "review":
        with _WRITE_LOCK:
            pool = _load_json(REVIEW_PATH, {})
            for w in words:
                card = pool.setdefault(w["lemma"], {"w": w["lemma"], "sents": []})
                for key, value in (("phon", w["phon"]), ("def", w["translation"]), ("tags", w["tag"])):
                    if value:
                        card[key] = value
                for example in w["sents"]:
                    if example not in card["sents"]:
                        card["sents"].append(example)
            _dump_json(REVIEW_PATH, pool)
        return jsonify(ok=True, count=len(words))
    if action == "eudic":
        content = "\n".join(w["lemma"] for w in words) + "\n"
    elif action == "anki":
        buffer = StringIO(newline="")
        buffer.write("#separator:tab\n#html:true\n#columns:单词\t释义与原句\n")
        writer = csv.writer(buffer, delimiter="\t", lineterminator="\n")
        for w in words:
            lines = [*w["translation"].splitlines(), *(s["en"] for s in w["sents"]), result["title"]]
            back = "<br>".join(escape(" ".join(line.split())) for line in lines if line.strip())
            writer.writerow([escape(w["lemma"], quote=False), back])
        content = buffer.getvalue()
    else:
        return jsonify(ok=False, error="未知导出格式"), 404
    return Response(content, content_type="text/plain; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{action}-{text_id}.txt"',
    })


@app.get("/review/")
@app.get("/review/<name>")
def review(name: str = "index.html"):
    if name == "vocab.json":
        pool = _load_json(REVIEW_PATH, {})
        return jsonify(words=list(pool.values()))
    if name not in {"index.html", "app.js", "core.js", "style.css"}:
        return "", 404
    return send_from_directory(REVIEW_WEB, name)


@app.get("/")
def index():
    return render_template("index.html")


if __name__ == "__main__":
    print(f"vocab-analyzer → http://127.0.0.1:{PORT}")
    app.run(host="127.0.0.1", port=PORT, debug=False)
