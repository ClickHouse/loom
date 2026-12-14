"""`document_checks.run_checks` over stubbed stores: what each rule finds, how a finding
names its documents and sections, what a report leaves unchecked or unnamed, and how its
samples page. The statements themselves run in test_document_checks_sql.py."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.code.app.repo_scope import Repository
from server.code.domain.index.repos import RegistryUnread
from server.core.errors import BackendUnavailableError
from server.knowledge.app import copy_freshness, marks_read
from server.knowledge.app import document_checks as dc
from server.knowledge.app.link_targets import TargetHead
from server.knowledge.domain import check_rules
from server.knowledge.domain.check_rules import CODES
from server.knowledge.domain.section_split import SEPARATOR
from server.knowledge.domain.sections import DOCUMENT_KEY, PREAMBLE_ADDRESS, SectionCol
from server.knowledge.store.document_parses import MdLinkRow, ParseCoverage
from tests.unit.withheld_copies import withhold

ORG, NS = "o", "docs"
REPO = Repository("a1b2c3d4e5", "acme/app", "acme-app")
SETUP = SectionCol("k-setup", ["Guide", "Setup"], 1, 2, 10, 90, "h", "", "", "")
INTRO = SectionCol("k-intro", ["Intro"], 1, 1, 100, 200, "h", "", "", "")


def _anchor(uri: str, key: str, **kw: Any) -> dict[str, Any]:
    return {
        "source_uri": uri,
        "anchor_key": key,
        "section_key": "k-setup",
        "section_path": ["Guide", "Setup"],
        "channel": "frontmatter",
        "kind": "symbol",
        "declared": "server/app.py#main",
        "state": "missing",
        "reason": "",
        "repo_id": REPO.repo_id,
        **kw,
    }


def _link(
    uri: str, line: int, raw: str, *, ns: str = "", target: str = "", ordinal: int = 0
) -> MdLinkRow:
    return MdLinkRow(
        source_uri=uri,
        ordinal=ordinal or line,
        section_key="k-intro",
        line=line,
        raw=raw,
        target_namespace=ns,
        target_uri=target or raw,
    )


def _part(how: str, closed: int, **kw: Any) -> dict[str, Any]:
    return {
        "channel": "automatic",
        "state": "changed",
        "change_kind": "body",
        "def_kind": "leaf",
        "how": how,
        "closer": "agent",
        "format_only": 0,
        "closed": closed,
        **kw,
    }


def _after(rows: list[Any], after: Any, key: Any) -> list[Any]:
    return [r for r in rows if after is None or key(r) > tuple(after)]


class World:
    """The stores a document check reads, each answer replaceable, the calls recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: dict[str, list[Any]] = {}
        self.fail: dict[str, Exception] = {}
        self.coverage = ParseCoverage(live=4, unparsed=0, before_links=0, links_cut=0)
        self.repo_ids: list[str] = []
        self.anchors: list[dict[str, Any]] = []
        self.warned: list[tuple[str, str]] = []
        self.own: list[MdLinkRow] = []
        self.cross: list[MdLinkRow] = []
        self.present: set[str] = set()
        self.readable: set[tuple[str, str]] = set()
        self.heads: dict[tuple[str, str], TargetHead] = {}
        self.gone: list[tuple[str, str, str]] = []
        self.sections: dict[str, list[SectionCol]] = {}
        self.reads = {REPO.code_namespace: True}
        self.holding = ["docs"]
        self.parts: list[dict[str, Any]] = []
        p = monkeypatch.setattr
        p(dc.parses, "parse_coverage", self._read("parse_coverage", lambda *_, **__: self.coverage))
        p(
            dc.parses,
            "repos_of_namespaces",
            self._read("repos", lambda *_, limit: self.repo_ids[:limit]),
        )
        p(dc, "repositories_by_id", lambda org: {REPO.repo_id: REPO})
        p(
            dc.document_anchors,
            "broken",
            self._read(
                "broken",
                lambda *_, after, limit, **__: _after(
                    self.anchors, after, lambda r: (r["source_uri"], r["anchor_key"])
                )[:limit],
            ),
        )
        p(
            dc.parses,
            "warned",
            self._read(
                "warned",
                lambda *_, after_uri, limit, **__: [w for w in self.warned if w[0] >= after_uri][
                    :limit
                ],
            ),
        )
        p(
            dc.parses,
            "unresolved_links",
            self._read(
                "unresolved_links",
                lambda *_, after, limit, **__: _after(
                    self.own, after, lambda r: (r["source_uri"], r["ordinal"])
                )[:limit],
            ),
        )
        p(
            dc.parses,
            "cross_links",
            self._read("cross_links", lambda *_, limit, **__: self.cross[:limit]),
        )
        p(dc.memory_links, "present_paths", self._read("present_paths", lambda *_: self.present))
        p(
            dc.link_targets,
            "readable",
            self._read("readable", lambda _org, targets: set(targets) & self.readable),
        )
        p(
            dc.link_targets,
            "heads",
            self._read(
                "heads",
                lambda _org, targets: {t: self.heads[t] for t in targets if t in self.heads},
            ),
        )
        p(
            dc.document_links,
            "gone_sources",
            self._read(
                "gone_sources",
                lambda *_, after, limit, **__: _after(self.gone, after, lambda r: (r[0], r[1]))[
                    :limit
                ],
            ),
        )
        p(
            dc.parses,
            "sections_of_many",
            self._read(
                "sections_of_many",
                lambda _org, keys: {k: self.sections[k[1]] for k in keys if k[1] in self.sections},
            ),
        )

        world = self

        class Readers:
            def __init__(self, org: str) -> None:
                pass

            async def reads_many(self, names: list[str]) -> dict[str, bool]:
                return {n: world.reads.get(n, False) for n in names}

        p(dc, "CodeReaders", Readers)
        p(
            dc.marks_read,
            "repo_namespaces",
            self._read("repo_namespaces", lambda *_, **__: self.holding),
        )
        p(dc.marks_read, "event_namespaces", self._read("event_namespaces", lambda *_, **__: []))
        p(
            dc.document_marks,
            "precision_counts",
            self._read("precision_counts", lambda *_, **__: (self.parts, 2)),
        )

    def _read(self, name: str, answer: Any) -> Any:
        async def read(*args: Any, **kw: Any) -> Any:
            self.calls.setdefault(name, []).append((args, kw))
            if name in self.fail:
                raise self.fail[name]
            return answer(*args, **kw)

        return read


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


