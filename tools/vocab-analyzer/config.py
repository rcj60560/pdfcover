"""工具配置:路径/端口/ECDICT 位置。"""
from __future__ import annotations

from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
OUT_DIR = TOOL_DIR / "outputs"
KNOWN_PATH = OUT_DIR / "known_words.json"      # 手标词库 {lemma: status}
SETTINGS_PATH = OUT_DIR / "settings.json"      # {preheat_rank: 1000}
TEXTS_DIR = OUT_DIR / "texts"                   # 分析过的文本(text_id.txt)
EC_DICT_PATH = TOOL_DIR.parents[1] / "tmp" / "ecdict" / "stardict.db"
PORT = 8700
