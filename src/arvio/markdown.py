"""Turn the text of a markdown block into a tree the page builds with DOM calls.

A subset of CommonMark plus GitHub tables and strikethrough: headings,
paragraphs, fenced code, block quotes, lists, rules, tables, emphasis, code
spans, links and hard line breaks. Raw HTML stays text. A link is kept only
for http, https and mailto; any other link stays as its source text. An image
becomes a link to the image, so the page never loads it.

Every text parses, in time linear in its length or close to it. Limits keep a
hostile item from costing much, on the server and in the page: quotes and
lists nested deeper than MAX_DEPTH, emphasis deeper than MAX_INLINE_DEPTH,
tables wider than MAX_COLUMNS, emphasis markers past MAX_DELIMS and table
cells past MAX_CELLS in one text are shown as text, and a text longer than
MAX_TEXT is one code block.

Block nodes: {"t": "p" | "h" | "pre" | "quote" | "ul" | "ol" | "hr" | "table"}.
Inline nodes: a string, or {"t": "em" | "strong" | "del" | "code" | "a" | "br"}.
"""

from __future__ import annotations

import bisect
import re
import string
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

MAX_DEPTH = 8
MAX_INLINE_DEPTH = 8
MAX_DELIMS = 1000
MAX_CELLS = 10_000
MAX_DEST = 2048
MAX_COLUMNS = 64
MAX_TEXT = 200_000
SCHEMES = ("http://", "https://", "mailto:")

FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*))?$")
RULE = re.compile(r" {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
QUOTE = re.compile(r" {0,3}> ?(.*)$")
LIST = re.compile(r"( {0,3})([-*+]|\d{1,9}[.)])( +|$)(.*)$")
DELIM_CELL = re.compile(r":?-+:?")
AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*)>")
EMAIL = re.compile(r"<([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+)>")
PUNCT = frozenset(string.punctuation)
IPV4 = re.compile(r"(?:0|[1-9]\d{0,2})(?:\.(?:0|[1-9]\d{0,2})){3}")
# Characters the page's URL() refuses in a host (WHATWG's forbidden host code
# points that urlsplit leaves in the hostname).
BAD_HOST = frozenset("<>\\^|%")


@dataclass
class _Budget:
    """What is left for one text: emphasis markers and table cells.

    Per text, not per paragraph: looking back for an emphasis opener costs
    the square of the markers in a paragraph, and the page builds a cell for
    every column of every row, so both must be bounded for the whole item.
    """

    delims: int = MAX_DELIMS
    cells: int = MAX_CELLS


def parse(text: str) -> list:
    """The block tree for a markdown text."""
    if len(text) > MAX_TEXT:
        return [{"t": "pre", "text": text}]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return _blocks([_expand_indent(line) for line in lines], 0, _Budget())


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


def _blocks(lines: list[str], depth: int, budget: _Budget) -> list:
    out: list = []
    para: list[str] = []

    def flush() -> None:
        if para:
            out.append({"t": "p", "c": inline("\n".join(para), budget)})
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
            text = _heading_text(heading.group(2) or "")
            out.append({"t": "h", "level": level, "c": inline(text, budget)})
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
            out.append({"t": "quote", "c": _blocks(inner, depth + 1, budget)})
            continue
        item = LIST.match(line)
        if item and depth < MAX_DEPTH and (not para or _interrupts(item)):
            flush()
            i = _list(lines, i, depth, out, budget)
            continue
        if i + 1 < n and "|" in line:
            table = _table(lines, i, budget)
            if table is not None:
                flush()
                node, i = table
                out.append(node)
                continue
        para.append(line.lstrip())
        i += 1
    flush()
    return out


def _heading_text(text: str) -> str:
    """A heading's text without its closing run of #, found without a regex.

    A regex for the closing run backtracks over every space before it.
    """
    text = text.rstrip(" \t")
    bare = text.rstrip("#")
    if not bare or bare[-1] in " \t":
        text = bare
    return text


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


def _list(lines: list[str], i: int, depth: int, out: list, budget: _Budget) -> int:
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
        items.append(_blocks(body, depth + 1, budget))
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


