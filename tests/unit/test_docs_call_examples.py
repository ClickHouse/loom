"""Every `loom call` example in a fenced block of the pages below builds its body as `loom
call` does (`loom.cli_fields.build_body`), and the op's input model accepts that body."""

from __future__ import annotations

import io
import json
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from loom.cli_fields import FieldError, build_body

from server.core.paths import REPO_ROOT
from server.operations.registry import OPERATIONS_BY_NAME
from tests.fixtures.composite_decl import composite_decl

PAGES = (
    "docs/features/knowledge.md",
    "docs/features/namespaces-and-sharing.md",
    "docs/features/unified-search.md",
)
# The `loom call` options that take a value, and those that take none.
VALUED = frozenset(
    {
        "--data",
        "--org",
        "--audience",
        "--namespace",
        "--profile",
        "--server",
        "--method",
        "--run-id",
    }
)
SWITCHES = frozenset({"--show-request-id", "--list"})
# What each file an example sends with `--data @<file>` holds, as its page describes it:
# `loom call` reads the file, and the page names it without showing it.
DATA_FILES: dict[str, Callable[[], dict[str, Any]]] = {"composite.json": composite_decl}
# What each file an example reads into a field with `name=@<file>` or `name:=@<file>`
# holds, as its page describes it: `loom call` opens the file itself, from the working
# directory.
FIELD_FILES = {"answer.md": "Rotation runs nightly [1].\n\n[1]: https://example.com/runbook\n"}


def examples(page: str) -> list[str]:
    """The `loom call` lines of `page`'s fenced blocks, each continuation joined as the
    shell joins it: a backslash-newline outside a quote or inside double quotes is dropped
    and the next line goes on as it stands, so a word broken there with no space stays one
    word; any other newline inside a quote is kept, with the backslash before it inside
    single quotes. An example whose quote is still open when its block ends or the next
    example starts is kept as it is, so its parse fails. A page that is missing fails the
    collection, never passes with no example."""
    found: list[str] = []
    fenced, held = False, ""
    for line in (REPO_ROOT / page).read_text().splitlines():
        text = line.strip()
        if text.startswith("```"):
            if held:
                found.append(held)
            fenced, held = not fenced, ""
            continue
        if held and text.startswith("loom call ") and _quote_open(held):
            found.append(held)
            held = ""
        if not fenced or not (held or text.startswith("loom call ")):
            continue
        if not held:
            held = line.lstrip()
        elif _escaped_newline(held):
            held = held[:-1] + line
        else:
            held = f"{held}\n{line}"
        if not (_quote_open(held) or _escaped_newline(held)):
            found.append(held)
            held = ""
    return found


def _quote_open(line: str) -> bool:
    """Whether `line` ends inside a quoted argument, which keeps the newline after it."""
    return _shell_error(line) == "No closing quotation"


def _escaped_newline(line: str) -> bool:
    """Whether `line` ends in a backslash the shell drops with the newline after it:
    outside a quote or inside double quotes, never inside single quotes."""
    return _shell_error(line) == "No escaped character"


def _shell_error(line: str) -> str:
    """Why `line` does not end a command; '' when it does."""
    try:
        shlex.split(line, comments=True)
    except ValueError as e:
        return str(e)
    return ""


def body(line: str) -> tuple[str, dict[str, Any]]:
    """The op a line calls and the body it sends, with the org and namespace filled; a
    trailing `# comment` is the shell's, not an argument. A field read from a file with no
    stand-in in FIELD_FILES is refused by name, before `loom call` fails to open it."""
    words = shlex.split(line, comments=True)[2:]
    op, tokens, options = words[0], [], {}
    rest = iter(words[1:])
    for word in rest:
        name, joined, value = word.partition("=")
        if word in VALUED:
            options[word] = next(rest)
        elif joined and name in VALUED:
            options[name] = value
        elif word not in SWITCHES:
            tokens.append(word)
    data = _data(options["--data"]) if "--data" in options else None
    for token in tokens:
        value = token.partition("=")[2]
        named = value.startswith("@") and value != "@-" and not token.startswith("-")
        if named and value[1:] not in FIELD_FILES:
            raise LookupError(f"{value[1:]}: add what its page says it holds to FIELD_FILES")
    sent = build_body(op, tokens, data)
    return op, {"org": "acme", "namespace": options.get("--namespace", "pub"), **sent}


def _data(raw: str) -> dict[str, Any]:
    """The body `--data` gives: its JSON, or for `@<file>` what DATA_FILES says the file
    holds."""
    if not raw.startswith("@"):
        return json.loads(raw)
    name = raw.removeprefix("@")
    if name not in DATA_FILES:
        raise LookupError(f"{name}: add what its page says it holds to DATA_FILES")
    return DATA_FILES[name]()


CASES = [line for page in PAGES for line in examples(page)]


def test_the_pages_hold_the_links_examples() -> None:
    assert (
        "loom call knowledge.get source_uri=<uri> links.relations=fixes links.direction=out"
        in CASES
    )
    assert 'loom call search.query query="rotate the signing key" expand.links.authority=all' in (
        CASES
    )


