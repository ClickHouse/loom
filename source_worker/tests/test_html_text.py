"""`to_markdown`: what of an HTML page is its text, and what it leaves out."""

from __future__ import annotations

from loom_source_worker.readers.html_text import DROPPED_KINDS, to_markdown

_PAGE = """<!DOCTYPE html>
<html>
<head>
  <title>  Install the
    agent </title>
  <style>main { color: red; }</style>
  <script>window.tracker = "head script";</script>
</head>
<body>
  <header><h1>Site banner</h1></header>
  <nav><ul><li><a href="/">Home menu entry</a></li></ul></nav>
  <main>
    <h1>Install the agent</h1>
    <p>Download the <a href="/files/agent.tar.gz">release archive</a> &amp; unpack it.</p>
    <script>document.write("inline script")</script>
    <aside>Related reading box</aside>
    <h2>Steps</h2>
    <ul>
      <li>Open a shell</li>
      <li>Run the installer
        <ol><li>as root</li><li>with <code>--yes</code></li></ol>
      </li>
    </ul>
    <pre><code>agent install \\
  --yes

agent status</code></pre>
    <table>
      <tr><th>Flag</th><th>Meaning</th></tr>
      <tr><td>--yes</td><td>No prompt</td></tr>
    </table>
    <form action="/search"><label>Search the docs</label><input name="q"></form>
  </main>
  <footer>Copyright footer line</footer>
</body>
</html>"""


def test_navigation_scripts_and_forms_leave_no_text() -> None:
    """Fails when the text of a script, a style, a navigation block, a page header or
    footer, an aside or a form reaches the page's text, or a link's address does."""
    title, text, _ = to_markdown(_PAGE)

    assert title == "Install the agent"
    for dropped in (
        "head script",
        "inline script",
        "color: red",
        "Home menu entry",
        "Site banner",
        "Related reading box",
        "Search the docs",
        "Copyright footer line",
        "/files/agent.tar.gz",
    ):
        assert dropped not in text
    # An element the page never closes drops what follows it, and nothing before it.
    assert to_markdown("<body><p>Kept line</p><nav>menu <p>lost line</p></body>").text == (
        "Kept line"
    )


def test_headings_lists_code_and_tables_survive() -> None:
    """Fails when a heading loses its level, a list its items or their order, a code
    block its line breaks and indentation, a table its header or rows, or a link its
    text."""
    assert to_markdown(_PAGE).text == "\n".join(
        [
            "# Install the agent",
            "",
            "Download the release archive & unpack it.",
            "",
            "## Steps",
            "",
            "- Open a shell",
            "- Run the installer",
            "  1. as root",
            "  2. with --yes",
            "",
            "```",
            "agent install \\",
            "  --yes",
            "",
            "agent status",
            "```",
            "",
            "| Flag | Meaning |",
            "| --- | --- |",
            "| --yes | No prompt |",
        ]
    )
    # A fence is longer than any run of backticks in the code it holds.
    fenced = to_markdown("<pre>```\nnested\n```</pre>").text
    assert fenced == "````\n```\nnested\n```\n````"