async def _hides(source_uri: str) -> bool:
    """The `hides` knowledge.inspect hands the check: the namespace's withheld copies."""
    return (await copy_freshness.withheld(ORG, [NS])).hides(NS, source_uri)


async def _run(codes: Any = CODES, **kw: Any) -> dc.DocumentChecks:
    given = {
        "sample_limit": 20,
        "hides": _hides,
        "mark_namespaces": marks_read.MarkNamespaces(ORG, op=dc.SOURCE_OP),
        **kw,
    }
    return await dc.run_checks(ORG, NS, codes=codes, **given)


def _by_code(out: dc.DocumentChecks) -> dict[str, Any]:
    return {f.code: f for f in out.findings}


@pytest.mark.asyncio
async def test_each_code_is_a_finding_with_its_kind_severity_and_refs(world: World) -> None:
    world.repo_ids = [REPO.repo_id]
    world.anchors = [_anchor("a.md", "k1")]
    world.parts = [_part("confirmed", 9), _part("text_changed", 1)]
    out = await _run()
    assert [f.code for f in out.findings] == list(CODES) and out.rules_run == list(CODES)
    for f in out.findings:
        check = dc.CHECKS[f.code]
        assert (f.kind, f.rule_version, f.refs) == (
            check.contract.kind,
            check.contract.version,
            check.refs,
        )
        assert (f.detail, f.remedy, f.source_op) == (
            check.detail,
            check.remedy,
            "knowledge.inspect",
        )
    found = _by_code(out)
    assert (found["anchor_broken"].severity, found["anchor_broken"].count) == ("warning", 1)
    assert found["anchor_broken"].share == 0.25
    low = found["anchor_precision_low"]
    assert (low.kind, low.window_seconds, low.count, low.population) == (
        "usage_heuristic",
        30 * 86_400,
        1,
        1,
    )
    # one repository, low in its channel and its change kind, each naming its switch
    assert [(k.repo, k.dimension, k.value, k.closed, k.precision) for k in low.repositories] == [
        (REPO.repo_id, "change_kind", "body", 10, 0.1),
        (REPO.repo_id, "channel", "automatic", 10, 0.1),
    ]
    assert all(k.remedy for k in low.repositories)
    assert out.precision[REPO.repo_id].confirms.by_agent == 9


