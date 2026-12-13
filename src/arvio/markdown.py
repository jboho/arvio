"""Turn the text of a markdown block into a tree the page builds with DOM calls.

A subset of CommonMark plus GitHub tables and strikethrough: headings,
paragraphs, fenced code, block quotes, lists, rules, tables, emphasis, code
spans, links and hard line breaks. Raw HTML stays text. A link is kept only
for http, https and mailto; any other link stays as its source text. An image
becomes a link to the image, so the page never loads it.

Every text parses. Limits keep a hostile item from costing much: quotes and
lists nested deeper than MAX_DEPTH, and emphasis deeper than MAX_INLINE_DEPTH,
are shown as text.

Block nodes: {"t": "p" | "h" | "pre" | "quote" | "ul" | "ol" | "hr" | "table"}.
Inline nodes: a string, or {"t": "em" | "strong" | "del" | "code" | "a" | "br"}.
"""

from __future__ import annotations

import bisect
import re
import string
import unicodedata
from dataclasses import dataclass

MAX_DEPTH = 8
MAX_INLINE_DEPTH = 8
MAX_DELIMS = 1000
MAX_DEST = 2048
SCHEMES = ("http://", "https://", "mailto:")

FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
RULE = re.compile(r" {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
QUOTE = re.compile(r" {0,3}> ?(.*)$")
LIST = re.compile(r"( {0,3})([-*+]|\d{1,9}[.)])( +|$)(.*)$")
TABLE_DELIM = re.compile(
    r" {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$"
)
AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*)>")
EMAIL = re.compile(r"<([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+)>")
PUNCT = frozenset(string.punctuation)


