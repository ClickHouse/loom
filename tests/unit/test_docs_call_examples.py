"""Every `loom call` example in a fenced block of the pages below builds its body as `loom
call` does: the command's own parser reads its options (`loom.cli.build_parser`),
`loom.cli_fields.build_body` its fields, and the op's input model accepts that body."""

from __future__ import annotations

import argparse
import functools
import io
import json
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from loom import cli
from loom.cli_fields import FieldError, build_body

from server.core.paths import REPO_ROOT
from server.operations.registry import OPERATIONS_BY_NAME
from tests.fixtures.composite_decl import composite_decl

PAGES = (
    "docs/features/knowledge.md",
    "docs/features/namespaces-and-sharing.md",
    "docs/features/unified-search.md",
)
# What each file an example sends with `--data @<file>` holds, as its page describes it:
# `loom call` reads the file, and the page names it without showing it.
DATA_FILES: dict[str, Callable[[], dict[str, Any]]] = {"composite.json": composite_decl}
# What an example's `<hash>` stands for: a digest the call before it answered.
HASH, A_HASH = "<hash>", "0" * 64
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


@functools.cache
def _parser() -> argparse.ArgumentParser:
    return cli.build_parser()


def body(line: str) -> tuple[str, dict[str, Any]]:
    """The op a line calls and the body it sends, with the org and namespace filled; a
    trailing `# comment` is the shell's, not an argument. The command's parser reads the
    words after `loom`, so an option is one where `loom call` reads one, and the words it
    leaves over follow the fields it took, in the order `loom call` sends them. A leftover
    word that starts with `-`, which `loom call` refuses as an unrecognized argument, fails
    here as a field token. A field read from a file with no stand-in in FIELD_FILES is
    refused by name, before `loom call` fails to open it."""
    args, left = _parser().parse_known_args(shlex.split(line, comments=True)[1:])
    tokens = [*args.fields, *left]
    data = _data(args.data) if args.data else None
    for token in tokens:
        value = token.partition("=")[2]
        named = value.startswith("@") and value != "@-" and not token.startswith("-")
        if named and value[1:] not in FIELD_FILES:
            raise LookupError(f"{value[1:]}: add what its page says it holds to FIELD_FILES")
    sent = build_body(args.target, tokens, data)
    sent = {name: A_HASH if value == HASH else value for name, value in sent.items()}
    return args.target, {"org": "acme", "namespace": args.namespace or "pub", **sent}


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


def test_an_option_reads_as_loom_call_parses_it() -> None:
    """Joined to its value, shortened to a prefix no other option shares, or before the
    fields: each is the option, and no field. Fields on both sides of an option keep the
    order the line gives them."""
    two_words = body("loom call knowledge.composite.set --data @composite.json")
    assert body("loom call knowledge.composite.set --data=@composite.json") == two_words
    plain = body("loom call knowledge.search query=x")
    assert body("loom call knowledge.search query=x --namespace=docs")[1]["namespace"] == "docs"
    assert body("loom call knowledge.search query=x --name docs")[1]["namespace"] == "docs"
    assert body("loom call knowledge.search --audience ops query=x --show-request-id") == plain
    split = body("loom call knowledge.search fields=title --audience ops fields=content query=x")
    assert split[1]["fields"] == ["title", "content"]


def test_a_word_loom_call_reads_as_no_option_is_not_read_as_a_field_file() -> None:
    """`--format` is no option of `loom call`: the word fails as a field of that name, not
    for the stand-in its value lacks."""
    with pytest.raises(FieldError, match="--format"):
        body("loom call knowledge.citations.check --format=@other.md")


def test_a_data_file_with_no_stand_in_is_refused() -> None:
    with pytest.raises(LookupError, match="other.json: add .* to DATA_FILES"):
        body("loom call knowledge.composite.set --data @other.json")