@pytest.mark.asyncio
async def test_a_clean_rule_is_info_with_count_0(world: World) -> None:
    out = await _run()
    for f in out.findings:
        assert (f.severity, f.count, f.sections, f.samples_complete) == ("info", 0, [], True)
        assert f.next_sample_cursor is None and f.share == 0.0
    assert out.skipped == [] and out.rules_skipped == {}


@pytest.mark.asyncio
async def test_a_finding_names_document_and_section_for_each_place(world: World) -> None:
    world.anchors = [_anchor("a.md", "k1"), _anchor("b.md", "k2", section_key="gone-key")]
    world.own = [_link("a.md", 104, "intro.md"), _link("c.md", 3, "x.md")]
    world.sections = {"a.md": [SETUP, INTRO], "b.md": [SETUP]}
    world.sections["c.md"] = [SectionCol("k-intro", [], 0, 0, 0, 50, "h", "", "", "")]
    found = _by_code(await _run(["anchor_broken", "document_link_broken"]))
    assert [(s.source_uri, s.section) for s in found["anchor_broken"].sections] == [
        ("a.md", "Setup"),
        # a key the record lacks is named by the path the anchor row holds
        ("b.md", f"Guide{SEPARATOR}Setup"),
    ]
    links = found["document_link_broken"]
    assert [(s.source_uri, s.section, s.line) for s in links.sections] == [
        ("a.md", "Intro", 104),
        ("c.md", PREAMBLE_ADDRESS, 3),
    ]
    assert links.samples == ["a.md", "c.md"] and links.count == 2
    assert links.sections[0].detail == "link to `intro.md`: no Loom document there"
    # the sections of every listed document are read once
    assert len(world.calls["sections_of_many"]) == 1


@pytest.mark.asyncio
async def test_an_anchor_detail_names_no_path_commit_or_author(world: World) -> None:
    world.anchors = [
        _anchor("a.md", "k1"),
        _anchor("a.md", "k2", state="unresolved", reason="ambiguous", declared="`Store`"),
        _anchor("a.md", "k3", state="unresolved", reason="no_definition", kind="file"),
        # a file two repositories in scope hold: the row is in neither
        _anchor(
            "a.md",
            "k4",
            state="unresolved",
            reason="ambiguous",
            kind="file",
            repo_id="",
            declared="docs/setup.md",
        ),
    ]
    (f,) = (await _run(["anchor_broken"])).findings
    assert [s.detail for s in f.sections] == [
        "`server/app.py#main` (frontmatter symbol): missing — nothing at the indexed head",
        "``Store`` (frontmatter symbol): unresolved — several definitions by that name",
        "`server/app.py#main` (frontmatter file): unresolved — no definition by that name",
        "`docs/setup.md` (frontmatter file): unresolved — held by several repositories in scope",
    ]
    assert f.count == 1  # one document


@pytest.mark.asyncio
async def test_anchor_invalid_reports_four_warning_codes_only(world: World) -> None:
    warnings = [
        {"code": code, "declared": "x", "channel": "", "section": "Setup", "detail": ""}
        for code in (
            "bad_syntax",
            "glob_matches_nothing",
            "no_repository_scope",
            "symbol_unresolved",
            "limit_exceeded",
            "repository_unknown",
        )
    ]
    world.warned = [("a.md", json.dumps(warnings))]
    (f,) = (await _run(["anchor_invalid"])).findings
    assert len(f.sections) == 4 and {s.section for s in f.sections} == {"Setup"}
    assert f.count == 1


@pytest.mark.asyncio
async def test_derived_from_gone_names_no_source(world: World) -> None:
    world.gone = [("a.md", "11", "deleted"), ("a.md", "12", "gone")]
    (f,) = (await _run(["derived_from_gone"])).findings
    assert [(s.section, s.detail) for s in f.sections] == [
        ("", "a source it was built from was deleted"),
        ("", "a source it was built from is no longer available"),
    ]
    assert f.count == 1