def _table(lines: list[str], i: int, budget: _Budget) -> tuple[dict, int] | None:
    """A table whose header is line i; None if line i + 1 is no delimiter row.

    Rows keep the cells they have, up to the header's count, and the page
    fills short rows, so each row costs the header's count of cells. The
    table ends where the text's cell budget runs out; later rows are text.
    """
    if _indent(lines[i + 1]) > 3:
        return None
    head = _cells(lines[i])
    delim = _cells(lines[i + 1])
    if len(head) != len(delim) or len(head) > MAX_COLUMNS:
        return None
    if not all(DELIM_CELL.fullmatch(d) for d in delim):
        return None
    if budget.cells < len(head):
        return None
    budget.cells -= len(head)
    align = []
    for d in delim:
        left, right = d.startswith(":"), d.endswith(":")
        align.append(
            "center" if left and right else "left" if left else "right" if right else ""
        )
    rows = []
    i += 2
    while i < len(lines) and lines[i].strip() and not _starts_block(lines[i]):
        if budget.cells < len(head):
            break
        budget.cells -= len(head)
        cells = _cells(lines[i])[: len(head)]
        rows.append([inline(c, budget) for c in cells])
        i += 1
    node = {
        "t": "table",
        "align": align,
        "head": [inline(c, budget) for c in head],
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


def inline(text: str, budget: _Budget, in_link: bool = False) -> list:
    """The inline nodes of one paragraph, heading or table cell."""
    return _clip(_emphasis(_tokens(text.strip(), budget, in_link)), 0)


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


def _tokens(s: str, budget: _Budget, in_link: bool) -> list:
    out: list = []
    buf: list[str] = []
    runs = _code_runs(s)
    pairs = None if in_link else _bracket_pairs(s)
    # Characters that failed link attempts may scan in all. Each [ may scan up
    # to MAX_DEST, so without a limit, "[a](" repeated costs MAX_DEST per [.
    scan = 4 * len(s) + MAX_DEST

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
        if (c == "[" or image) and pairs is not None and scan > 0:
            link, spent = _link(s, i + 1 if image else i, pairs, image, scan, budget)
            scan -= spent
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
            if usable and (can_open or can_close) and budget.delims > 0:
                text()
                out.append(_Delim(c, width, width, can_open, can_close))
                budget.delims -= 1
            else:
                buf.append(c * width)
            i += width
            continue
        buf.append(c)
        i += 1
    text()
    return out


def _link(
    s: str, start: int, pairs: dict[int, int], image: bool, scan: int, budget: _Budget
) -> tuple[tuple[dict, int] | None, int]:
    """A link [label](dest "title") whose [ is at start, or None if there is
    none; and how many characters it scanned, at most scan.

    A link to anything but http, https or mailto is no link: it stays text.
    """
    close = pairs.get(start)
    if close is None or s[close + 1 : close + 2] != "(":
        return None, 0
    begin = close + 2
    dest, k = _target(s, begin, min(len(s), begin + MAX_DEST, begin + scan))
    spent = k - begin + 1
    if dest is None:
        return None, spent
    href = _safe_href(re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", dest))
    if href is None:
        return None, spent
    label = s[start + 1 : close]
    kids = inline(label, budget, in_link=True) if label.strip() else [href]
    if image:
        kids = ["Image: ", *kids]
    return ({"t": "a", "href": href, "c": kids}, k + 1), spent


def _target(s: str, k: int, n: int) -> tuple[str | None, int]:
    """The destination of a link whose ( is just before k, scanning no further
    than n, and where the scan stopped: at the closing ) if there is one."""
    while k < n and s[k] in " \t\n":
        k += 1
    if k < n and s[k] == "<":
        end = s.find(">", k + 1, n)
        if end == -1 or "\n" in s[k + 1 : end]:
            return None, n if end == -1 else end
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
        return None, min(k, n)
    return dest, k


def _safe_href(dest: str) -> str | None:
    """The link if it is http, https or mailto and well formed, else None.

    The page checks again with URL(). A link it would refuse stays text here
    too: a bad port, a host with a character URL() forbids, or a host that
    ends in a number but is no plain IPv4 address (URL() would read it as
    one and fail).
    """
    href = dest.strip()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in href):
        return None
    if not href.lower().startswith(SCHEMES):
        return None
    try:
        parts = urlsplit(href)
        parts.port  # noqa: B018 (raises ValueError on a bad port)
    except ValueError:
        return None
    if parts.scheme in ("http", "https"):
        host = parts.hostname
        if not host or any(c in BAD_HOST for c in host):
            return None
        last = host.rstrip(".").rsplit(".", 1)[-1]
        if ":" not in host and (last.isdigit() or last.lower().startswith("0x")):
            if not IPV4.fullmatch(host) or max(map(int, host.split("."))) > 255:
                return None
    return href


def _emphasis(tokens: list) -> list:
    """Pair * _ and ~~ runs into em, strong and del (CommonMark's rules).

    Plain tokens between two runs are kept together as one list, so looking
    back for an opener costs the number of runs, not the number of tokens.
    """
    seq: list = []
    for t in tokens:
        if isinstance(t, _Delim):
            seq.append(t)
        elif seq and isinstance(seq[-1], list):
            seq[-1].append(t)
        else:
            seq.append([t])
    k = 0
    while k < len(seq):
        closer = seq[k]
        if not isinstance(closer, _Delim) or not closer.can_close:
            k += 1
            continue
        j = k - 1
        while j >= 0:
            o = seq[j]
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
                seq[k] = [closer.text()]
            k += 1
            continue
        opener = seq[j]
        use = 2 if opener.n >= 2 and closer.n >= 2 else 1
        kind = "del" if closer.ch == "~" else "strong" if use == 2 else "em"
        node = {"t": kind, "c": _flat(seq[j + 1 : k])}
        opener.n -= use
        closer.n -= use
        seq[j + 1 : k] = [[node]]
        k = j + 2
        if opener.n == 0:
            del seq[j]
            k -= 1
        if closer.n == 0:
            del seq[k]
    return _flat(seq)


def _flat(seq: list) -> list:
    """Inline nodes from runs and lists of tokens; a run left over is text."""
    return _merge(
        t for part in seq for t in (part if isinstance(part, list) else [part.text()])
    )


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
