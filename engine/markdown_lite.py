"""Minimal Markdown -> text blocks for README panes. Pure: no gi.

Renders text only, never HTML. A linear scanner handles inline spans, so
pathological input cannot backtrack.
"""

from __future__ import annotations

from dataclasses import dataclass

B, I, CODE = "b", "i", "code"
MAX_PARA = 8192


@dataclass(frozen=True)
class Block:
    kind: str            # heading | para | li | code
    level: int           # heading level 1-3, list depth, else 0
    spans: tuple         # ((text, frozenset(styles)), ...)
    marker: str = ""     # list marker: "•" or "N."


def _clip(line, max_line):
    return line if len(line) <= max_line else line[:max_line] + "…"


def _find_close(s, i, tok):
    j = s.find(tok, i)
    return j


def inline(text) -> tuple:
    """Spans for one paragraph of text."""
    out = []
    buf = []
    style = set()

    def flush():
        if buf:
            out.append(("".join(buf), frozenset(style)))
            buf.clear()

    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "`":
            j = text.find("`", i + 1)
            if j > i + 1:
                flush()
                out.append((text[i + 1:j], frozenset(style | {CODE})))
                i = j + 1
                continue
        elif ch == "!" and text.startswith("![", i):
            close = text.find("]", i + 2)
            if close != -1 and text.startswith("(", close + 1):
                end = text.find(")", close + 2)
                if end != -1:
                    buf.append(text[i + 2:close])
                    i = end + 1
                    continue
        elif ch == "[":
            close = text.find("]", i + 1)
            if close != -1 and text.startswith("(", close + 1):
                end = text.find(")", close + 2)
                if end != -1:
                    label, url = text[i + 1:close], text[close + 2:end]
                    buf.append(f"{label} ({url})" if url and url != label else label)
                    i = end + 1
                    continue
        elif ch in "*_":
            double = text.startswith(ch * 2, i)
            tok = ch * 2 if double else ch
            st = B if double else I
            prev = text[i - 1] if i > 0 else " "
            nxt = text[i + len(tok)] if i + len(tok) < n else " "
            if st in style:
                # closing marker: not followed by a word char for "_"
                if not (ch == "_" and nxt.isalnum()) and not prev.isspace():
                    flush()
                    style.discard(st)
                    i += len(tok)
                    continue
            else:
                opening = (not nxt.isspace() and not (ch == "_" and prev.isalnum()))
                if opening and text.find(tok, i + len(tok)) != -1:
                    flush()
                    style.add(st)
                    i += len(tok)
                    continue
        buf.append(ch)
        i += 1
    flush()
    # Unterminated styles simply end with the paragraph.
    return tuple(out)


def _list_item(line):
    stripped = line.lstrip(" \t")
    indent = len(line) - len(stripped)
    depth = min(indent // 2, 4)
    if len(stripped) >= 2 and stripped[0] in "-*+" and stripped[1] == " ":
        return depth, "•", stripped[2:]
    k = 0
    while k < len(stripped) and k < 9 and stripped[k].isdigit():
        k += 1
    if 0 < k and stripped[k:k + 2] in (". ", ") "):
        return depth, stripped[:k] + ".", stripped[k + 2:]
    return None


def parse(text, max_lines=5000, max_line=2000) -> list:
    if not isinstance(text, str):
        return []
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    truncated = len(lines) > max_lines
    lines = [_clip(l, max_line) for l in lines[:max_lines]]
    blocks = []
    para = []

    def end_para():
        if para:
            text = " ".join(p.strip() for p in para)
            if len(text) > MAX_PARA:      # keeps inline() scanning cheap
                text = text[:MAX_PARA] + "…"
            blocks.append(Block("para", 0, inline(text)))
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if s.startswith("```"):
            end_para()
            code = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            blocks.append(Block("code", 0, (("\n".join(code), frozenset({CODE})),)))
            i += 1
            continue
        if not s:
            end_para()
            i += 1
            continue
        if s.startswith("#"):
            k = len(s) - len(s.lstrip("#"))
            if k <= 6 and (len(s) == k or s[k] == " "):
                end_para()
                blocks.append(Block("heading", min(k, 3), inline(s[k:].strip().rstrip("#").strip())))
                i += 1
                continue
        li = _list_item(line)
        if li is not None:
            end_para()
            depth, marker, body = li
            blocks.append(Block("li", depth, inline(body.strip()), marker))
            i += 1
            continue
        para.append(line)
        i += 1
    end_para()
    if truncated:
        blocks.append(Block("para", 0, (("(truncated)", frozenset({I})),)))
    return blocks