@pytest.mark.asyncio
async def test_unreadable_and_missing_cross_namespace_targets_read_alike(world: World) -> None:
    head = TargetHead(1, "sha", "-", False, 1)
    world.cross = [
        _link("a.md", 1, "knowledge:team/live.md", ns="team", target="live.md"),
        _link("a.md", 2, "knowledge:team/missing.md", ns="team", target="missing.md"),
        _link("a.md", 3, "knowledge:secret/x.md", ns="secret", target="x.md"),
        _link("a.md", 4, "knowledge:team/deleted.md", ns="team", target="deleted.md"),
    ]
    world.readable = {("team", "live.md"), ("team", "missing.md"), ("team", "deleted.md")}
    world.heads = {
        ("team", "live.md"): head,
        ("team", "deleted.md"): TargetHead(1, "sha", "-", True, 0),
        ("secret", "x.md"): head,
    }
    (f,) = (await _run(["document_link_broken"])).findings
    assert [s.line for s in f.sections] == [2, 3, 4]
    for s, link in zip(f.sections, world.cross[1:], strict=True):
        assert s.detail == f"link to `{link['raw']}`: no Loom document there"


@pytest.mark.asyncio
async def test_a_link_to_a_repository_file_the_index_holds_is_not_broken(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace is the repository's trunk, where its mirror writes its documents. An
    address naming another repository is checked as an address, whatever path the
    namespace's index holds."""
    trunk = Repository(REPO.repo_id, REPO.name, NS)
    monkeypatch.setattr(dc, "repositories_by_id", lambda org: {REPO.repo_id: trunk})
    world.own = [
        _link("a.md", 1, "README.md", target="repo-doc:a1b2c3d4e5:README.md"),
        _link("a.md", 2, "GONE.md", target="repo-doc:a1b2c3d4e5:GONE.md"),
        _link("a.md", 3, "README.md", target="repo-doc:ffffffffff:README.md"),
    ]
    world.present = {"README.md"}
    (f,) = (await _run(["document_link_broken"])).findings
    assert [s.line for s in f.sections] == [2, 3]
    ((args, _),) = world.calls["present_paths"]
    assert args == (ORG, NS, ["README.md", "GONE.md"])
    # outside the repository's trunk, the mirror writes none of its documents
    monkeypatch.setattr(dc, "repositories_by_id", lambda org: {REPO.repo_id: REPO})
    (f,) = (await _run(["document_link_broken"])).findings
    assert [s.line for s in f.sections] == [1, 2, 3]


@pytest.mark.asyncio
async def test_documents_behind_their_parse_record_are_not_checked_and_say_so(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dc.settings, "code_doc_anchors_enabled", True)
    world.coverage = ParseCoverage(live=4, unparsed=1, before_links=2, links_cut=0)
    out = await _run(["anchor_invalid", "document_link_broken", "derived_from_gone"])
    found = _by_code(out)
    assert not found["anchor_invalid"].samples_complete
    assert not found["document_link_broken"].samples_complete
    assert found["derived_from_gone"].samples_complete
    assert out.skipped == [
        "anchor_invalid: 1 document was not checked: its parse record is older than this "
        "release or behind its text",
        "document_link_broken: 3 documents were not checked: their parse record is older "
        "than this release or behind their text",
    ]


@pytest.mark.asyncio
async def test_the_note_says_when_the_anchor_worker_is_off(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dc.settings, "code_doc_anchors_enabled", False)
    world.coverage = ParseCoverage(live=4, unparsed=1, before_links=2, links_cut=0)
    out = await _run(["anchor_invalid", "document_link_broken"])
    assert [line.partition("; ")[2] for line in out.skipped] == [
        "the anchor worker's reconcile leg parses it and is off on this server",
        "the anchor worker's reconcile leg parses them and is off on this server",
    ]


@pytest.mark.asyncio
async def test_documents_holding_more_links_than_their_record_keeps_say_so(world: World) -> None:
    """The links past a record's first 500 were never stored: the finding is partial and
    `skipped` names the documents, so they never read as clean."""
    world.coverage = ParseCoverage(live=4, unparsed=0, before_links=0, links_cut=2)
    out = await _run(["document_link_broken"])
    (f,) = out.findings
    assert f.count == 0 and not f.samples_complete
    assert out.skipped == [
        "document_link_broken: 2 documents hold more than 500 links: those past the 500th "
        "were not checked; the count is a floor"
    ]
    world.coverage = ParseCoverage(live=4, unparsed=0, before_links=0, links_cut=1)
    (line,) = (await _run(["document_link_broken"])).skipped
    assert line.startswith("document_link_broken: 1 document holds more than 500 links:")


@pytest.mark.asyncio
async def test_withheld_copies_are_counted_and_not_named(world: World) -> None:
    copy = withhold(ORG, NS)
    world.gone = [("a.md", "1", "gone"), (copy, "2", "gone")]
    (f,) = (await _run(["derived_from_gone"])).findings
    assert f.count == 2 and [s.source_uri for s in f.sections] == ["a.md"]
    assert not f.samples_complete


@pytest.mark.asyncio
async def test_a_withheld_copy_answers_as_an_address_that_holds_nothing(world: World) -> None:
    copy = withhold(ORG, NS)
    world.gone = [(copy, "2", "gone")]
    hidden = await _run(source_uri=copy)
    assert "gone_sources" not in world.calls and "parse_coverage" not in world.calls
    world.gone = []
    world.coverage = ParseCoverage(live=0, unparsed=0, before_links=0, links_cut=0)
    empty = await _run(source_uri="docs/none.md")
    assert [f.model_dump() for f in hidden.findings] == [f.model_dump() for f in empty.findings]
    assert hidden.skipped == empty.skipped


@pytest.mark.asyncio
async def test_a_rule_whose_read_fails_is_skipped_by_name_and_the_rest_run(world: World) -> None:
    world.fail["warned"] = ValueError("bad json")
    out = await _run()
    assert out.rules_skipped == {"anchor_invalid": "ValueError"}
    assert "anchor_invalid: ValueError" in out.skipped
    assert [f.code for f in out.findings] == [c for c in CODES if c != "anchor_invalid"]


@pytest.mark.asyncio
async def test_a_backend_outage_fails_the_call_and_cancels_the_other_reads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancelled = asyncio.Event()

    async def stalled(*_: Any, **__: Any) -> Any:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(dc.parses, "warned", stalled)
    world.fail["gone_sources"] = BackendUnavailableError("down")
    with pytest.raises(BackendUnavailableError):
        await _run()
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_samples_page_by_cursor_until_none_remain(world: World) -> None:
    world.anchors = [_anchor(f"d{i}.md", f"k{j}") for i in range(3) for j in range(2)]
    seen: list[tuple[str, str]] = []
    after = None
    pages = 0
    while True:
        (f,) = (await _run(["anchor_broken"], sample_limit=4, after=after)).findings
        seen += [(s.source_uri, s.detail) for s in f.sections]
        pages += 1
        if f.next_sample_cursor is None:
            assert f.samples_complete
            break
        assert not f.samples_complete
        after = dc.after_key("anchor_broken", f.next_sample_cursor)
    assert pages == 2 and len(seen) == 6


@pytest.mark.asyncio
async def test_links_page_one_at_a_time_to_the_end_whatever_their_targets(world: World) -> None:
    """A link's key is its place in its record: a 2,048-character target, or the same
    target twice on one line, neither stops the paging nor skips a link."""
    long = "页" * 2_048
    world.own = [
        _link("a.md", 1, long),
        _link("a.md", 1, long, ordinal=2),
        _link("a.md", 2, "x.md", ordinal=3),
    ]
    lines: list[int] = []
    after = None
    for _ in range(4):
        (f,) = (await _run(["document_link_broken"], sample_limit=1, after=after)).findings
        lines += [s.line for s in f.sections]
        if f.next_sample_cursor is None:
            break
        after = dc.after_key("document_link_broken", f.next_sample_cursor)
    assert lines == [1, 1, 2] and f.next_sample_cursor is None


@pytest.mark.asyncio
async def test_a_place_whose_address_is_too_long_for_a_cursor_ends_the_paging(
    world: World,
) -> None:
    """No cursor is served past it, so a client paging until none is left stops, and
    `skipped` says the places after it were not paged."""
    long = "d" * 4_000 + ".md"
    world.gone = [(long, "1", "gone"), (long, "2", "gone")]
    out = await _run(["derived_from_gone"], sample_limit=1)
    (f,) = out.findings
    assert len(f.sections) == 1 and f.next_sample_cursor is None and not f.samples_complete
    assert out.skipped == [
        "derived_from_gone: no cursor goes past the last place listed: its document's "
        "address is too long for a sample cursor"
    ]


@pytest.mark.asyncio
async def test_a_cut_read_pages_on_after_the_last_row_it_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check_rules, "ROWS_MAX", 3)
    world.gone = [(f"d{i}.md", "1", "gone") for i in range(5)]
    out = await _run(["derived_from_gone"], sample_limit=20)
    (f,) = out.findings
    assert len(f.sections) == 3 and not f.samples_complete
    assert out.skipped == ["derived_from_gone: more than 3 problems; the count is a floor"]
    after = dc.after_key("derived_from_gone", f.next_sample_cursor or "")
    (rest,) = (await _run(["derived_from_gone"], after=after)).findings
    assert [s.source_uri for s in rest.sections] == ["d3.md", "d4.md"]
    assert rest.next_sample_cursor is None