@pytest.fixture
def field_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A working directory that holds FIELD_FILES and nothing else."""
    for name, text in FIELD_FILES.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize("line", CASES)
@pytest.mark.usefixtures("field_files")
def test_an_example_builds_a_body_its_op_accepts(line: str) -> None:
    op, sent = body(line)
    OPERATIONS_BY_NAME[op].input_model.model_validate(sent)


def test_an_object_field_sent_as_text_is_refused() -> None:
    with pytest.raises(FieldError):
        body("""loom call knowledge.get source_uri=<uri> links='{"depth": 2}'""")


def _page(tmp_path: Path, *lines: str) -> str:
    """A page holding `lines` in one fenced block."""
    page = tmp_path / "page.md"
    page.write_text("\n".join(["```bash", *lines, "```", ""]))
    return str(page)


def test_an_example_whose_quote_never_closes_fails(tmp_path: Path) -> None:
    (line,) = examples(
        _page(tmp_path, """loom call knowledge.get source_uri=<uri> 'links:={"depth": 1}""")
    )
    with pytest.raises(ValueError, match="No closing quotation"):
        body(line)


def test_an_unclosed_quote_ends_where_the_next_example_starts(tmp_path: Path) -> None:
    """The next example's quote, which spans two lines, keeps its newline and indentation,
    as the shell does."""
    page = _page(
        tmp_path,
        "loom call knowledge.search query='deploy window",
        """loom call knowledge.list 'uri_prefix:=["docs/",""",
        """  "runbooks/"]' limit=2""",
    )
    first, second = examples(page)
    with pytest.raises(ValueError, match="No closing quotation"):
        body(first)
    assert second == """loom call knowledge.list 'uri_prefix:=["docs/",\n  "runbooks/"]' limit=2"""
    assert body(second)[1]["uri_prefix"] == ["docs/", "runbooks/"]


def test_a_backslash_newline_inside_double_quotes_is_dropped(tmp_path: Path) -> None:
    """As in the shell, the next line goes on the quoted text, its indentation kept."""
    page = _page(tmp_path, 'loom call knowledge.search query="deploy \\', '  window"')
    (line,) = examples(page)
    assert body(line)[1]["query"] == "deploy   window"


def test_a_backslash_newline_inside_single_quotes_is_kept(tmp_path: Path) -> None:
    page = _page(tmp_path, "loom call knowledge.search query='deploy \\", "  window'")
    (line,) = examples(page)
    assert body(line)[1]["query"] == "deploy \\\n  window"


def test_a_backslash_newline_between_two_parts_of_a_word_joins_them(tmp_path: Path) -> None:
    page = _page(tmp_path, "loom call knowledge.search query=deploy\\", "window top_k=2")
    (line,) = examples(page)
    assert body(line)[1] == {"org": "acme", "namespace": "pub", "query": "deploywindow", "top_k": 2}


def test_a_space_after_the_last_backslash_ends_the_example(tmp_path: Path) -> None:
    """The backslash escapes the space, so the newline ends the command, as in the shell."""
    page = _page(
        tmp_path, "loom call knowledge.search query=deploy \\", "  top_k=2 \\  ", "  kind=x"
    )
    assert examples(page) == ["loom call knowledge.search query=deploy   top_k=2 \\  "]


@pytest.mark.usefixtures("field_files")
def test_a_field_file_sends_what_its_stand_in_holds() -> None:
    """`loom call` sends the file's text without its last newline."""
    _, sent = body("loom call knowledge.citations.check text=@answer.md")
    assert sent["text"] == FIELD_FILES["answer.md"].removesuffix("\n")


@pytest.mark.parametrize("token", ["text=@other.md", "text:=@other.md"])
def test_a_field_file_with_no_stand_in_is_refused(token: str) -> None:
    with pytest.raises(LookupError, match="other.md: add .* to FIELD_FILES"):
        body(f"loom call knowledge.citations.check {token}")


def test_a_field_read_from_standard_input_needs_no_stand_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("Rotation runs nightly.\n"))
    _, sent = body("loom call knowledge.citations.check text=@-")
    assert sent["text"] == "Rotation runs nightly."


def test_an_option_joined_to_its_value_reads_as_the_two_words_do() -> None:
    """`--data=@composite.json` is the option `--data @composite.json`, as `loom call`
    parses it, and no field."""
    joined = body("loom call knowledge.composite.set --data=@composite.json")
    assert joined == body("loom call knowledge.composite.set --data @composite.json")
    assert body("loom call knowledge.search query=x --namespace=docs")[1]["namespace"] == "docs"


def test_an_option_the_table_lacks_is_not_read_as_a_field_file() -> None:
    """A word that starts with `-` fails as a field of that name, not for a stand-in."""
    with pytest.raises(FieldError, match="--format"):
        body("loom call knowledge.citations.check --format=@answer.md")


def test_a_data_file_with_no_stand_in_is_refused() -> None:
    with pytest.raises(LookupError, match="other.json: add .* to DATA_FILES"):
        body("loom call knowledge.composite.set --data @other.json")
