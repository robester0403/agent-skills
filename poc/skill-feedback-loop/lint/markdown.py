"""Markdown code extraction with 1-based line numbers. No detector logic here."""
from __future__ import annotations

import re
from dataclasses import dataclass

FENCE = re.compile(r"^(\s*)(`{3,}|~{3,})\s*([^\s`]*)")
INLINE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")


@dataclass(frozen=True)
class Block:
    lang: str
    line_start: int  # first body line
    lines: tuple  # body lines


@dataclass(frozen=True)
class Span:
    line: int
    text: str
    in_table: bool


def split(text: str):
    """Return (fenced blocks, inline code spans outside fences)."""
    blocks, spans = [], []
    fence = None
    body: list = []
    start = 0
    lang = ""
    for no, line in enumerate(text.split("\n"), 1):
        m = FENCE.match(line)
        if fence is None:
            if m:
                fence, lang, body, start = m.group(2)[0], m.group(3).lower(), [], no + 1
                continue
            for im in INLINE.finditer(line):
                spans.append(Span(no, im.group(2).strip(), line.lstrip().startswith("|")))
        else:
            if m and m.group(2)[0] == fence and not m.group(3):
                blocks.append(Block(lang, start, tuple(body)))
                fence = None
            else:
                body.append(line)
    if fence is not None:
        blocks.append(Block(lang, start, tuple(body)))
    return blocks, spans
