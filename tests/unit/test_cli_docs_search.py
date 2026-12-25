"""`loom docs search` (the Python SDK's command) over a scripted server: each flag as the
operation's field, every other field as a `name=value` token, what is refused before any
request, a hit's block of lines, the rank line, the scores of `--explain`, the lines after
the hits, the exit codes, and escaping on a terminal."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from loom import cli_docs_search

from server.auth import fanout
from server.knowledge.api.models_knowledge import KnowledgeListInput, KnowledgeSearchInput
from server.knowledge.app import knowledge_search
from tests.unit.docs_cli import ScriptedServer, Wire, docs, wiring

SEARCH = "knowledge.search"
# What `agent.call` adds to every body beside `org` and `namespace`.
IDENTITY = ("agent", "user_id", "session_id", "run_id")


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    return wiring(monkeypatch, tmp_path)


def _docs(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    return docs(capsys, *args, "--namespace", "team")


def _hit(uri: str = "a.md", content: str = "text", **more: Any) -> dict[str, Any]:
    """A hit as the operation answers one for a document with no date, link or locator."""
    return {
        "namespace": "team",
        "source_uri": uri,
        "chunk_idx": 0,
        "content": content,
        "tags": [],
        "distance": 0.188,
        "similarity": 0.812,
        "ingested_at": "2026-01-02T03:04:05Z",
        "title": "",
        "source_link": None,
        "source_modified_at": None,
        "locator": None,
        "synced_from": None,
        **more,
    }


def _answer(*hits: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"results": list(hits), "embedding_model": "fake", **more}


def _sent(server: ScriptedServer) -> dict[str, Any]:
    """The one search body the server got, without the identity `agent.call` adds."""
    (body,) = server.sent(SEARCH)
    return {name: value for name, value in body.items() if name not in IDENTITY}


def _search(
    wired: Wire, capsys: pytest.CaptureFixture[str], answer: dict[str, Any], *args: str
) -> tuple[ScriptedServer, tuple[int, str, str]]:
    server = wired(ScriptedServer(knowledge_search=[answer]))
    return server, _docs(capsys, "search", *args)


def test_search_sends_each_flag_as_the_operations_field(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    flags = ("--top-k", "3", "--tag", "adr", "--tag", "security", "--since", "2026-12-01")
    more = ("--folder", "docs/", "--folder", "faq/", "--exact", "ERR_42", "--cursor", "c1")
    server, _ = _search(
        wired,
        capsys,
        _answer(_hit()),
        "token validation",
        "--rerank",
        "none",
        *flags,
        "--until",
        "2026-12-31T12:00:00+01:00",
        *more,
        "--machine-authored",
        "exclude",
    )
    assert _sent(server) == {
        "org": "acme",
        "namespace": "team",
        "query": "token validation",
        "top_k": 3,
        "tags": ["adr", "security"],
        "since": "2026-12-01T00:00:00Z",
        "until": "2026-12-31T12:00:00+01:00",
        "uri_prefix": ["docs/", "faq/"],
        "contains": "ERR_42",
        "cursor": "c1",
        "machine_authored": "exclude",
        "rerank": "none",
    }
    # A day given as the end of a range is that day's last second.
    server, _ = _search(wired, capsys, _answer(_hit()), "q", "--until", "2026-12-31")
    assert _sent(server)["until"] == "2026-12-31T23:59:59Z"
    server, _ = _search(wired, capsys, _answer(_hit()), "q", "--all-tags", "a", "--all-tags", "b")
    sent = _sent(server)
    assert (sent["tags"], sent["tags_every"]) == (["a", "b"], True)
    server, _ = _search(wired, capsys, _answer(_hit()), "q")
    assert _sent(server) == {"org": "acme", "namespace": "team", "query": "q"}
    with pytest.raises(SystemExit) as refused:
        _docs(capsys, "search", "q", "--tag", "a", "--all-tags", "b")
    assert refused.value.code == 2


def test_an_order_by_date_is_sent_with_no_mode(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--order recent` sends a mode of its own: the server serves the order
    in any mode and names what it read by in `applied`."""
    server, _ = _search(wired, capsys, _answer(_hit()), "q", "--order", "recent")
    sent = _sent(server)
    assert sent["order"] == "recent" and "search_mode" not in sent
    # A mode the caller names is sent as given: the server decides.
    answer = _answer(_hit())
    server, _ = _search(wired, capsys, answer, "q", "search_mode=lexical", "--order", "recent")
    assert (_sent(server)["order"], _sent(server)["search_mode"]) == ("recent", "lexical")
    server, _ = _search(wired, capsys, _answer(_hit()), "q", "--order", "relevance")
    assert not {"order", "search_mode"} & set(_sent(server))
    server, _ = _search(wired, capsys, _answer(_hit()), "q", "order=recent")
    sent = _sent(server)
    assert sent["order"] == "recent" and "search_mode" not in sent


