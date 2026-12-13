"""Text extraction and example selection for study articles."""
from __future__ import annotations

import re

import analyze as az


def markdown_text(markdown: str) -> str:
    lines = markdown.removeprefix("\ufeff").splitlines()
    if lines and lines[0].strip() == "---":
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() in {"---", "..."}), None)
        if end is not None:
            lines = lines[end + 1:]
    markdown = re.sub(r"<!--.*?-->", "", "\n".join(lines), flags=re.S)
    paragraphs = []
    fence = ""
    for line in markdown.splitlines():
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        if re.match(r"^\s*(?:\[\^?[^\]]+\]:|[-*_]{3,}\s*$|\|?\s*[-:]+\s*\|)", line):
            continue
        line = re.sub(r"!\[[^\]]*\](?:\([^)]*\)|\[[^\]]*\])", "", line)
        line = re.sub(r"\[([^\]]+)\](?:\([^)]*\)|\[[^\]]*\])", r"\1", line)
        line = re.sub(r"`+[^`]+`+|<[^>]+>|https?://\S+", "", line)
        line = re.sub(r"^\s*(?:>\s*)?(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+)?", "", line)
        paragraphs.append(line.replace("**", "").replace("__", "").strip())
    return "\n".join(paragraphs).strip()


def add_examples(text: str, title: str, words: list[dict]) -> None:
    by_form = {}
    for word in words:
        word["sents"] = []
        for form in word["forms"]:
            by_form[form] = word
    for chunk in re.split(r"[\r\n]+|(?<=[.!?])\s+", text):
        sentence = chunk.strip()
        if not sentence:
            continue
        for token in set(az.tokenize(sentence)):
            word = by_form.get(token)
            example = {"en": sentence, "from": title}
            if word and len(word["sents"]) < 2 and example not in word["sents"]:
                word["sents"].append(example)
