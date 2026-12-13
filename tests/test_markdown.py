import json
import time

import pytest

from arvio.markdown import (
    MAX_CELLS,
    MAX_COLUMNS,
    MAX_DELIMS,
    MAX_DEPTH,
    MAX_INLINE_DEPTH,
    MAX_TEXT,
    parse,
)


def para(text):
    """The inline nodes of a text that parses to one paragraph."""
    tree = parse(text)
    assert len(tree) == 1 and tree[0]["t"] == "p", tree
    return tree[0]["c"]


def page_cells(value):
    """The table cells the page builds: every row gets the header's count."""
    if isinstance(value, dict):
        own = (
            len(value["head"]) * (1 + len(value["rows"]))
            if value.get("t") == "table"
            else 0
        )
        return own + sum(map(page_cells, value.values()))
    if isinstance(value, list):
        return sum(map(page_cells, value))
    return 0


def depth(value):
    if isinstance(value, dict):
        return 1 + max(map(depth, value.values()), default=0)
    if isinstance(value, list):
        return 1 + max(map(depth, value), default=0)
    return 0


# Blocks


def test_headings_with_and_without_closing_hashes():
    assert parse("# One\n###### Six ##") == [
        {"t": "h", "level": 1, "c": ["One"]},
        {"t": "h", "level": 6, "c": ["Six"]},
    ]


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("## a ##   ", ["a"]),
        ("# a#", ["a#"]),
        ("# a \\#", ["a #"]),
        ("### ###", []),
        ("#", []),
        ("# a  #  b", ["a  #  b"]),
    ],
)
def test_heading_text_and_its_closing_run(text, want):
    assert parse(text)[0]["c"] == want


def test_a_hash_with_no_space_is_text():
    assert para("#hashtag") == ["#hashtag"]


def test_paragraphs_split_on_blank_lines_and_keep_soft_breaks():
    assert parse("one\ntwo\n\nthree") == [
        {"t": "p", "c": ["one\ntwo"]},
        {"t": "p", "c": ["three"]},
    ]


@pytest.mark.parametrize("text", ["a  \nb", "a\\\nb"])
def test_hard_line_breaks(text):
    assert para(text) == ["a", {"t": "br"}, "b"]


def test_fenced_code_keeps_its_text_as_is():
    text = "```python\nif x < 1:\n    print('<b>*hi*</b>')\n```"
    assert parse(text) == [
        {"t": "pre", "text": "if x < 1:\n    print('<b>*hi*</b>')"},
    ]


def test_an_unclosed_fence_runs_to_the_end():
    assert parse("~~~\na\nb") == [{"t": "pre", "text": "a\nb"}]


def test_a_shorter_fence_does_not_close_a_longer_one():
    assert parse("````\n```\n````") == [{"t": "pre", "text": "```"}]


def test_nested_quotes():
    assert parse("> a\n>> b") == [
        {
            "t": "quote",
            "c": [
                {"t": "p", "c": ["a"]},
                {"t": "quote", "c": [{"t": "p", "c": ["b"]}]},
            ],
        }
    ]


def test_bullet_list_with_a_nested_numbered_list():
    assert parse("- a\n- b\n  1. c\n  2. d") == [
        {
            "t": "ul",
            "items": [
                [{"t": "p", "c": ["a"]}],
                [
                    {"t": "p", "c": ["b"]},
                    {
                        "t": "ol",
                        "start": 1,
                        "items": [[{"t": "p", "c": ["c"]}], [{"t": "p", "c": ["d"]}]],
                    },
                ],
            ],
        }
    ]


def test_numbered_list_keeps_its_start():
    assert parse("7) x\n8) y")[0]["start"] == 7


def test_a_new_bullet_character_starts_a_new_list():
    assert [b["t"] for b in parse("- a\n* b")] == ["ul", "ul"]


def test_only_a_list_from_1_interrupts_a_paragraph():
    assert parse("In\n2019. was a year") == [{"t": "p", "c": ["In\n2019. was a year"]}]
    assert [b["t"] for b in parse("Steps:\n1. go")] == ["p", "ol"]


def test_a_lazy_line_continues_a_list_item():
    assert parse("- a\nb") == [{"t": "ul", "items": [[{"t": "p", "c": ["a\nb"]}]]}]


@pytest.mark.parametrize("text", ["---", "* * *", "___"])
def test_rules(text):
    assert parse(text) == [{"t": "hr"}]