def test_the_whole_source_and_date_flags_send_their_fields_only_when_given(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--whole`, a repeated `--source` or `--date` is not sent as
    `contains_whole`, `sources` and `date`, or when a search without them sends any."""
    flags = ("--exact", "x-ab-12", "--whole", "--source", "a", "--source", "b")
    server, _ = _search(wired, capsys, _answer(_hit()), "", *flags, "--date", "created")
    assert _sent(server) == {
        "org": "acme",
        "namespace": "team",
        "query": "",
        "contains": "x-ab-12",
        "contains_whole": True,
        "sources": ["a", "b"],
        "date": "created",
    }
    server, _ = _search(wired, capsys, _answer(_hit()), "q", "--exact", "x-ab-12")
    assert not {"contains_whole", "sources", "date"} & set(_sent(server))
    server, _ = _search(wired, capsys, _answer(_hit()), "q", "--date", "modified")
    assert _sent(server)["date"] == "modified"
    # The token stands for the flag's field: --exact's text, given as a token.
    server, _ = _search(wired, capsys, _answer(_hit()), "", "contains=x-ab-12", "--whole")
    assert (_sent(server)["contains"], _sent(server)["contains_whole"]) == ("x-ab-12", True)


def test_whole_without_an_exact_text_is_refused_before_any_request(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--whole` with no text to match sends a request, or exits other than 2."""
    server = wired(ScriptedServer(knowledge_search=[]))
    assert _docs(capsys, "search", "q", "--whole") == (
        2,
        "",
        "loom docs search: --whole needs --exact\n",
    )
    assert server.sent(SEARCH) == []
    with pytest.raises(SystemExit) as refused:
        _docs(capsys, "search", "q", "--date", "today")
    assert refused.value.code == 2


def test_search_takes_any_other_field_as_a_token(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    # The tokens stand before `--namespace team --org acme`: a token typed before a
    # later option is taken.
    tokens = ("brute_force=true", "match=all", "formats=sql", "formats=toml", "rerank=none")
    server, (code, _, err) = _search(
        wired, capsys, _answer(_hit()), "q", *tokens, "namespaces=zeta"
    )
    assert (code, err) == (0, "")
    assert _sent(server) == {
        "org": "acme",
        "namespace": "team",
        "query": "q",
        "brute_force": True,
        "match": "all",
        "formats": ["sql", "toml"],
        "rerank": "none",
        "namespaces": ["zeta"],
    }
    covered = _answer(
        _hit(), coverage={"clock": "record", "summary": "As recorded then.", "gaps": []}
    )
    server, _ = _search(wired, capsys, covered, "q", "known_as_of=2026-11-01T00:00:00Z")
    assert _sent(server)["known_as_of"] == "2026-11-01T00:00:00Z"
    assert "namespaces" not in _sent(server)


@pytest.mark.parametrize(
    ("args", "field"),
    [
        (("--top-k", "3", "top_k=4"), "top_k"),
        (("--tag", "a", "tags=b"), "tags"),
        (("query=x",), "query"),
        (("namespace=other",), "namespace"),
        (("org=other",), "org"),
        (("--order", "recent", "order=relevance"), "order"),
        # The default order is sent as no field, and is still the flag's to set.
        (("--order", "relevance", "order=recent"), "order"),
        (("--machine-authored", "include", "machine_authored=exclude"), "machine_authored"),
        (("live_sources:=[]",), "live_sources"),
    ],
)
def test_a_field_set_twice_or_not_read_here_is_refused_before_any_request(
    wired: Wire, capsys: pytest.CaptureFixture[str], args: tuple[str, ...], field: str
) -> None:
    server, (code, out, err) = _search(wired, capsys, _answer(_hit()), "q", *args)
    assert (code, out) == (2, "")
    assert err.startswith(f"loom docs search: {field} ") and err.count("\n") == 1
    assert server.sent(SEARCH) == []


def test_a_token_the_operation_does_not_take_is_a_usage_error(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(knowledge_search=[_answer(_hit())]))
    with pytest.raises(SystemExit) as refused:
        _docs(capsys, "search", "q", "brute_forse=true")
    assert refused.value.code == 2
    assert "brute_forse" in capsys.readouterr().err
    assert server.sent(SEARCH) == []


def _search_in(
    wired: Wire, capsys: pytest.CaptureFixture[str], namespace: str, *args: str
) -> tuple[ScriptedServer, tuple[int, str, str]]:
    """`loom docs search q` with `args` and `--namespace namespace`, its only one."""
    server = wired(ScriptedServer(knowledge_search=[_answer(_hit())]))
    return server, docs(capsys, "search", "q", *args, "--namespace", namespace)


def test_a_namespace_list_is_the_namespace_and_the_namespaces(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--namespace a,b` is sent as the one name `a,b`, or the names after the
    first are not the op's `namespaces`, in their order."""
    server, (code, _, err) = _search_in(wired, capsys, "docs,docs-internal,team")
    assert (code, err) == (0, "")
    assert _sent(server) == {
        "org": "acme",
        "namespace": "docs",
        "query": "q",
        "namespaces": ["docs-internal", "team"],
    }
    searched = KnowledgeSearchInput.model_validate(server.sent(SEARCH)[0])
    assert (searched.namespace, searched.namespaces) == ("docs", ["docs-internal", "team"])


@pytest.mark.parametrize(
    ("namespace", "sent"),
    [
        (" docs , docs-internal ", {"namespace": "docs", "namespaces": ["docs-internal"]}),
        ("docs,,docs-internal,", {"namespace": "docs", "namespaces": ["docs-internal"]}),
        # A repeat is read once, as the op reads it: the first is not sent again.
        (
            "docs,docs-internal,docs,docs-internal",
            {"namespace": "docs", "namespaces": ["docs-internal"]},
        ),
        # A list that leaves one name, its empty items and repeats left out, sends that name
        # as `namespaces`, which keeps the search to it.
        ("docs,", {"namespace": "docs", "namespaces": ["docs"]}),
        (" , docs", {"namespace": "docs", "namespaces": ["docs"]}),
        ("docs,docs", {"namespace": "docs", "namespaces": ["docs"]}),
    ],
)
def test_a_namespace_lists_names_are_stripped_and_an_empty_one_or_a_repeat_left_out(
    wired: Wire, capsys: pytest.CaptureFixture[str], namespace: str, sent: dict[str, Any]
) -> None:
    server, (code, _, err) = _search_in(wired, capsys, namespace)
    assert (code, err) == (0, "")
    assert _sent(server) == {"org": "acme", "query": "q", **sent}


def test_a_namespace_list_of_one_name_keeps_the_search_to_it(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `--namespace docs,` sends no `namespaces`: the server then fans out over
    every namespace the caller reads instead of the one name typed."""
    server, (code, _, err) = _search_in(wired, capsys, "docs,")
    assert (code, err) == (0, "")
    searched = KnowledgeSearchInput.model_validate(server.sent(SEARCH)[0])

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *(name for name in names if name != namespace)]

    async def fanned_out(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a named list fans out")

    monkeypatch.setattr(knowledge_search, "readable_namespaces", readable)
    monkeypatch.setattr(fanout, "fanout_to_search", fanned_out)
    (read, skipped), _ = asyncio.run(knowledge_search._search_scope(searched))
    assert (read, skipped) == (["docs"], [])


@pytest.mark.parametrize("namespace", [",", " , ,"])
def test_a_namespace_list_of_no_name_is_refused_before_any_request(
    wired: Wire, capsys: pytest.CaptureFixture[str], namespace: str
) -> None:
    server, refused = _search_in(wired, capsys, namespace)
    assert refused == (2, "", "loom docs search: --namespace lists no namespace\n")
    assert server.sent(SEARCH) == []


@pytest.mark.parametrize("namespace", ["docs,docs-internal", "docs,"])
def test_a_namespace_list_beside_a_namespaces_token_is_refused_before_any_request(
    wired: Wire, capsys: pytest.CaptureFixture[str], namespace: str
) -> None:
    """Fails when the names of a `--namespace` list and a `namespaces=` token are joined or
    one replaces the other: the field is given once, a list of one name included."""
    server, (code, out, err) = _search_in(wired, capsys, namespace, "namespaces=team")
    assert (code, out) == (2, "")
    assert err == "loom docs search: namespaces is set by a flag and by a field; give it once\n"
    assert server.sent(SEARCH) == []


@pytest.mark.parametrize("namespace", ["team", " team "])
def test_a_single_namespace_is_sent_as_typed(
    wired: Wire, capsys: pytest.CaptureFixture[str], namespace: str
) -> None:
    """Fails when a `--namespace` with no comma is changed or sends `namespaces`."""
    server, (code, _, err) = _search_in(wired, capsys, namespace)
    assert (code, err) == (0, "")
    assert _sent(server) == {"org": "acme", "namespace": namespace, "query": "q"}


def test_a_namespaces_token_beside_a_single_namespace_is_sent(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server, (code, _, err) = _search_in(wired, capsys, "team", "namespaces=zeta")
    assert (code, err) == (0, "")
    assert _sent(server) == {
        "org": "acme",
        "namespace": "team",
        "query": "q",
        "namespaces": ["zeta"],
    }


def test_the_bodies_pass_the_operations_input_models(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    flags = ("--top-k", "3", "--tag", "adr", "--tag", "security", "--since", "2026-12-01")
    more = ("--folder", "docs/", "--exact", "ERR_42", "--order", "recent", "--cursor", "c1")
    more += ("--whole", "--source", "wiki", "--date", "created")
    server, _ = _search(
        wired, capsys, _answer(_hit()), "token validation", *flags, "--until", "2026-12-31", *more
    )
    searched = KnowledgeSearchInput.model_validate(server.sent(SEARCH)[0])
    # The day bounds are times with an offset, as the operation requires.
    assert searched.since is not None and searched.since.utcoffset() is not None
    assert searched.until is not None and searched.until.isoformat() == "2026-12-31T23:59:59+00:00"
    assert (searched.order, searched.search_mode, searched.top_k) == ("recent", "hybrid", 3)
    assert (searched.contains_whole, searched.sources, searched.date) == (True, ["wiki"], "created")
    server = wired(
        ScriptedServer(knowledge_list=[{"prefixes": [], "rows": [], "next_cursor": None}])
    )
    filters = ("--tag", "adr", "--no-tag", "draft", "--since", "2026-12-01")
    _docs(capsys, "ls", "docs/", *filters, "--until", "2026-12-31")
    listed = KnowledgeListInput.model_validate(server.sent("knowledge.list")[0])
    assert (listed.tags, listed.tags_none, listed.delimiter) == (["adr"], ["draft"], "/")
    assert listed.since is not None and listed.since.isoformat() == "2026-12-01T00:00:00+00:00"
    assert listed.until is not None and listed.until.utcoffset() is not None


def test_search_prints_each_hit_with_its_source_date_and_excerpt(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    passage = (
        "Tokens are validated at the edge.\n   \n"
        "A token that fails the check is refused.\nThe refusal names no id.\nFourth.\nFifth.\n"
    )
    hits = [
        _hit(
            "docs/adr/0001.md",
            passage,
            title="Token validation",
            source_modified_at="2026-11-30T09:12:00Z",
            section="Security > Tokens",
            revision=3,
            locator={"line_start": 10, "line_end": 24},
            synced_from={"name": "wiki", "kind": "notion", "document_id": "p1"},
            source_link="https://wiki.example.com/adr/1",
        ),
        # Another namespace's hit is named by its knowledge address; a document with no
        # date of its own shows its write time; no where line without a place or a link.
        _hit(
            "runbooks/rollback.md",
            "Roll back by redeploying the previous tag.",
            namespace="zeta",
            ingested_at="2026-10-02T08:00:00Z",
        ),
        _hit("deck.pdf", "x" * 200, format="pdf", locator={"page_start": 2, "page_end": 3}),
        _hit(
            "conf.toml",
            "the whole chunk",
            span="port = 7777",
            locator={"key_path": "server.port", "line_start": 3, "line_end": 3},
        ),
    ]
    _, (code, out, err) = _search(wired, capsys, _answer(*hits), "token validation")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "docs/adr/0001.md\t2026-11-30T09:12:00Z\tToken validation",
        "  Security > Tokens  revision 3, lines 10-24  synced from wiki (notion)  "
        "https://wiki.example.com/adr/1",
        "    Tokens are validated at the edge.",
        "    A token that fails the check is refused.",
        "    The refusal names no id. …",
        "knowledge:zeta/runbooks/rollback.md\t2026-10-02T08:00:00Z\t",
        "    Roll back by redeploying the previous tag.",
        "deck.pdf\t2026-01-02T03:04:05Z\t",
        "  pages 2-3",
        "    " + "x" * 160 + "…",
        "conf.toml\t2026-01-02T03:04:05Z\t",
        "  key server.port",
        "    port = 7777",
        "",
    ]


def test_a_hit_names_when_its_item_was_created_where_it_was_synced_from_and_its_grade(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a hit's line leaves out its creation time, the source, kind and time its
    copy was synced from, or a grade an admin gave its source, or when it prints the
    default grade `unrated`."""
    origin = {
        "name": "wiki",
        "kind": "notion",
        "document_id": "p1",
        "synced_at": "2031-02-03T04:05:06+00:00",
    }
    hits = [
        _hit(
            "a.md",
            created_at="2030-03-04T05:06:07+00:00",
            synced_from=origin,
            authority="primary",
        ),
        _hit("b.md", created_at=None, authority="unrated"),
    ]
    _, (code, out, err) = _search(wired, capsys, _answer(*hits), "q")
    assert (code, err) == (0, "")
    assert out.split("\n")[:5] == [
        "a.md\t2026-01-02T03:04:05Z\t",
        "  created 2030-03-04T05:06:07+00:00  synced from wiki (notion) "
        "2031-02-03T04:05:06+00:00  authority primary",
        "    text",
        "b.md\t2026-01-02T03:04:05Z\t",
        "    text",
    ]
    # --json prints the answer, its evidence included.
    _, (code, out, _) = _search(wired, capsys, _answer(*hits), "q", "--json")
    assert json.loads(out)["results"] == hits


@pytest.mark.parametrize(
    ("hit", "place"),
    [
        ({"format": "pptx", "locator": {"page_start": 4, "page_end": 4}}, "slide 4"),
        ({"format": "pptx", "locator": {"page_start": 2, "page_end": 3}}, "slides 2-3"),
        ({"format": "pdf", "locator": {"page_start": 7}}, "page 7"),
        ({"locator": {"sheet": "Orders", "row_start": 2, "row_end": 40}}, "Orders, rows 2-40"),
        ({"locator": {"row_start": 5, "row_end": 5}}, "row 5"),
        ({"locator": {"line_start": 9}}, "line 9"),
        ({"locator": None}, ""),
        ({}, ""),
    ],
)
def test_a_hits_place_is_read_from_its_locator(hit: dict[str, Any], place: str) -> None:
    assert cli_docs_search._where(hit) == place


def test_a_meeting_or_chat_hit_says_who_spoke_where_and_when(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a transcript hit prints no speakers, offset or UTC time, lists more
    than three names, or when a hit of a meeting with no turn placed prints an empty
    line."""
    first = {"speaker": "Ben", "said_at": "2026-11-03T14:12:05+00:00", "char_start": 0}
    meeting = {
        "kind": "meeting",
        "time_precision": "turn",
        "speakers": ["Ben", "Ana", "Cy", "Dee", "Eli"],
        "offset_text": "12:34 into the recording",
        "turns": [first],
    }
    chat = {"kind": "chat", "time_precision": "turn", "speakers": ["Ana"], "turns": [first]}
    bare = {"kind": "meeting", "time_precision": "section", "speakers": [], "turns": []}
    hits = [
        _hit("zoom://m/1", "Ben: drop the cache", discussion=meeting),
        _hit("slack://t/1", "Ana: agreed", discussion=chat),
        _hit("zoom://m/2", "no map yet", discussion=bare),
    ]
    _, (code, out, _) = _search(wired, capsys, _answer(*hits), "cache")
    assert code == 0
    assert out.split("\n")[:8] == [
        "zoom://m/1\t2026-01-02T03:04:05Z\t",
        "  Ben, Ana, Cy and 2 more · 12:34 into the recording · 2026-11-03 14:12 UTC",
        "    Ben: drop the cache",
        "slack://t/1\t2026-01-02T03:04:05Z\t",
        "  Ana · 2026-11-03 14:12 UTC",
        "    Ana: agreed",
        "zoom://m/2\t2026-01-02T03:04:05Z\t",
        "    no map yet",
    ]


def test_a_hit_at_a_record_time_says_when_it_was_recorded_and_what_happened_since(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    hits = [
        _hit(
            "a.md",
            section="Intro",
            since="changed",
            recorded_at="2026-10-30T08:00:00Z",
            restored_since=True,
            source_link="https://wiki.example.com/a",
        ),
        _hit("b.md", since="current", recorded_at="2026-10-30T09:00:00Z"),
    ]
    coverage = {"clock": "record", "complete": True, "summary": "As recorded then.", "gaps": []}
    answer = _answer(*hits, coverage=coverage)
    _, (code, out, _) = _search(wired, capsys, answer, "q", "known_as_of=2026-11-01T00:00:00Z")
    assert code == 0
    assert out.split("\n")[:6] == [
        "a.md\t2026-01-02T03:04:05Z\t",
        "  Intro  recorded 2026-10-30T08:00:00Z  changed since  may have been deleted then  "
        "https://wiki.example.com/a",
        "    text",
        "b.md\t2026-01-02T03:04:05Z\t",
        "  recorded 2026-10-30T09:00:00Z",
        "    text",
    ]


def test_a_hit_of_an_earlier_build_prints_no_none(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    # An answer of a build one release behind has none of the newer keys.
    bare = {"source_uri": "a.md", "chunk_idx": 0, "content": "text", "tags": [], "similarity": 0.5}
    _, (code, out, err) = _search(wired, capsys, _answer(bare), "q", "--explain")
    assert (code, err) == (0, "")
    assert out == "a.md\t\t\n  score 0.0000  similarity 0.500\n    text\n"


def test_the_rank_line_prints_a_skipped_rerank_as_the_server_words_it(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the line rewords the server's sentence for a reranker it skipped, drops
    it, or reads a skip into an answer whose reranker ordered the hits."""

    def line(**fields: Any) -> str:
        _, (code, out, _) = _search(wired, capsys, _answer(_hit(), **fields), "q")
        assert code == 0
        return out.partition("\n\n")[2]

    def skipped(words: str) -> dict[str, Any]:
        rerank = {"endpoint": "fixture", "state": "skipped", "reason": "timeout", "words": words}
        leg = {"leg": "knowledge", "state": "complete", "rerank": rerank}
        return {"coverage": {"complete": True, "summary": "", "legs": [leg]}}

    assert line(lexical_methods=["postings"], **skipped("Rerank skipped: timed out.")) == (
        "ranked by: lexical search postings; Rerank skipped: timed out.\n"
    )
    assert line(**skipped("Rerank skipped: a reason this build has no words for.")) == (
        "ranked by: Rerank skipped: a reason this build has no words for.\n"
    )
    applied = {"leg": "knowledge", "rerank": {"endpoint": "fixture", "state": "applied"}}
    coverage = {"complete": True, "summary": "", "legs": [applied]}
    assert line(reranked_by="fixture", coverage=coverage) == "ranked by: reranked by fixture\n"


def test_the_rank_line_names_the_index_and_the_scan(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    def ranked(*args: str, **methods: Any) -> tuple[ScriptedServer, str]:
        server, (code, out, _) = _search(wired, capsys, _answer(_hit(), **methods), "q", *args)
        assert code == 0
        # One empty line stands between the hits and the lines after them.
        head, _, rest = out.partition("\n\n")
        assert head == "a.md\t2026-01-02T03:04:05Z\t\n    text"
        return server, rest

    indexed = {"vector_methods": ["hnsw"], "lexical_methods": ["postings"]}
    assert ranked(**indexed)[1] == "ranked by: vector search hnsw index; lexical search postings\n"
    scanned = {
        "vector_methods": ["brute_force"],
        "vector_index_skipped": [{"namespace": "team", "reason": "requested"}],
        "lexical_methods": ["postings"],
    }
    server, line = ranked("brute_force=true", **scanned)
    assert _sent(server)["brute_force"] is True
    assert line == (
        "ranked by: vector search brute force (team: brute force requested); "
        "lexical search postings\n"
    )
    both = {
        "vector_methods": ["hnsw", "brute_force"],
        # A reason this build has no words for is printed as the server sent it.
        "vector_index_skipped": [
            {"namespace": "team", "reason": "merging"},
            {"namespace": "zeta", "reason": "cold_start"},
        ],
        "lexical_methods": ["postings", "text"],
        "reranked_by": "cross-encoder",
        "tie_shortlisted_legs": ["lexical"],
    }
    assert ranked(**both)[1] == (
        "ranked by: vector search hnsw index and brute force (team: index merging, zeta: "
        "cold_start); lexical search postings and text; reranked by cross-encoder; more "
        "passages matched the words equally than the page holds, so the closest in meaning "
        "are shown\n"
    )
    assert ranked("--order", "recent")[1] == "ranked by: date, newest first\n"
    # A server that names no method: no line. No hit: no line.
    _, (code, out, _) = _search(wired, capsys, _answer(_hit()), "q")
    assert (code, out) == (0, "a.md\t2026-01-02T03:04:05Z\t\n    text\n")
    assert _search(wired, capsys, _answer(**indexed), "q")[1] == (1, "", "")
    assert _search(wired, capsys, _answer(), "q", "--order", "recent")[1] == (1, "", "")


def test_explain_adds_each_hits_scores(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    hits = [
        _hit(
            "a.md",
            section="Intro",
            score=0.03278,
            lexical_score=7.311,
            keys_matched=["orders.id", "orders.total"],
            siblings_folded=2,
            noise=True,
        ),
        _hit("b.md", score=0.5, lexical_score=0.0, similarity=0.4),
        _hit("c.md", source="knowledge_recent", similarity=0.0),
    ]
    plain, (_, without, _) = _search(wired, capsys, _answer(*hits), "q")
    explained, (code, out, err) = _search(wired, capsys, _answer(*hits), "q", "--explain")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "a.md\t2026-01-02T03:04:05Z\t",
        "  Intro",
        "  score 0.0328  similarity 0.812  lexical 7.31  keys orders.id, orders.total  "
        "folded 2  noise",
        "    text",
        "b.md\t2026-01-02T03:04:05Z\t",
        "  score 0.5000  similarity 0.400",
        "    text",
        "c.md\t2026-01-02T03:04:05Z\t",
        "  not scored: ordered by date",
        "    text",
        "",
    ]
    assert "score" not in without
    # The flag changes what is printed, never what is asked.
    assert _sent(plain) == _sent(explained)


def test_a_table_answer_prints_the_hits_it_holds(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """`format=table` sends the hits as `columns`, `rows` and `constants`: fails when the
    command prints no passage, or exits as if none matched, for hits a table holds, or
    when `fields` and `snippet_chars` do not reach the request."""
    from server.transport.reply_shaping import tabulate_items

    hits = [
        _hit("docs/adr/0001.md", "Tokens are validated.", title="Token validation", revision=3),
        _hit("runbooks/rollback.md", "Roll back.", locator={"line_start": 4, "line_end": 9}),
    ]
    _, objects = _search(wired, capsys, _answer(*hits), "q")
    table = tabulate_items(_answer(*hits), ["results"])
    assert "results" not in table and "locator.line_start" in table["columns"]
    tokens = ("format=table", "fields=title", "fields=content", "snippet_chars=300")
    server, tabled = _search(wired, capsys, table, "q", *tokens)
    assert tabled == objects and tabled[0] == 0
    sent = _sent(server)
    assert (sent["format"], sent["fields"], sent["snippet_chars"]) == (
        "table",
        ["title", "content"],
        300,
    )
    # `--json` prints the answer as it came, and a table of hits is a match.
    _, (code, out, _) = _search(wired, capsys, table, "q", "format=table", "--json")
    assert code == 0 and json.loads(out)["rows"] == table["rows"]
    _, result = _search(wired, capsys, _answer(), "q", "format=table")
    assert result == (1, "", "")


def test_a_page_ordered_by_date_names_its_cursor(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = _answer(_hit(source="knowledge_recent"), next_cursor="c2")
    _, (code, out, _) = _search(wired, capsys, answer, "q", "--order", "recent")
    assert code == 0
    assert out.split("\n")[-4:] == ["", "ranked by: date, newest first", "more: --cursor c2", ""]
    # A page can hold no hit and still name the next one.
    _, result = _search(wired, capsys, _answer(next_cursor="c3"), "q", "--order", "recent")
    assert result == (1, "more: --cursor c3\n", "")


def test_an_answer_cut_to_its_reply_chars_names_the_page_that_reads_the_rest(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    cut = {
        "reason": "reply_budget",
        "dropped": 4,
        "next": {"op": SEARCH, "arguments": {"page": "page/abc@1", "query": "q"}},
    }
    answer = _answer(_hit(), truncated=True, cut=cut, next_cursor=None)
    server, (code, out, _) = _search(wired, capsys, answer, "q", "--reply-chars", "4000")
    assert code == 0 and _sent(server)["reply_chars"] == 4000
    assert out.endswith("\nmore: --page page/abc@1\n")
    server, _ = _search(
        wired, capsys, _answer(_hit()), "q", "--reply-chars", "4000", "--page", "page/abc@1"
    )
    assert _sent(server) == {
        "org": "acme",
        "namespace": "team",
        "query": "q",
        "reply_chars": 4000,
        "page": "page/abc@1",
    }
    # A page can hold no hit, every one withheld since, and still name the next one.
    _, result = _search(wired, capsys, _answer(truncated=True, cut=cut), "q", "--page", "p")
    assert result == (1, "more: --page page/abc@1\n", "")


def test_skipped_namespaces_coverage_and_notes(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    _, (_, out, _) = _search(wired, capsys, _answer(_hit(), namespaces_skipped=["b", "c"]), "q")
    assert out.endswith("\n\nnot searched: b, c; name one with --namespace to search it\n")
    names = [f"ns{i}" for i in range(23)]
    _, (_, out, _) = _search(wired, capsys, _answer(_hit(), namespaces_skipped=names), "q")
    assert out.endswith(
        f"\n\nnot searched: {', '.join(names[:20])} and 3 more; name one with --namespace "
        "to search it\n"
    )
    coverage = {
        "clock": "record",
        "complete": False,
        "summary": "Documents as recorded at 2026-11-01; one kind is not covered.",
        "gaps": [{"reason": "written before history was kept", "count": 4}],
    }
    answer = _answer(_hit(), coverage=coverage, degraded=["lexical leg unavailable"])
    _, (code, out, err) = _search(wired, capsys, answer, "q", "known_as_of=2026-11-01T00:00:00Z")
    assert code == 0
    assert out == "a.md\t2026-01-02T03:04:05Z\t\n    text\n"
    assert err.split("\n") == [
        "  not covered: written before history was kept (4)",
        "Documents as recorded at 2026-11-01; one kind is not covered.",
        "degraded: lexical leg unavailable",
        "",
    ]
    # --json prints the answer alone on standard output, which holds its own notes; what
    # it did not cover is said on standard error.
    _, (code, out, err) = _search(wired, capsys, answer, "q", "--json", "--explain")
    assert (code, json.loads(out)) == (0, answer)
    assert err.split("\n") == [
        "  not covered: written before history was kept (4)",
        "Documents as recorded at 2026-11-01; one kind is not covered.",
        "",
    ]


def test_the_summary_of_a_present_answer_is_said_on_standard_error_when_it_is_not_complete(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a complete answer for the present adds a coverage line, or when the
    summary of an incomplete one (a source behind its lag bound) is not the server's
    sentence on standard error, with or without --json, or changes standard output."""
    whole = {"complete": True, "summary": "Searched documents.", "legs": []}
    _, (_, plain, err) = _search(wired, capsys, _answer(_hit(), coverage=whole), "q")
    assert "Searched documents." not in plain + err
    behind = "Searched documents; wiki is behind (last synced 2026-11-30 09:00 UTC)."
    partly = {**whole, "complete": False, "summary": behind}
    _, (_, out, err) = _search(wired, capsys, _answer(_hit(), coverage=partly), "q")
    assert (out, err) == (plain, f"{behind}\n")
    _, (_, out, err) = _search(wired, capsys, _answer(_hit(), coverage=partly), "q", "--json")
    assert json.loads(out)["coverage"] == partly and err == f"{behind}\n"


def test_search_exit_codes(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    assert _search(wired, capsys, _answer(_hit()), "q")[1][0] == 0
    assert _search(wired, capsys, _answer(), "q")[1] == (1, "", "")
    assert _search(wired, capsys, _answer(), "q", "--json")[1][0] == 1
    refusal = {
        "detail": {
            "code": "VALIDATION_FAILED",
            "message": "Input validation failed",
            "errors": [{"loc": ["since"], "msg": "Input should have timezone info"}],
        }
    }
    wired(ScriptedServer(knowledge_search=[(422, refusal)]))
    assert _docs(capsys, "search", "q", "--since", "2026-12-01T00:00:00") == (
        2,
        "",
        "loom docs search: Input validation failed (VALIDATION_FAILED)\n"
        "  since: Input should have timezone info\n",
    )
    # A filter the server did not apply: its unfiltered answer is not shown as the answer.
    unfiltered = _answer(_hit(), ignored_args=["since"])
    for more in ((), ("--json",)):
        assert _search(wired, capsys, unfiltered, "q", "--since", "2026-12-01", *more)[1] == (
            2,
            "",
            "this server does not support since; nothing was printed\n",
        )
    # A server a release behind ignores the whole-identifier, source and date fields.
    for field, flags in (
        ("contains_whole", ("--exact", "x-ab-12", "--whole")),
        ("sources", ("--source", "wiki")),
        ("date", ("--date", "created")),
    ):
        older = _answer(_hit(), ignored_args=[field])
        assert _search(wired, capsys, older, "q", *flags)[1] == (
            2,
            "",
            f"this server does not support {field}; nothing was printed\n",
        )
    # A record time the server did not read answers today's documents: refused.
    _, (code, out, err) = _search(
        wired, capsys, _answer(_hit()), "q", "known_as_of=2026-11-01T00:00:00Z"
    )
    assert (code, out) == (2, "")
    assert err.startswith("loom docs search: ")


def test_a_hostile_title_is_escaped_on_a_terminal(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    red = "\x1b[31m"
    answer = _answer(
        _hit(f"a{red}.md", f"text{red}\x07", title=f"T{red}\x07", section=f"S{red}"),
        reranked_by=f"model{red}",
    )
    _, (_, out, _) = _search(wired, capsys, answer, "q")
    assert out.split("\n") == [
        f"a{red}.md\t2026-01-02T03:04:05Z\tT{red}\x07",
        f"  S{red}",
        f"    text{red}\x07",
        "",
        f"ranked by: reranked by model{red}",
        "",
    ]
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    _, (_, out, _) = _search(wired, capsys, answer, "q")
    assert out.split("\n") == [
        "a\\x1b[31m.md\t2026-01-02T03:04:05Z\tT\\x1b[31m\\x07",
        "  S\\x1b[31m",
        "    text\\x1b[31m\\x07",
        "",
        "ranked by: reranked by model\\x1b[31m",
        "",
    ]
