"""`loom docs ls | cat | grep` (the Python SDK's commands) over a scripted server: grep's
output and exit codes, its pages and the context lines it does not print twice, a folder's
entries in path order, a document's raw text and numbered ranges, the knowledge address
of several namespaces, escaping on a terminal, and exit 2 on a server that does not
support what a command asked."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_docs_files

from server.knowledge.domain import doc_lines

Reply = dict[str, Any] | tuple[int, dict[str, Any]]


class _Server:
    """Answers each op with the next of its scripted replies and keeps the bodies sent."""

    def __init__(self, **replies: list[Reply]) -> None:
        self.replies = {op.replace("_", "."): list(r) for op, r in replies.items()}
        self.bodies: dict[str, list[dict[str, Any]]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.bodies.setdefault(op, []).append(json.loads(request.content))
        if not self.replies.get(op):
            return httpx.Response(404, json={"detail": "Not Found"})
        reply = self.replies[op].pop(0)
        status, body = reply if isinstance(reply, tuple) else (200, reply)
        return httpx.Response(status, json=body)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[_Server], _Server]:
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def wire(server: _Server) -> _Server:
        def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(server)
            kwargs.pop("http2", None)
            return real_client(*args, **kwargs)

        monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
        return server

    return wire


def _docs(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["docs", *args, "--namespace", "team", "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _line(n: int, text: str, uri: str = "a.md", **more: Any) -> dict[str, Any]:
    return {"namespace": "team", "source_uri": uri, "line": n, "text": text, **more}


def _page(*lines: dict[str, Any], cursor: str | None = None, scanned: int = 1) -> dict[str, Any]:
    return {
        "lines": list(lines),
        "truncated": cursor is not None,
        "scanned_documents": scanned,
        "next_cursor": cursor,
    }


def test_grep_prints_path_line_text_and_context_like_grep(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        _Server(
            knowledge_grep=[
                _page(
                    _line(2, "token here", context_before=["one"], context_after=["three"]),
                    _line(4, "token again", context_after=["five"]),
                    _line(9, "token far", context_before=["eight"]),
                    _line(1, "token: x", uri="https://host/b.md", context_after=["2"]),
                )
            ]
        )
    )
    code, out, err = _docs(capsys, "grep", "-i", "-E", "-C", "1", "tok(en)?", "docs/", "faq/")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "a.md-1-one",
        "a.md:2:token here",
        "a.md-3-three",
        "a.md:4:token again",
        "a.md-5-five",
        "--",
        "a.md-8-eight",
        "a.md:9:token far",
        "--",
        "https://host/b.md:1:token: x",
        "https://host/b.md-2-2",
        "",
    ]
    assert server.bodies["knowledge.grep"] == [
        {
            "org": "acme",
            "namespace": "team",
            "pattern": "tok(en)?",
            "mode": "regex",
            "uri_prefix": ["docs/", "faq/"],
            "ignore_case": True,
            "context": 1,
            "limit": 1000,
        }
    ]


def test_grep_exit_codes(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    wired(_Server(knowledge_grep=[_page(_line(1, "x"))]))
    assert _docs(capsys, "grep", "x")[0] == 0
    wired(_Server(knowledge_grep=[_page(scanned=12)]))
    assert _docs(capsys, "grep", "x") == (1, "", "")
    refusal = {
        "detail": {"code": "VALIDATION_FAILED", "message": "missing )", "reason": "bad_pattern"}
    }
    wired(_Server(knowledge_grep=[(422, refusal)]))
    assert _docs(capsys, "grep", "-E", "(") == (
        2,
        "",
        "loom docs grep: missing ) (bad_pattern)\n",
    )
    # A server without the op has no route for it.
    wired(_Server())
    assert _docs(capsys, "grep", "x") == (
        2,
        "",
        "this server does not support knowledge.grep; nothing was searched\n",
    )


def test_grep_follows_cursors_and_skips_context_already_printed(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        _Server(
            knowledge_grep=[
                _page(_line(1, "hit", context_after=["x"]), cursor="c1"),
                _page(cursor="c2", scanned=0),  # an empty page can be truncated
                # The page after a cursor may show again what the page before showed.
                _page(_line(3, "hit", context_before=["x"]), _line(4, "hit", uri="b.md")),
            ]
        )
    )
    code, out, _ = _docs(capsys, "grep", "-C", "1", "hit", "--limit", "5")
    assert code == 0
    assert out.split("\n") == ["a.md:1:hit", "a.md-2-x", "a.md:3:hit", "--", "b.md:4:hit", ""]
    sent = server.bodies["knowledge.grep"]
    assert [(b.get("cursor"), b["limit"]) for b in sent] == [(None, 5), ("c1", 4), ("c2", 4)]


def test_grep_stops_at_its_limit_and_says_so(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    wired(_Server(knowledge_grep=[_page(_line(1, "hit"), _line(2, "hit"), cursor="c1")]))
    code, out, err = _docs(capsys, "grep", "hit", "--limit", "2")
    assert (code, out) == (0, "a.md:1:hit\na.md:2:hit\n")
    assert err == (
        "loom docs grep: stopped after 2 lines; narrow the pattern or the prefix, or raise "
        "--limit\n"
    )
    wired(
        _Server(knowledge_grep=[_page(_line(1, "hit"), cursor="c1", scanned=3), _page(scanned=2)])
    )
    code, out, _ = _docs(capsys, "grep", "hit", "--json")
    assert code == 0
    assert json.loads(out) == {
        "lines": [_line(1, "hit")],
        "scanned_documents": 5,
        "truncated": False,
    }


def _entry(prefix: str, documents: int, namespace: str = "team") -> dict[str, Any]:
    return {"namespace": namespace, "prefix": prefix, "documents": documents}


def _row(uri: str, namespace: str = "team") -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": uri.upper(),
        "ingested_at": "2026-01-02T03:04:05Z",
    }


def test_ls_merges_folders_and_documents_in_path_order(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        _Server(
            knowledge_list=[
                {
                    "prefixes": [_entry("docs/adr/", 4)],
                    "rows": [_row("docs/adr0.md")],
                    "next_cursor": "c",
                },
                {
                    "prefixes": [],
                    "rows": [_row("docs/a.md"), _row("docs/other.md")],
                    "next_cursor": None,
                },
            ]
        )
    )
    code, out, err = _docs(capsys, "ls", "docs/")
    assert (code, err) == (0, "")
    assert out.split("\n") == ["docs/adr/", "docs/adr0.md", "docs/a.md", "docs/other.md", ""]
    sent = server.bodies["knowledge.list"]
    assert [(b["uri_prefix"], b["delimiter"], b["limit"], b.get("cursor")) for b in sent] == [
        (["docs/"], "/", 500, None),
        (["docs/"], "/", 500, "c"),
    ]
    wired(_Server(knowledge_list=[{"prefixes": [], "rows": [], "next_cursor": None}]))
    assert _docs(capsys, "ls", "empty/") == (1, "", "")


def test_ls_long_format(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    page = {"prefixes": [_entry("adr/", 4)], "rows": [_row("a.md")], "next_cursor": None}
    wired(_Server(knowledge_list=[page]))
    assert _docs(capsys, "ls", "-l") == (
        0,
        "a.md\t2026-01-02T03:04:05Z\tA.MD\nadr/\t4 documents\n",
        "",
    )
    wired(_Server(knowledge_list=[page]))
    code, out, _ = _docs(capsys, "ls", "--json")
    assert (code, json.loads(out)) == (0, {"prefixes": page["prefixes"], "rows": page["rows"]})


def test_ls_stops_after_its_entry_bound(
    wired: Callable[[_Server], _Server],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_docs_files, "LS_MAX_ENTRIES", 2)
    rows = [_row("a.md"), _row("b.md"), _row("c.md")]
    wired(_Server(knowledge_list=[{"prefixes": [], "rows": rows, "next_cursor": "c"}]))
    assert _docs(capsys, "ls") == (
        0,
        "a.md\nb.md\n",
        "loom docs ls: stopped after 2 entries; list a deeper prefix\n",
    )


def test_ls_ignored_delimiter_exits_2(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    # A server a release behind lists by time and names the field it did not apply.
    answer = {"rows": [_row("docs/a/b.md")], "next_cursor": None, "ignored_args": ["delimiter"]}
    wired(_Server(knowledge_list=[answer]))
    assert _docs(capsys, "ls", "docs/") == (
        2,
        "",
        "this server does not support delimiter; nothing was listed\n",
    )


def _got(content: str, line_count: int | None = None, **more: Any) -> dict[str, Any]:
    return {
        "found": True,
        "source_uri": "a.md",
        "content": content,
        "line_count": line_count,
        **more,
    }


def test_cat_prints_raw_text_numbered_ranges_and_exit_codes(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(_Server(knowledge_get=[_got("one\r\ntwo")]))
    assert _docs(capsys, "cat", "a.md") == (0, "one\r\ntwo\n", "")
    assert "lines" not in server.bodies["knowledge.get"][0]
    server = wired(_Server(knowledge_get=[_got("two\nthree", 5)]))
    assert _docs(capsys, "cat", "a.md", "--lines", "2:3", "-n") == (
        0,
        "a.md:2:two\na.md:3:three\n",
        "",
    )
    assert server.bodies["knowledge.get"][0]["lines"] == {"start": 2, "end": 3}
    # `A:` reads to the end, numbering from A; an empty line is a line.
    wired(_Server(knowledge_get=[_got("\nfive", 5)]))
    assert _docs(capsys, "cat", "a.md", "--lines", "4:") == (0, "\nfive\n", "")
    # The document exists, the range holds no line: 1. An empty document: 1.
    wired(_Server(knowledge_get=[_got("", 5)]))
    assert _docs(capsys, "cat", "a.md", "--lines", "9") == (1, "", "")
    wired(_Server(knowledge_get=[_got("")]))
    assert _docs(capsys, "cat", "a.md") == (1, "", "")
    # No such document, or one the caller cannot read: 2.
    wired(_Server(knowledge_get=[{"found": False, "line_count": None}]))
    assert _docs(capsys, "cat", "gone.md", "-n") == (
        2,
        "",
        "loom docs cat: gone.md: no such document\n",
    )


def test_cat_pages_by_the_servers_line_bound(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli_docs_files.CAT_PAGE_LINES == doc_lines.LINES_MAX
    first = "\n".join(f"l{i}" for i in range(1, cli_docs_files.CAT_PAGE_LINES + 1))
    server = wired(_Server(knowledge_get=[_got(first, 2001), _got("l2001", 2001)]))
    code, out, _ = _docs(capsys, "cat", "a.md", "-n")
    assert code == 0
    assert out.split("\n")[-2:] == ["a.md:2001:l2001", ""]
    assert [b["lines"] for b in server.bodies["knowledge.get"]] == [
        {"start": 1, "end": 2000},
        {"start": 2001, "end": 4000},
    ]


def test_cat_ignored_lines_exits_2(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    wired(_Server(knowledge_get=[_got("whole\ntext", None, ignored_args=["lines"])]))
    assert _docs(capsys, "cat", "a.md", "--lines", "1:1") == (
        2,
        "",
        "this server does not support lines; nothing was printed\n",
    )


def test_multi_namespace_paths_use_the_knowledge_address_and_cat_reads_it(
    wired: Callable[[_Server], _Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        _Server(
            knowledge_grep=[_page(_line(1, "hit"), {**_line(2, "hit"), "namespace": "zeta"})],
            knowledge_list=[
                {
                    "prefixes": [_entry("adr/", 1, "zeta")],
                    "rows": [_row("a.md")],
                    "next_cursor": None,
                }
            ],
        )
    )
    code, out, _ = _docs(capsys, "grep", "hit", "--in", "zeta")
    assert out == "knowledge:team/a.md:1:hit\nknowledge:zeta/a.md:2:hit\n"
    assert server.bodies["knowledge.grep"][0]["namespaces"] == ["zeta"]
    code, out, _ = _docs(capsys, "ls", "--in", "zeta")
    assert out == "knowledge:team/a.md\nknowledge:zeta/adr/\n"
    server = wired(_Server(knowledge_get=[_got("hit", 1)]))
    assert _docs(capsys, "cat", "knowledge:zeta/a.md", "-n") == (
        0,
        "knowledge:zeta/a.md:1:hit\n",
        "",
    )
    sent = server.bodies["knowledge.get"][0]
    assert (sent["namespace"], sent["source_uri"]) == ("zeta", "a.md")


def test_control_characters_are_escaped_only_on_a_terminal(
    wired: Callable[[_Server], _Server],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hostile = "red \x1b[31m\ttab\x07"
    wired(_Server(knowledge_grep=[_page(_line(1, hostile, uri="a\x1b.md"))]))
    assert _docs(capsys, "grep", "red")[1] == f"a\x1b.md:1:{hostile}\n"
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    wired(_Server(knowledge_grep=[_page(_line(1, hostile, uri="a\x1b.md"))]))
    assert _docs(capsys, "grep", "red")[1] == "a\\x1b.md:1:red \\x1b[31m\ttab\\x07\n"
    wired(_Server(knowledge_get=[_got("a\x1b\nb\tc\n")]))
    assert _docs(capsys, "cat", "a.md")[1] == "a\\x1b\nb\tc\n"