def test_a_table_cell_is_one_line_over_paragraphs_line_breaks_lists_and_headings() -> None:
    """Fails when a paragraph, a `<div>`, a line break, a list or a heading inside a
    table cell ends the row's line, when a `|` in a cell is not escaped, or when a block
    after a row or after the table no longer starts its own."""
    wrapped = (
        "<table>"
        "<tr><th><p>Flag</p></th><th><div>Meaning</div></th></tr>"
        "<tr><td><p>--yes</p></td><td><p>No prompt.</p><p>Runs as root.</p></td></tr>"
        "<tr><td><div><code>--dir</code></div></td>"
        "<td>Where to<br>unpack<ul><li>a path</li><li>or <code>-</code></li></ul></td></tr>"
        "<tr><td><h3>Pipes</h3></td><td>a | b<br>  c</td></tr>"
        "</table>"
    )
    assert to_markdown(wrapped).text.split("\n") == [
        "| Flag | Meaning |",
        "| --- | --- |",
        "| --yes | No prompt. Runs as root. |",
        "| --dir | Where to unpack a path or - |",
        "| Pipes | a \\| b c |",
    ]

    # A row ends at `</tr>`, at the next `<tr>` and at `</table>`, also on a page that
    # leaves `</tr>` out. Text inside the table but in no row is a block before it.
    after = (
        "<table><tr><td><p>a</p></td><td><p>b</p></td></tr><div>Between rows.</div>"
        "<tr><td><p>c</p><td><ol><li>d</li></ol><tr><td>e<td>f</table>"
        "<p>After.</p><ol><li>one</li><li>two</li></ol><p>Last.</p>"
    )
    assert to_markdown(after).text.split("\n") == [
        "Between rows.",
        "",
        "| a | b |",
        "| --- | --- |",
        "| c | d |",
        "| e | f |",
        "",
        "After.",
        "",
        "1. one",
        "2. two",
        "",
        "Last.",
    ]


def test_the_header_is_as_wide_as_the_widest_row() -> None:
    """Fails when a row with more cells than the first is cut, when a row whose cells
    are all empty is kept, or when a table with no text writes any line."""
    ragged = (
        "<table><tr><td>a</td></tr><tr><td></td><td> </td></tr>"
        "<tr><td>b</td><td>c</td><td>d</td></tr><tr><td>e</td></tr></table>"
    )
    assert to_markdown(ragged).text.split("\n") == [
        "| a | | |",
        "| --- | --- | --- |",
        "| b | c | d |",
        "| e |",
    ]
    assert to_markdown("<p>x</p><table><tr><td> </td></tr></table><p>y</p>").text == "x\n\ny"
    # A table the page never closes ends with the page.
    assert to_markdown("<table><tr><th>k</th><td>v").text == "| k | v |\n| --- | --- |"


def test_what_a_table_holds_in_no_row_keeps_its_blocks_before_the_table() -> None:
    """Fails when a heading, a paragraph, a list or a code block that a page leaves in a
    table but in no row, as after a table it never closes, loses its block or its line
    breaks, or comes after the table's rows."""
    unclosed = (
        "<table><tr><td>a</td></tr><h2>Next</h2><p>Para</p><ul><li>item</li></ul><pre>x\n  y</pre>"
    )
    assert to_markdown(unclosed).text.split("\n") == [
        "## Next",
        "",
        "Para",
        "",
        "- item",
        "",
        "```",
        "x",
        "  y",
        "```",
        "",
        "| a |",
        "| --- |",
    ]