def parse(text: str) -> list:
    """The block tree for a markdown text."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return _blocks([_expand_indent(line) for line in lines], 0)


def _expand_indent(line: str) -> str:
    """Tabs in the indent count as 4 columns; tabs inside the line are kept."""
    body = line.lstrip(" \t")
    return line[: len(line) - len(body)].expandtabs(4) + body


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _starts_block(line: str) -> bool:
    return bool(
        FENCE.match(line)
        or HEADING.match(line)
        or RULE.match(line)
        or QUOTE.match(line)
        or LIST.match(line)
    )


def _blocks(lines: list[str], depth: int) -> list:
    out: list = []
    para: list[str] = []

    def flush() -> None:
        if para:
            out.append({"t": "p", "c": inline("\n".join(para))})
            para.clear()

    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            flush()
            i += 1
            continue
        fence = FENCE.match(line)
        if fence and not (fence.group(1)[0] == "`" and "`" in fence.group(2)):
            flush()
            i = _code(lines, i, fence.group(1), out)
            continue
        if heading := HEADING.match(line):
            flush()
            level = len(heading.group(1))
            out.append({"t": "h", "level": level, "c": inline(heading.group(2) or "")})
            i += 1
            continue
        if RULE.match(line):
            flush()
            out.append({"t": "hr"})
            i += 1
            continue
        if QUOTE.match(line) and depth < MAX_DEPTH:
            flush()
            inner = []
            while i < n and (m := QUOTE.match(lines[i])):
                inner.append(m.group(1))
                i += 1
            out.append({"t": "quote", "c": _blocks(inner, depth + 1)})
            continue
        item = LIST.match(line)
        if item and depth < MAX_DEPTH and (not para or _interrupts(item)):
            flush()
            i = _list(lines, i, depth, out)
            continue
        if i + 1 < n and "|" in line and TABLE_DELIM.match(lines[i + 1]):
            table = _table(lines, i)
            if table is not None:
                flush()
                node, i = table
                out.append(node)
                continue
        para.append(line.lstrip())
        i += 1
    flush()
    return out


def _code(lines: list[str], i: int, fence: str, out: list) -> int:
    """A fenced code block from line i; returns the line after its close."""
    indent = _indent(lines[i])
    close = re.compile(rf" {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
    body = []
    i += 1
    while i < len(lines) and not close.match(lines[i]):
        line = lines[i]
        body.append(line[min(indent, _indent(line)) :])
        i += 1
    out.append({"t": "pre", "text": "\n".join(body)})
    return i + 1


def _interrupts(item: re.Match) -> bool:
    """A list starts inside a paragraph only with content and, if numbered, at 1."""
    marker, content = item.group(2), item.group(4)
    if not content.strip():
        return False
    return marker in "-*+" or int(marker[:-1]) == 1


def _list(lines: list[str], i: int, depth: int, out: list) -> int:
    first = LIST.match(lines[i])
    marker = first.group(2)
    ordered = marker[-1] in ".)"
    items = []
    n = len(lines)
    while i < n:
        m = LIST.match(lines[i])
        if not m or m.group(2)[-1] != marker[-1] or RULE.match(lines[i]):
            break
        lead, mark, gap, content = m.groups()
        width = len(lead) + len(mark)
        if not gap or len(gap) > 4:
            # An empty first line, or content far to the right: the item's
            # content starts one space after the marker.
            indent = width + 1
            content = lines[i][indent:]
        else:
            indent = width + len(gap)
        body = [content]
        i += 1
        while i < n:
            line = lines[i]
            if not line.strip():
                body.append("")
            elif _indent(line) >= indent:
                body.append(line[indent:])
            elif body[-1].strip() and not _starts_block(line):
                body.append(line.lstrip())
            else:
                break
            i += 1
        items.append(_blocks(body, depth + 1))
    if ordered:
        out.append({"t": "ol", "start": int(marker[:-1]), "items": items})
    else:
        out.append({"t": "ul", "items": items})
    return i


def _cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    # \| is a pipe inside a cell, in code spans too (GitHub's rule).
    cells, cell, k = [], [], 0
    while k < len(s):
        if s[k] == "\\" and k + 1 < len(s):
            cell.append("|" if s[k + 1] == "|" else s[k : k + 2])
            k += 2
            continue
        if s[k] == "|":
            cells.append("".join(cell).strip())
            cell = []
        else:
            cell.append(s[k])
        k += 1
    cells.append("".join(cell).strip())
    return cells


def _table(lines: list[str], i: int) -> tuple[dict, int] | None:
    head = _cells(lines[i])
    delim = _cells(lines[i + 1])
    if len(head) != len(delim):
        return None
    align = []
    for d in delim:
        left, right = d.startswith(":"), d.endswith(":")
        align.append(
            "center" if left and right else "left" if left else "right" if right else ""
        )
    rows = []
    i += 2
    while i < len(lines) and lines[i].strip() and not _starts_block(lines[i]):
        cells = (_cells(lines[i]) + [""] * len(head))[: len(head)]
        rows.append([inline(c) for c in cells])
        i += 1
    node = {
        "t": "table",
        "align": align,
        "head": [inline(c) for c in head],
        "rows": rows,
    }
    return node, i


# Inline


@dataclass
class _Delim:
    ch: str
    n: int
    orig: int
    can_open: bool
    can_close: bool

    def text(self) -> str:
        return self.ch * self.n


def _is_space(c: str) -> bool:
    return c.isspace()


def _is_punct(c: str) -> bool:
    return c in PUNCT or unicodedata.category(c)[0] in "PS"


def inline(text: str, in_link: bool = False) -> list:
    """The inline nodes of one paragraph, heading or table cell."""
    return _clip(_emphasis(_tokens(text.strip(), in_link)), 0)


def _run(s: str, i: int) -> int:
    """How many times the character at i repeats from i on."""
    k = i
    while k < len(s) and s[k] == s[i]:
        k += 1
    return k - i


def _code_runs(s: str) -> dict[int, list[int]]:
    """Start of every backtick run, by run length."""
    runs: dict[int, list[int]] = {}
    for m in re.finditer(r"`+", s):
        runs.setdefault(len(m.group(0)), []).append(m.start())
    return runs


def _bracket_pairs(s: str) -> dict[int, int]:
    """The ] that closes each [, skipping escaped ones."""
    pairs, stack, k = {}, [], 0
    while k < len(s):
        c = s[k]
        if c == "\\":
            k += 2
            continue
        if c == "[":
            stack.append(k)
        elif c == "]" and stack:
            pairs[stack.pop()] = k
        k += 1
    return pairs


def _tokens(s: str, in_link: bool) -> list:
    out: list = []
    buf: list[str] = []
    runs = _code_runs(s)
    pairs = None if in_link else _bracket_pairs(s)
    delims = 0

    def text() -> None:
        if buf:
            out.append("".join(buf))
            buf.clear()

    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "\n":
                text()
                out.append({"t": "br"})
                i += 2
                continue
            if nxt in PUNCT:
                buf.append(nxt)
                i += 2
                continue
        if c == "\n":
            end = len(buf)
            while end and buf[end - 1] == " ":
                end -= 1
            hard = len(buf) - end >= 2
            del buf[end:]
            if hard:
                text()
                out.append({"t": "br"})
            else:
                buf.append("\n")
            i += 1
            continue
        if c == "`":
            width = _run(s, i)
            starts = runs.get(width, [])
            k = bisect.bisect_right(starts, i)
            if k < len(starts):
                close = starts[k]
                code = s[i + width : close].replace("\n", " ")
                if len(code) >= 2 and code[0] == code[-1] == " " and code.strip():
                    code = code[1:-1]
                text()
                out.append({"t": "code", "text": code})
                i = close + width
            else:
                buf.append("`" * width)
                i += width
            continue
        if c == "<" and not in_link:
            m = AUTOLINK.match(s, i)
            href = m and _safe_href(m.group(1))
            if not href and (e := EMAIL.match(s, i)):
                m, href = e, "mailto:" + e.group(1)
            if href:
                text()
                out.append({"t": "a", "href": href, "c": [m.group(1)]})
                i = m.end()
                continue
        image = c == "!" and s[i + 1 : i + 2] == "["
        if (c == "[" or image) and pairs is not None:
            link = _link(s, i + 1 if image else i, pairs, image)
            if link is not None:
                node, i = link
                text()
                out.append(node)
                continue
        if c in "*_~":
            width = _run(s, i)
            before = s[i - 1] if i else " "
            after = s[i + width] if i + width < n else " "
            left = not _is_space(after) and (
                not _is_punct(after) or _is_space(before) or _is_punct(before)
            )
            right = not _is_space(before) and (
                not _is_punct(before) or _is_space(after) or _is_punct(after)
            )
            if c == "_":
                can_open = left and (not right or _is_punct(before))
                can_close = right and (not left or _is_punct(after))
            else:
                can_open, can_close = left, right
            usable = c != "~" or width == 2
            if usable and (can_open or can_close) and delims < MAX_DELIMS:
                text()
                out.append(_Delim(c, width, width, can_open, can_close))
                delims += 1
            else:
                buf.append(c * width)
            i += width
            continue
        buf.append(c)
        i += 1
    text()
    return out


def _link(
    s: str, start: int, pairs: dict[int, int], image: bool
) -> tuple[dict, int] | None:
    """A link [label](dest "title") whose [ is at start; None if there is none.

    A link to anything but http, https or mailto is no link: it stays text.
    """
    close = pairs.get(start)
    if close is None or s[close + 1 : close + 2] != "(":
        return None
    k = close + 2
    n = min(len(s), k + MAX_DEST)
    while k < n and s[k] in " \t\n":
        k += 1
    if k < n and s[k] == "<":
        end = s.find(">", k + 1, n)
        if end == -1 or "\n" in s[k + 1 : end]:
            return None
        dest, k = s[k + 1 : end], end + 1
    else:
        begin, parens = k, 0
        while k < n and not s[k].isspace() and ord(s[k]) >= 32:
            if s[k] == "\\" and k + 1 < n:
                k += 2
                continue
            if s[k] == "(":
                parens += 1
            elif s[k] == ")":
                if parens == 0:
                    break
                parens -= 1
            k += 1
        dest = s[begin:k]
    while k < n and s[k] in " \t\n":
        k += 1
    if k < n and s[k] in "\"'(":
        quote = ")" if s[k] == "(" else s[k]
        k += 1
        while k < n and s[k] != quote:
            k += 2 if s[k] == "\\" else 1
        k += 1
        while k < n and s[k] in " \t\n":
            k += 1
    if k >= n or s[k] != ")":
        return None
    href = _safe_href(re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", dest))
    if href is None:
        return None
    label = s[start + 1 : close]
    kids = inline(label, in_link=True) if label.strip() else [href]
    if image:
        kids = ["Image: ", *kids]
    return {"t": "a", "href": href, "c": kids}, k + 1


def _safe_href(dest: str) -> str | None:
    href = dest.strip()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in href):
        return None
    return href if href.lower().startswith(SCHEMES) else None


def _emphasis(tokens: list) -> list:
    """Pair * _ and ~~ runs into em, strong and del (CommonMark's rules)."""
    k = 0
    while k < len(tokens):
        closer = tokens[k]
        if not isinstance(closer, _Delim) or not closer.can_close:
            k += 1
            continue
        j = k - 1
        while j >= 0:
            o = tokens[j]
            if isinstance(o, _Delim) and o.ch == closer.ch and o.can_open and o.n:
                odd = (o.can_close or closer.can_open) and (
                    (o.orig + closer.orig) % 3 == 0
                    and not (o.orig % 3 == 0 and closer.orig % 3 == 0)
                )
                if closer.ch == "~" or not odd:
                    break
            j -= 1
        if j < 0:
            if not closer.can_open:
                tokens[k] = closer.text()
            k += 1
            continue
        opener = tokens[j]
        use = 2 if opener.n >= 2 and closer.n >= 2 else 1
        kind = "del" if closer.ch == "~" else "strong" if use == 2 else "em"
        node = {"t": kind, "c": _merge(_as_text(t) for t in tokens[j + 1 : k])}
        opener.n -= use
        closer.n -= use
        tokens[j + 1 : k] = [node]
        k = j + 2
        if opener.n == 0:
            del tokens[j]
            k -= 1
        if closer.n == 0:
            del tokens[k]
    return _merge(_as_text(t) for t in tokens)


def _as_text(token):
    return token.text() if isinstance(token, _Delim) else token


def _merge(tokens) -> list:
    out: list = []
    for t in tokens:
        if isinstance(t, str):
            if not t:
                continue
            if out and isinstance(out[-1], str):
                out[-1] += t
                continue
        out.append(t)
    return out


def _clip(nodes: list, depth: int) -> list:
    """Replace emphasis nested deeper than MAX_INLINE_DEPTH with its text."""
    out = []
    for node in nodes:
        if isinstance(node, dict) and "c" in node:
            if depth >= MAX_INLINE_DEPTH:
                node = _plain(node)
            else:
                node = {**node, "c": _clip(node["c"], depth + 1)}
        out.append(node)
    return _merge(out)


def _plain(node: dict) -> str:
    """The text of a node and everything in it, without recursion."""
    parts, stack = [], [node]
    while stack:
        top = stack.pop()
        if isinstance(top, str):
            parts.append(top)
        elif top.get("t") == "br":
            parts.append("\n")
        elif "text" in top:
            parts.append(top["text"])
        else:
            stack.extend(reversed(top.get("c", [])))
    return "".join(parts)