@pytest.mark.asyncio
async def test_a_cut_read_asked_for_no_samples_serves_no_cursor(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cursor after the read's last row would skip every place before it: a report that
    listed none leaves the next page to start from the first."""
    monkeypatch.setattr(check_rules, "ROWS_MAX", 3)
    world.gone = [(f"d{i}.md", "1", "gone") for i in range(5)]
    (f,) = (await _run(["derived_from_gone"], sample_limit=0)).findings
    assert (f.count, f.sections, f.next_sample_cursor, f.samples_complete) == (3, [], None, False)


@pytest.mark.asyncio
async def test_a_cut_link_read_says_what_its_rows_are(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head-file check runs after the cut, so the floor counts links, not problems."""
    monkeypatch.setattr(check_rules, "ROWS_MAX", 1)
    world.own = [_link("a.md", 1, "x.md"), _link("a.md", 2, "y.md")]
    out = await _run(["document_link_broken"])
    assert out.skipped == [
        "document_link_broken: more than 1 links to no stored document, before those to "
        "repository files held at the head were left out; the count is a floor"
    ]


@pytest.mark.asyncio
async def test_a_cut_warning_read_says_it_counted_documents(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read keeps documents with any anchor warning, also those only anchor_broken
    reports, so the floor counts documents, not problems."""
    monkeypatch.setattr(check_rules, "ROWS_MAX", 2)
    warning = {"code": "bad_syntax", "declared": "x", "channel": "", "section": "", "detail": ""}
    world.warned = [(uri, json.dumps([warning])) for uri in ("a.md", "b.md", "c.md")]
    out = await _run(["anchor_invalid"])
    assert out.skipped == [
        "anchor_invalid: more than 2 documents with anchor warnings; the count is a floor"
    ]


@pytest.mark.asyncio
async def test_links_into_other_namespaces_past_their_bound_are_named_apart(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cut of the links into other namespaces is not a cut of problems: the own links'
    count and cursor stand, and `skipped` names the bound."""
    monkeypatch.setattr(check_rules, "CROSS_LINKS_MAX", 2)
    world.cross = [_link("a.md", i, f"knowledge:team/{i}.md", ns="team") for i in range(3)]
    out = await _run(["document_link_broken"])
    (f,) = out.findings
    assert len(f.sections) == 2 and not f.samples_complete and f.next_sample_cursor is None
    assert out.skipped == [
        "document_link_broken: links into other namespaces past the first 2 were not "
        "checked; the count is a floor"
    ]


@pytest.mark.asyncio
async def test_a_report_of_one_document_checks_only_it_and_skips_precision(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unread(org: str) -> Any:
        raise RegistryUnread("not read yet")

    # one document's anchors are read by its address: the registry is not needed
    monkeypatch.setattr(dc, "repositories_by_id", unread)
    world.anchors = [_anchor("a.md", "k1")]
    out = await _run(source_uri="a.md")
    assert out.rules_run == [c for c in CODES if c != "anchor_precision_low"]
    assert out.inapplicable == {
        "anchor_precision_low": "a report of one document does not judge a repository"
    }
    assert "repos" not in world.calls and "precision_counts" not in world.calls
    for name in ("broken", "warned", "unresolved_links", "cross_links", "gone_sources"):
        ((_, kw),) = world.calls[name]
        assert kw["source_uri"] == "a.md", name


@pytest.mark.asyncio
async def test_precision_counts_only_repositories_and_namespaces_the_caller_reads(
    world: World,
) -> None:
    world.repo_ids = [REPO.repo_id, "ffffffffff"]
    world.reads = {}
    out = await _run(["anchor_precision_low"])
    assert "precision_counts" not in world.calls and out.precision == {}
    world.reads = {REPO.repo_id: False, REPO.code_namespace: True}
    world.holding = ["docs", "team"]
    await _run(["anchor_precision_low"])
    ((args, kw),) = world.calls["precision_counts"]
    assert args == (ORG, REPO.repo_id, ["docs", "team"])


@pytest.mark.asyncio
async def test_a_namespace_report_reads_its_repositories_once(world: World) -> None:
    world.repo_ids = [REPO.repo_id]
    await _run()
    assert len(world.calls["repos"]) == 1


@pytest.mark.asyncio
async def test_repositories_past_the_bound_are_named_and_never_read_as_clean(
    world: World,
) -> None:
    """A namespace scoped to more repositories than one read keeps: the first by id are
    checked, and both rules that read by repository say the rest were not."""
    bound = dc.parses.REPOS_OF_NAMESPACES_MAX
    world.repo_ids = [REPO.repo_id, *(f"{i:010x}" for i in range(bound))]
    out = await _run(["anchor_broken", "anchor_precision_low"])
    ((_, kw),) = world.calls["repos"]
    assert kw == {"limit": bound + 1}
    assert out.skipped == [
        f"{code}: the documents are scoped to more than {bound} repositories: those past "
        f"the first {bound} by id were not checked; the count is a floor"
        for code in ("anchor_broken", "anchor_precision_low")
    ]
    assert not any(f.samples_complete for f in out.findings)
    world.calls.clear()
    world.repo_ids = world.repo_ids[:bound]
    out = await _run(["anchor_broken", "anchor_precision_low"])
    assert out.skipped == [] and all(f.samples_complete for f in out.findings)


@pytest.mark.asyncio
async def test_reads_a_report_does_not_need_are_left_out(world: World) -> None:
    """Flag precision alone reads no parse coverage, and a link of the whole document
    reads no sections."""
    world.repo_ids = [REPO.repo_id]
    await _run(["anchor_precision_low"])
    assert "parse_coverage" not in world.calls
    world.own = [_link("a.md", 1, "x.md")]
    world.own[0]["section_key"] = DOCUMENT_KEY
    (f,) = (await _run(["document_link_broken"])).findings
    assert [s.section for s in f.sections] == [""]
    assert "parse_coverage" in world.calls and "sections_of_many" not in world.calls


@pytest.mark.asyncio
async def test_the_mark_namespaces_are_read_once_for_a_report(world: World) -> None:
    """The report's repository totals reuse what the flag precision read."""
    world.repo_ids = [REPO.repo_id]
    shared = marks_read.MarkNamespaces(ORG, op=dc.SOURCE_OP)
    await _run(["anchor_precision_low"], mark_namespaces=shared)
    await _run(["anchor_precision_low"], mark_namespaces=shared)
    assert len(world.calls["repo_namespaces"]) == len(world.calls["event_namespaces"]) == 1


def test_a_cursor_of_another_rule_or_key_shape_is_refused() -> None:
    with pytest.raises(check_rules.CursorError):
        dc.after_key("anchor_invalid", check_rules.encode_cursor("anchor_invalid", 1, ("a", "b")))
    with pytest.raises(check_rules.CursorError):
        dc.after_key(
            "anchor_precision_low", check_rules.encode_cursor("anchor_precision_low", 1, ())
        )
    assert dc.after_key(
        "anchor_invalid", check_rules.encode_cursor("anchor_invalid", 1, ("a", 2))
    ) == (
        "a",
        2,
    )