def test_a_code_block_in_a_row_makes_the_table_the_pages_layout() -> None:
    """Fails when a code block inside a table cell, as a highlighter's line-numbered
    table sets one, loses its line breaks, its indentation or its language, or becomes
    part of a GFM row; when the line numbers beside it are kept as a block; or when a row
    read before it, or a code block of numbers that are no line numbers, such as one
    number in a table's cell or a column of numbers with no code beside it in its row,
    loses its text."""
    numbered = (
        '<div class="highlight"><table class="lntable"><tr>'
        '<td class="lntd"><pre><code><span class="lnt">1\n</span>'
        '<span class="lnt">2\n</span></code></pre></td>\n'
        '<td class="lntd"><pre><code class="language-python">'
        '<span class="line">def f():\n</span>'
        '<span class="line">    return 1\n</span></code></pre></td>'
        "</tr></table></div><p>After.</p>"
    )
    converted = to_markdown(numbered)
    assert converted.text.split("\n") == [
        "```python",
        "def f():",
        "    return 1",
        "```",
        "",
        "After.",
    ]
    assert converted.dropped == ()
    # Numbers padded to one width, from the first line of an excerpt.
    excerpt = (
        '<table><tr><td class="linenos"><div><pre><span> 9</span>\n<span>10</span></pre>'
        '</div></td><td class="code"><pre class="language-go">x := 1\ny := 2</pre></td>'
        "</tr></table>"
    )
    assert to_markdown(excerpt).text == "```go\nx := 1\ny := 2\n```"
    # Numbers that do not count up by one a line, and line numbers in no row, are code.
    counts = "<table><tr><td><pre>1\n3</pre></td></tr></table><pre>1\n2</pre>"
    assert to_markdown(counts).text == "```\n1\n3\n```\n\n```\n1\n2\n```"
    # One number is a value, and a column with text, a row's end or a table's end before
    # the next code block stands beside no code.
    status = (
        "<table><tr><th>Status</th><th>Body</th></tr>"
        '<tr><td><pre>404</pre></td><td><pre>{"error":"not found"}</pre></td></tr></table>'
    )
    assert to_markdown(status).text.split("\n") == [
        "Status Body",
        "",
        "```",
        "404",
        "```",
        "",
        "```",
        '{"error":"not found"}',
        "```",
    ]
    for apart in (
        "<table><tr><td><pre>1\n2</pre></td><td>Then<pre>x</pre></td></tr></table>",
        "<table><tr><td><pre>1\n2</pre></td></tr><tr><td><pre>x</pre></td></tr></table>",
        "<table><tr><td><pre>1\n2</pre></td></tr></table><pre>x</pre>",
    ):
        assert to_markdown(apart).text.startswith("```\n1\n2\n```\n\n"), apart

    examples = (
        "<table><tr><th>Call</th><th>Example</th></tr>"
        "<tr><td>List | all</td><td><pre>curl /v1/list</pre></td></tr>"
        "<tr><td>Get</td><td><p>Run:</p><pre>curl /v1/get\n  -H x</pre></td></tr>"
        "</table><p>After.</p>"
    )
    assert to_markdown(examples).text.split("\n") == [
        "Call Example",
        "",
        "List | all",
        "",
        "```",
        "curl /v1/list",
        "```",
        "",
        "Get",
        "",
        "Run:",
        "",
        "```",
        "curl /v1/get",
        "  -H x",
        "```",
        "",
        "After.",
    ]


def test_a_region_inside_a_table_is_the_pages_text() -> None:
    """Fails when a `<main>` inside a table cell, on a page laid out in a table, is not
    the region its text is taken from, when what it left out is not counted in it, when
    the end of a `<main>` read inside a table it began outside of closes it, or when the
    end of the layout table cell a `<main>` began in does not."""
    laid_out = (
        "<body><table><tr><td>Sidebar <img src='/logo.png'></td><td><main><h1>Guide</h1>"
        "<p>Step <img src='/step.png'></p><ul><li>one</li></ul>"
        "<table><tr><th>k</th><td>v</td></tr></table></main></td></tr></table>"
        "<p>Footer note</p></body>"
    )
    converted = to_markdown(laid_out)
    assert converted.text.split("\n") == [
        "# Guide",
        "",
        "Step",
        "",
        "- one",
        "",
        "| k | v |",
        "| --- | --- |",
    ]
    assert converted.dropped == (("img", 1),)

    # A browser reads no end of a `<main>` inside a table it began outside of, a table
    # read as the page's layout included, and ends one with the table cell it began in.
    unclosed = "<body><p>Before.</p><main><table><tr><td>x</td></tr></main><p>More.</p>"
    assert to_markdown(unclosed).text == "More.\n\n| x |\n| --- |"
    in_layout = "<main><table><tr><td><pre>x</pre></main><p>Kept by a browser</p></td></tr></table>"
    assert to_markdown(in_layout).text == "```\nx\n```\n\nKept by a browser"
    ended = "<table><tr><td><main>Guide</td></tr></table><p>Footer note</p></main>"
    assert to_markdown(ended).text == "Guide"
    for sibling in ("<td>Related links</td>", "<tr><td>Related links</td></tr>"):
        assert to_markdown(f"<table><tr><td><main>Guide{sibling}</table>").text == "Guide"
    # A table inside the cell ends none of it.
    inner = "<table><tr><td><main>Guide<table><tr><td>k</td></tr></table>More<td>Side</table>"
    assert to_markdown(inner).text == "Guide\n\n| k |\n| --- |\n\nMore"


