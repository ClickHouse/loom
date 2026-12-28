"""The Markdown page helper: links outside fences, GitHub anchors and docs-site ids."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.markdown_links import anchors, bare_angles, links, site_ids

PAGE = """# Install

## Install

## The <code>loom</code> CLI

[guide](./guide.md) and ![logo](./logo.png) and [titled](./t.md "Title")

```sh
[not a link](./fenced.md)
```
"""


def test_a_repeated_heading_gets_a_numbered_anchor_and_html_is_dropped(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(PAGE)
    assert anchors(page) == {"install", "install-1", "the-loom-cli"}


def test_links_skip_images_and_fenced_code(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(PAGE)
    assert links(page) == ["./guide.md", "./t.md"]


def test_site_ids_are_the_docs_site_ids() -> None:
    # The expected ids are github-slugger's and `procedureHeadingId`'s output for these
    # headings: a step drops the underscore that github-slugger keeps, and the site renders
    # a link as its label, an autolink as its URL, emphasis without its markers, an entity
    # decoded and an escaped character as itself before github-slugger slugs the text.
    headings = [
        (1, "Guide"),
        (2, "1. Set `max_rows`"),
        (2, "2. Run it"),
        (2, "The write → derive loop"),
        (3, "Café & `Option<T>`"),
        (2, "A"),
        (2, "A"),
        (2, "A-1"),
        (2, "3. Set `max_rows`"),
        (2, "See [the roles](roles.md)"),
        (2, "The _quick_ path"),
        (2, "A &amp; B"),
        (2, "See <https://example.com>"),
        (2, "Option\\<T\\>"),
        (2, "The \\_quick\\_ path"),
        (2, "Write to <support@example.com>"),
    ]
    assert site_ids(headings) == [
        None,
        "1-set-maxrows",
        "2-run-it",
        "the-write--derive-loop",
        "café--optiont",
        "a",
        "a-1",
        "a-1-1",
        "3-set-max_rows",
        "see-the-roles",
        "the-quick-path",
        "a--b",
        "see-httpsexamplecom",
        "optiont",
        "the-_quick_-path",
        "write-to-supportexamplecom",
    ]


ANGLES = """---
description: Install Loom in <5 minutes.
---

# Install <version>

Send <name>, then <source URI> or <report_id>, while depth<=3 and <5 remain, or a <
b holds: 1 < 2. <a id="here"></a> breaks<br>here <!-- a <note> -->, at
<https://example.com>, as `--org <org>`, as a span that `wraps <its>
line` before <time>, as \\<escaped> and as &lt;entity>.

| Flag | Meaning |
| --- | --- |
| `--all` | |
| `--to <ns>` | Moves to <ns> |

```bash
loom --org <org>
```

    loom --org <org>

<div class="note">
<detail> or <!-- a <hidden>
one --> or a < b
</div>
"""


def test_bare_angles_are_the_placeholders_and_comparisons_outside_code() -> None:
    assert bare_angles(ANGLES) == [
        (5, "<version>"),
        (7, "<name>"),
        (7, "<source URI>"),
        (7, "<report_id>"),
        (7, "<=3"),
        (7, "<5"),
        (10, "<time>"),
        (15, "<ns>"),
        (21, "<org>"),
        (24, "<detail>"),
    ]


@pytest.mark.parametrize(
    ("page", "bare"),
    [
        pytest.param("Fewer than <\n", [(1, "<")], id="at the end of a paragraph"),
        pytest.param("Fewer than <*n* or <`n`.\n", [(1, "<*n*"), (1, "<`n`.")], id="before markup"),
        pytest.param("Fewer than <\nthis, or <  \nthat.\n", [], id="before a line break"),
        pytest.param("An open <a href, or <br.\n", [(1, "<a"), (1, "<br.")], id="no tag"),
        pytest.param(
            "An open <a href, or <name>.\n",
            [(1, "<a"), (1, "<name>")],
            id="no tag runs over the next one",
        ),
        pytest.param(
            "Send <agent> on <branch>, per <divider>.\n",
            [(1, "<agent>"), (1, "<branch>"), (1, "<divider>")],
            id="an element's name ends at white space or the bracket",
        ),
        pytest.param("A <BR>, a <br/> and a <br />.\n", [(1, "<BR>")], id="a tag as written"),
        pytest.param("SQL <-> C++, a <- b.\n", [(1, "<->"), (1, "<-")], id="an arrow"),
        pytest.param("With 1<2<3.\n", [(1, "<2"), (1, "<3.")], id="one glued to the next"),
        pytest.param(
            "Connect to <host:port> as <user@host:port>.\n",
            [(1, "<host:port>"), (1, "<user@host:port>")],
            id="no autolink of a web or mail address",
        ),
        pytest.param(
            "<https://example.com/a%20b>, <http://e.co>, <mailto:t@e.co>, <t@e.co>\nor <name>.\n",
            [(2, "<name>")],
            id="an autolink of a web or mail address",
        ),
        pytest.param(
            "Write \\<name> or &lt;name&gt;, not \\`<name>\\`.\n", [(1, "<name>")], id="an escape"
        ),
        pytest.param("![the <shot> view](shot.png)\n", [(1, "<shot>")], id="an image's label"),
        pytest.param(
            "![fewer than <](shot.png)\nnext line.\n",
            [(1, "<](shot.png)")],
            id="the end of an image's label",
        ),
        pytest.param(
            "![a ![b <x>](y.png)](z.png)\n", [(1, "<x>")], id="an image in an image's label"
        ),
        pytest.param(
            "Run `loom <id>`\n<id> names it, as ` a `` <b> `` c `\n<b> does.\n",
            [(2, "<id>"), (3, "<b>")],
            id="on the line after a code span that holds the same",
        ),
        pytest.param(
            "| A | B | C |\n| --- | --- | --- |\n| `a | <b>` | `a \\| <c>` |\n",
            [(3, "<b>")],
            id="a table cell ends a code span at a pipe",
        ),
        pytest.param(
            "| A |\n| --- |\n| x | <name> |\n\nAfter <it>.\n",
            [(3, "<name>"), (5, "<it>")],
            id="a table cell past the header's columns",
        ),
        pytest.param(
            "| A | B |\n| --- | --- |\n| `a | <b>` | `a \\| <c>` <d> |\n",
            [(3, "<b>"), (3, "<d>")],
            id="an escaped pipe in a cell past the header's columns",
        ),
        pytest.param(
            '<div>\n<a href="x.md">guide</a><name>\n`<code>`\n</div><port>\n',
            [(2, "<name>"), (3, "<code>"), (4, "<port>")],
            id="an HTML block holds no code span, and a tag ends at its bracket",
        ),
        pytest.param(
            "---\ntitle: x\n---\n\nBefore <one>.\n\n---\n\nBetween <two>.\n\n---\n\nAfter <three>.\n",
            [(5, "<one>"), (9, "<two>"), (13, "<three>")],
            id="a thematic break after front matter",
        ),
    ],
)
def test_bare_angles_follow_the_page_as_markdown_reads_it(
    page: str, bare: list[tuple[int, str]]
) -> None:
    assert bare_angles(page) == bare
