"""The Markdown page helper: links outside fences, GitHub anchors, docs-site ids and the tags
and braces the docs site's build stops at."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.markdown_links import anchors, links, site_ids, uncompiled_tags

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


DIAGRAM = "```mermaid\nflowchart LR\n```\n\n"
STEPS = "## 1. Install\n\n"
ACCEPTED = """A placeholder in a code span, `<name>`, in a wrapped one, `loom get <id>
<id> --namespace <ns>`, escaped \\<name> and as entities &lt;name&gt;.

<!-- a comment -->

<!-- a comment
over two lines -->

An autolink <https://example.com/page>, a break<br>here, a < b and SQL <-> C++.

A brace in a code span, `{name}`, escaped \\{name\\}, as entities &#123;name&#125;, closing
alone } and in a link's destination, [a page](https://example.com/{id}); the two the
preparation replaces, ({name, value}) and ({name, clear: true}).

Closed elements H<sub>2</sub>O and <b>bold
over two lines</b>.

<div class="anchors" aria-hidden="true">
  <a id="one"></a>
</div>

<details>
<summary>Summary</summary>

Body with `<name>`.

- An item with `<id>`.

</details>

| Cell           | Cell         |
| -------------- | ------------ |
| `a \\| <name>` | <sup>1</sup> |
| less than <    | a < b        |

```text
<name> in a fence
```
"""


# Each case is what the site's own preparation and compiler do with it on a real page: a
# case with stops fails the compile at the first of them, a case with none compiles.
ON_A_DIAGRAM_PAGE = [
    ('It reads "live source\n<name>", and more.', [(6, "<name>")]),
    ("The phrase is <leg words> here.", [(5, "<leg words>")]),
    ("Keep <3 rows.", [(5, "<3")]),
    ("An arrow, A <-> B.", [(5, "<->")]),
    ("Less than <", [(5, "<")]),
    ("<details>\n\nBody.", [(5, "<details>")]),
    ("Bold <b>starts\n\nhere</b>.", [(5, "<b>"), (7, "</b>")]),
    ("- An item\n  <details>\n\n</details>", [(6, "<details>"), (8, "</details>")]),
    # A line that holds only a tag is a block of its own, also inside a wrapped code span.
    ("Run `loom get\n<id>\n--namespace x` now.", [(6, "<id>")]),
    # MDX has no indented code, and a pipe ends a table cell also inside a code span.
    ("Indented by four spaces:\n\n    <thing> here.", [(7, "<thing>")]),
    ("| Command | Reads |\n| --- | --- |\n| `loom get | <name>` | x |", [(7, "<name>")]),
    # A `{` opens a JavaScript expression: one that does not parse, one that names nothing
    # defined, also in a link's text, and one that never closes, also at the end of a cell.
    ("It takes {name: 1} here.", [(5, "{name: 1}")]),
    ("Call POST /v1/{op} now.", [(5, "{op}")]),
    ("See [the {op} page](https://example.com/page).", [(5, "{op}")]),
    ("An open { brace.", [(5, "{")]),
    ("| Left | Right |\n| --- | --- |\n| open { | y |", [(7, "{")]),
    # No numbered steps, so nothing escapes an uppercase placeholder.
    ("Set <NAME> first.", [(5, "<NAME>")]),
    # What the preparation leaves as written: an autolink after a parenthesis, an email
    # one, a void element over two lines, a comment that never closes, and an autolink
    # it takes for code because it masks code one line at a time.
    ("See (<https://example.com>) here.", [(5, "<https://example.com>")]),
    ("Write to <team@example.com>.", [(5, "<team@example.com>")]),
    ('An <img\nsrc="a.png"> here.', [(5, '<img\nsrc="a.png">')]),
    ("An open <!-- comment", [(5, "<!--")]),
    (
        "A `wrapped\nspan` then <https://example.com> and `more`.",
        [(6, "<https://example.com>")],
    ),
    (ACCEPTED, []),
]
BY_KIND_OF_PAGE = [
    # Numbered steps and the landing page are MDX with uppercase placeholders escaped.
    (STEPS + ACCEPTED + "\nSet <NAME> on <YYYY-MM-DD>.\n", False, []),
    (STEPS + "Run it with <thing> now.\n", False, [(3, "<thing>")]),
    (STEPS + "A `wrapped\nspan` then <NAME> and `more`.\n", False, [(4, "<NAME>")]),
    ("Set <NAME> first.\n", True, []),
    ("Run it with <thing> now.\n", True, [(1, "<thing>")]),
    # An admonition makes the page MDX.
    ('!!! note "Title"\n    Body.\n\nRun it with <thing> now.\n', False, [(4, "<thing>")]),
    # Any other page stays Markdown: a diagram shown inside a longer fence and a numbered
    # heading inside a list item or an HTML block change nothing.
    ("Run it with <thing> now.\n", False, []),
    ("````markdown\n" + DIAGRAM + "````\n\nRun it with <thing> now.\n", False, []),
    ("- An item\n\n  ## 1. Nested\n\nRun it with <thing> now.\n", False, []),
    ("<div>\n## 1. In HTML\n</div>\n\nRun it with <thing> now.\n", False, []),
    # A brace stops a page with steps as it stops one with a diagram, and no other page.
    (STEPS + "Call POST /v1/{op} now.\n", False, [(3, "{op}")]),
    ("Call POST /v1/{op} now.\n", False, []),
]


@pytest.mark.parametrize(("body", "stops"), ON_A_DIAGRAM_PAGE)
def test_a_page_with_a_diagram_stops_at_a_tag_mdx_cannot_pair(
    tmp_path: Path, body: str, stops: list[tuple[int, str]]
) -> None:
    page = tmp_path / "page.md"
    page.write_text(DIAGRAM + body + "\n")
    assert uncompiled_tags(page) == stops


@pytest.mark.parametrize(("text", "landing", "stops"), BY_KIND_OF_PAGE)
def test_only_a_page_the_site_compiles_as_mdx_has_stops(
    tmp_path: Path, text: str, landing: bool, stops: list[tuple[int, str]]
) -> None:
    page = tmp_path / "page.md"
    page.write_text(text)
    assert uncompiled_tags(page, landing=landing) == stops