def test_a_table_in_a_cell_reads_as_its_text_and_is_counted() -> None:
    """Fails when a table inside a table cell ends the row around it or loses its text,
    when it is not counted as `table_in_cell`, when one that a code block makes the
    page's layout is, or when a list around a table loses its count past it."""
    in_a_cell = (
        "<table><tr><td><ol><li>one<table><tr><td>q</td><td>r</td></tr></table></li>"
        "<li>two</li></ol></td><td>s</td></tr></table>"
    )
    converted = to_markdown(in_a_cell)
    assert converted.text.split("\n") == ["| one q r two | s |", "| --- | --- |"]
    assert converted.dropped == (("table_in_cell", 1),)

    around_the_table = (
        "<ol><li>A<table><tr><td><ul><li>x<table><tr><td>q</td></tr></table></li></ul>"
        "</td></tr></table></li><li>B</li></ol>"
    )
    converted = to_markdown(around_the_table)
    assert converted.text.split("\n") == ["1. A", "", "| x q |", "| --- |", "", "2. B"]
    assert converted.dropped == (("table_in_cell", 1),)

    highlighted = (
        "<table><tr><td>nav</td><td><table><tr><td><pre>1\n2</pre></td>"
        "<td><pre>code</pre></td></tr></table></td></tr></table>"
    )
    converted = to_markdown(highlighted)
    assert converted.text == "nav\n\n```\ncode\n```" and converted.dropped == ()
    assert to_markdown("<table><tr><td><table><tr><td>q").dropped == (("table_in_cell", 1),)


def test_a_list_in_a_cell_keeps_its_count_past_a_code_block() -> None:
    """Fails when a list inside a table cell, once a code block in it makes the table the
    page's layout, loses the count or the depth of its later items, or ends the list
    around the table."""
    around = (
        "<ol><li>A<table><tr><td><ul><li>x<pre>c</pre></li><li>y</li></ul></td></tr></table>"
        "</li><li>B</li></ol>"
    )
    assert to_markdown(around).text.split("\n") == [
        "1. A",
        "",
        "x",
        "",
        "```",
        "c",
        "```",
        "",
        "  - y",
        "",
        "2. B",
    ]
    steps = (
        "<table><tr><td><ol><li>Install:<pre>pip install x</pre></li><li>Run it.</li></ol>"
        "</td></tr></table>"
    )
    assert to_markdown(steps).text.split("\n") == [
        "Install:",
        "",
        "```",
        "pip install x",
        "```",
        "",
        "2. Run it.",
    ]


def test_a_code_block_keeps_the_language_its_class_names() -> None:
    """Fails when a code block whose `<code>` or `<pre>` has a `language-` class loses
    the language, or when a class that names no language in the allowed form reaches
    the fence."""
    python = '<pre><code class="hljs language-python">print(1)</code></pre>'
    assert to_markdown(python).text == "```python\nprint(1)\n```"
    on_pre = '<pre class="language-c++"><code class="language-shell">x</code></pre>'
    assert to_markdown(on_pre).text == "```c++\nx\n```"
    for named in ("language-", "language-a`b", "language-" + "x" * 33, "lang-go"):
        assert to_markdown(f'<pre><code class="{named}">y</code></pre>').text == "```\ny\n```"