def test_table_with_alignment_and_short_rows():
    text = "| a | b | c |\n|:--|:-:|--:|\n| 1 | 2 |\n| x \\| y | `p\\|q` | 3 | extra |"
    assert parse(text) == [
        {
            "t": "table",
            "align": ["left", "center", "right"],
            "head": [["a"], ["b"], ["c"]],
            "rows": [
                [["1"], ["2"]],
                [["x | y"], [{"t": "code", "text": "p|q"}], ["3"]],
            ],
        }
    ]


def test_a_delimiter_row_that_does_not_match_the_header_is_no_table():
    assert parse("a | b\n---")[0]["t"] == "p"
    assert parse("a | b\n--- | -x-")[0]["t"] == "p"
    assert parse("a | b\n    --- | ---")[0]["t"] == "p"


def test_a_table_wider_than_the_limit_is_text():
    cols = MAX_COLUMNS + 1
    assert parse("|".join("a" * cols) + "\n" + "|".join(["-"] * cols))[0]["t"] == "p"
    assert (
        parse("|".join("a" * MAX_COLUMNS) + "\n" + "|".join(["-"] * MAX_COLUMNS))[0][
            "t"
        ]
        == "table"
    )


def test_a_text_longer_than_the_limit_is_one_code_block():
    text = "*a* " * (MAX_TEXT // 4 + 1)
    assert parse(text) == [{"t": "pre", "text": text}]


def test_text_and_crlf_line_ends():
    assert parse("a\r\nb\r\n\r\nc") == parse("a\nb\n\nc")


# Inline


def test_emphasis_strong_and_strikethrough():
    assert para("*a* **b** ***c*** ~~d~~") == [
        {"t": "em", "c": ["a"]},
        " ",
        {"t": "strong", "c": ["b"]},
        " ",
        {"t": "em", "c": [{"t": "strong", "c": ["c"]}]},
        " ",
        {"t": "del", "c": ["d"]},
    ]


def test_underscores_inside_words_are_not_emphasis():
    assert para("snake_case_name and __init__") == [
        "snake_case_name and ",
        {"t": "strong", "c": ["init"]},
    ]


def test_a_single_tilde_is_text():
    assert para("~5 minutes ~ ok") == ["~5 minutes ~ ok"]


def test_strong_inside_em():
    assert para("*a **b** c*") == [
        {"t": "em", "c": ["a ", {"t": "strong", "c": ["b"]}, " c"]}
    ]


def test_unmatched_stars_stay():
    assert para("2 * 3 = 6 and *open") == ["2 * 3 = 6 and *open"]


def test_code_spans_win_over_emphasis():
    assert para("`*not em*` and ``a ` b``") == [
        {"t": "code", "text": "*not em*"},
        " and ",
        {"t": "code", "text": "a ` b"},
    ]


def test_backslash_escapes():
    assert para(r"\*a\* \[b\] \q") == ["*a* [b] \\q"]


def test_raw_html_stays_text():
    assert para("<script>alert(1)</script> & <b>x</b>") == [
        "<script>alert(1)</script> & <b>x</b>"
    ]


@pytest.mark.parametrize(
    "href",
    [
        "https://example.com/a_(b)?q=1",
        "http://example.com",
        "mailto:sam@example.com",
        "HTTPS://EXAMPLE.COM",
        "http://192.168.0.1:8080/x",
        "https://[::1]:8443/",
        "https://b\u00fccher.example/",
    ],
)
def test_links_to_allowed_schemes(href):
    assert para(f'[go *now*]({href} "title")') == [
        {"t": "a", "href": href, "c": ["go ", {"t": "em", "c": ["now"]}]}
    ]


@pytest.mark.parametrize(
    "text",
    [
        "[x](javascript:alert(1))",
        "[x](JavaScript:alert(1))",
        "[x](data:text/html,hi)",
        "[x](vbscript:msgbox)",
        "[x](/relative/path)",
        "[x](file:///etc/passwd)",
        "[x](<java script:alert(1)>)",
        "[x](http://a.example:99999)",
        "[x](http://[::1)",
        "[x](http:/no-host)",
        "[x](http:///x)",
        "[x](http://:80/)",
        "[x](http://u@/)",
        "[x](http://999.999.999.999/)",
        "[x](http://a.1/)",
        "[x](http://0x7f.1/)",
        "[x](http://a|b/)",
        "[x](http://a^b/)",
        "[x](http://a%41b/)",
        "<javascript:alert(1)>",
    ],
)
def test_other_links_stay_as_their_source_text(text):
    assert para(text) == [text]


def test_autolinks():
    assert para("<https://a.example/x> <sam@example.com>") == [
        {"t": "a", "href": "https://a.example/x", "c": ["https://a.example/x"]},
        " ",
        {"t": "a", "href": "mailto:sam@example.com", "c": ["sam@example.com"]},
    ]


def test_an_image_becomes_a_link_and_is_never_loaded():
    assert para("![a map](https://example.com/map.png)") == [
        {"t": "a", "href": "https://example.com/map.png", "c": ["Image: a map"]}
    ]


def test_no_link_inside_a_link():
    # CommonMark would keep the inner link instead; either way there is one.
    assert para("[a [b](https://b.example)](https://a.example)") == [
        {"t": "a", "href": "https://a.example", "c": ["a [b](https://b.example)"]}
    ]


def test_brackets_without_a_link_stay():
    assert para("[1] and [x] (y)") == ["[1] and [x] (y)"]


# Limits


def test_quotes_deeper_than_the_limit_are_text():
    tree = parse("> " * (MAX_DEPTH + 3) + "deep")
    node, levels = tree, 0
    while node and node[0]["t"] == "quote":
        node, levels = node[0]["c"], levels + 1
    assert levels == MAX_DEPTH
    assert node == [{"t": "p", "c": ["> > > deep"]}]


def test_emphasis_deeper_than_the_limit_is_text():
    n = MAX_INLINE_DEPTH + 5
    nodes, levels = para("*a " * n + "x" + "*" * n), 0
    while isinstance(nodes[-1], dict):
        assert nodes[-1]["t"] == "em"
        nodes, levels = nodes[-1]["c"], levels + 1
    assert levels == MAX_INLINE_DEPTH
    # The levels past the limit become their text, without the * markers.
    assert nodes == ["a " * (n - MAX_INLINE_DEPTH + 1) + "x"]


def test_emphasis_markers_past_the_limit_for_the_text_stay_text():
    tree = parse("\n\n".join(["*a*"] * (MAX_DELIMS // 2 + 1)))
    assert tree[MAX_DELIMS // 2 - 1] == {"t": "p", "c": [{"t": "em", "c": ["a"]}]}
    assert tree[-1] == {"t": "p", "c": ["*a*"]}


def test_table_rows_past_the_cell_limit_for_the_text_are_text():
    rows = MAX_CELLS // 2 - 1
    tree = parse("a|b\n-|-\n" + "x|y\n" * (rows + 3))
    assert tree[0]["t"] == "table" and len(tree[0]["rows"]) == rows
    assert tree[1] == {"t": "p", "c": ["x|y\nx|y\nx|y"]}
    assert parse("a|b\n-|-\n" * (MAX_CELLS // 2 + 1))[-1]["t"] == "p"


@pytest.mark.parametrize(
    "text",
    [
        "*a " * 50_000,
        "[" * 100_000,
        "](" * 50_000,
        "".join("`" * (k % 50 + 1) + "x" for k in range(7_000)),
        "> " * 5_000 + "x",
        "\n".join("  " * k + "- x" for k in range(400)),
        "*" * 5_000 + "x" + "*" * 5_000,
        "| a " * 5_000 + "|\n" + "|---" * 5_000 + "|",
        "# x" + " " * 100_000 + "y",
        "a|b\n-" + " " * 100_000 + "x",
        "[a](" * 45_000,
        "![a](" * 35_000,
        "[a](<" * 35_000,
        "[a](x '" * 25_000,
        "`x` " * 45_000 + " a*" * 1_000,
        "|".join("h" * MAX_COLUMNS)
        + "\n"
        + "|".join(["-"] * MAX_COLUMNS)
        + "\n"
        + "x\n" * 50_000,
        "\n\n".join(["a_ " * 1_000] * 66),
        "\n\n".join(["a~~ " * 1_000] * 49),
        "\n".join(["| a_ " * 60 + "|", "|-" * 60 + "|"] + ["| a_ " * 60 + "|"] * 600),
    ],
)
def test_hostile_text_parses_fast_and_stays_shallow(text):
    began = time.perf_counter()
    tree = parse(text)
    size = len(json.dumps(tree))
    assert time.perf_counter() - began < 2
    assert len(text) <= MAX_TEXT and tree[0]["t"] != "pre"
    assert depth(tree) < 60
    assert size < 10 * len(text) + 1_000
    assert page_cells(tree) <= MAX_CELLS