def test_each_dropped_element_is_counted_by_kind() -> None:
    """Fails when a table, a nested list or a code block does not survive beside the
    dropped elements, when a dropped element is not counted by its kind, when an image
    swallows the text after it, or when an element inside one already dropped, one in
    the head or one outside the region the text is taken from is counted."""
    page = (
        "<html><head><script>head()</script><style>p {}</style></head><body>"
        "<nav><img src='/logo.png'></nav><main>"
        "<p>Before <img src='/a.png'> after<img src='/b.png'/></p>"
        "<script>track()</script>"
        "<table><tr><th>Key</th><th>Value</th></tr><tr><td>k</td><td>v</td></tr></table>"
        "<ul><li>outer<ul><li>inner</li></ul></li></ul>"
        "<pre><code class='language-sh'>run --now</code></pre>"
        "</main><footer>Footer</footer></body></html>"
    )
    converted = to_markdown(page)
    assert dict(converted.dropped) == {"script": 1, "img": 2}
    assert converted.text.split("\n") == [
        "Before after",
        "",
        "| Key | Value |",
        "| --- | --- |",
        "| k | v |",
        "",
        "- outer",
        "  - inner",
        "",
        "```sh",
        "run --now",
        "```",
    ]

    media = (
        "<p>a</p><iframe>frame text</iframe><video><p>no video</p></video>"
        "<audio>no audio</audio><svg><title>Icon</title><text>drawn</text></svg>"
        "<canvas>no canvas</canvas><object>no object</object><embed src='x'>"
        "<form><img src='/in-form.png'><input></form><header>h</header><aside>s</aside>"
        "<p>b</p>"
    )
    converted = to_markdown(media)
    assert converted.text == "a\n\nb" and converted.title == ""
    assert dict(converted.dropped) == {
        kind: 1
        for kind in (
            "iframe",
            "video",
            "audio",
            "svg",
            "canvas",
            "object",
            "embed",
            "form",
            "header",
            "aside",
        )
    }
    # Every kind the converter counts is one of the kinds it declares, in order of kind.
    counted = [kind for kind, _ in (*to_markdown(_PAGE).dropped, *converted.dropped)]
    assert set(counted) <= DROPPED_KINDS
    assert [kind for kind, _ in converted.dropped] == sorted(dict(converted.dropped))


def test_lists_inside_lists_keep_the_text_near_the_pages_size() -> None:
    """Fails when the indent of a list item deepens with every list around it, so the
    text of a page of lists inside lists grows with the square of the page's size."""
    nested = "<ul><li>x" * 20_000

    lines = to_markdown(nested).text.split("\n")

    assert len(lines) == 20_000
    assert sum(map(len, lines)) <= 3 * len(nested)
    # The indent stops at its bound: an item below it reads as one at the bound.
    assert lines[:3] == ["- x", "  - x", "    - x"]
    assert lines[8] == lines[9] == lines[-1] == "  " * 8 + "- x"


def test_tables_keep_the_text_near_the_pages_size() -> None:
    """Fails when the text of tables inside tables, or of a long table with one wide row
    whose header and `| --- |` row are padded to its width, grows past a small multiple
    of the page's size."""
    nested = "<table><tr><td>x" * 20_000
    text = to_markdown(nested).text
    assert text.startswith("| x x x ") and len(text) <= len(nested)

    wide = "<table><tr><td>a" + "<tr>" + "<td>" * 50_000 + "w" + "<tr><td>b" * 50_000
    text = to_markdown(wide).text
    assert text.count("\n") == 50_000 + 2
    assert len(text) <= 3 * len(wide)


def test_a_page_without_main_falls_back_to_body() -> None:
    """Fails when a page with no `<main>` loses its text, when `<article>` is not
    preferred to the body around it, or when text outside `<main>` is kept beside it."""
    plain = "<html><head><title>Notes</title></head><body><h1>Notes</h1><p>Body text.</p>"
    assert to_markdown(plain) == ("Notes", "# Notes\n\nBody text.", ())

    article = (
        "<body><div>Cookie banner</div>"
        "<article><h2>First post</h2><p>One.</p></article>"
        "<article><h2>Second post</h2><p>Two.</p></article>"
        "<div>Share buttons</div></body>"
    )
    assert to_markdown(article).text == "## First post\n\nOne.\n\n## Second post\n\nTwo."

    both = "<body><p>Outside.</p><main><p>Inside.</p><article><p>Nested.</p></article></main>"
    assert to_markdown(both).text == "Inside.\n\nNested."
    # A page that names no title has none, and a fragment with no body is all text.
    assert to_markdown("<p>Only a fragment.</p>") == ("", "Only a fragment.", ())
