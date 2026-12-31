"""A claim wave's inserts: one per table that has rows, in four steps, under the claims
of the wave's documents; a document another writer holds is left for the next pass.

A defect these fail on: an open mark inserted before its episode (a reader finds an open
mark with no history), a parse record inserted before its anchors, two inserts of one
table in a wave, an insert after the wave's claims were released, and a busy document
written without its claim."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import naming
from server.knowledge.app import mark_writes, source_claims
from server.knowledge.app.mark_writes import MarkWrites, WavePlan
from server.knowledge.domain import marks
from server.knowledge.domain.anchor_rows import version_ns
from server.knowledge.domain.marks import PartChange
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.document_marks import DocIdentity
from tests.unit.source_claims_fake import FakeLeases

AT = datetime(2026, 11, 2, 9, 30)
ORG = "acme"
DOCS = [("docs", "doc://a.md"), ("docs", "doc://b.md"), ("notes", "doc://c.md")]


def _mark(uri: str) -> marks.Mark:
    change = PartChange(
        key="k1",
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c1",
        author="ada",
        place=None,
        was=None,
        repo_id="r1",
        code_namespace="acme-billing",
        row_version=5,
    )
    out = marks.raise_parts(
        None,
        [change],
        namespace="docs",
        source_uri=uri,
        cause="code",
        section_key="s1",
        section_path=("Billing",),
        section_sha256="h1",
        at=AT,
        mark_id=marks.episode_id(ORG, "docs", uri, "s1", "code", marks.opened_by(change)),
    )
    assert out is not None
    return out


class _Store:
    """Records each insert's start and end and the claims held while it ran."""

    def __init__(self, claims: FakeLeases) -> None:
        self.claims = claims
        self.log: list[tuple[str, str]] = []
        self.held_at_insert: list[set[str]] = []
        self.rows: dict[str, list[Any]] = {}
        # (namespace, source_uri, section_key, cause) -> the open key's newest version
        self.open_versions: dict[tuple[str, ...], int] = {}
        self.versions_asked: list[list[tuple[str, ...]]] = []
        # (org, namespace, source_uri, cause, mark_id) -> the episode's newest stored label
        self.episode_labels: dict[tuple[str, ...], document_marks.EpisodeLabel] = {}
        self.labels_asked: list[list[tuple[str, ...]]] = []
        # (namespace, source_uri) -> which text the document's stored parse was taken from
        self.stamps: dict[tuple[str, str], dict[str, Any]] = {}
        self.stamps_asked: list[list[tuple[str, str]]] = []
        # (namespace, source_uri, version) -> the label of that version of the document
        self.version_labels: dict[tuple[str, str, int], tuple[int, tuple[str, ...]]] = {}
        self.versions_looked: list[list[tuple[str, str, int]]] = []

    async def _insert(self, table: str, rows: Any) -> None:
        if not rows:
            return
        self.rows.setdefault(table, []).extend(rows)
        self.log.append(("start", table))
        self.held_at_insert.append(set(self.claims.held))
        await asyncio.sleep(0)  # a concurrent step's other insert starts here
        self.log.append(("end", table))

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def marks_insert(table: str, rows: Any, **_: Any) -> None:
            await self._insert(table, rows)

        async def anchors_insert(rows: Any, **_: Any) -> None:
            await self._insert("loom.document_anchors", rows)

        async def parses_insert(rows: Any, **_: Any) -> None:
            await self._insert("loom.document_parses", rows)

        async def stamp(stamps: Any) -> None:
            await self._insert("stamp", stamps)

        async def open_key_versions(org: str, keys: Any, **_: Any) -> dict[tuple[str, ...], int]:
            self.versions_asked.append(sorted(keys))
            return {k: v for k, v in self.open_versions.items() if k in keys}

        async def episode_labels(keys: Any, **_: Any) -> Any:
            self.labels_asked.append(sorted(keys))
            return {k: v for k, v in self.episode_labels.items() if k in keys}

        async def text_stamps(org: str, keys: Any, **_: Any) -> Any:
            self.stamps_asked.append(sorted(keys))
            return {k: v for k, v in self.stamps.items() if k in keys}

        async def labels_of_versions(org: str, keys: Any, **_: Any) -> Any:
            self.versions_looked.append(sorted(keys))
            return {k: v for k, v in self.version_labels.items() if k in keys}

        monkeypatch.setattr(document_marks, "insert", marks_insert)
        monkeypatch.setattr(document_marks, "open_key_versions", open_key_versions)
        monkeypatch.setattr(document_marks, "episode_labels", episode_labels)
        monkeypatch.setattr(document_parses, "text_stamps", text_stamps)
        monkeypatch.setattr(documents_repo, "labels_of_versions", labels_of_versions)
        monkeypatch.setattr(document_anchors, "insert", anchors_insert)
        monkeypatch.setattr(document_parses, "insert", parses_insert)
        monkeypatch.setattr(mark_writes, "_stamp", stamp)
        monkeypatch.setattr(mark_writes, "record_anchor_marks", lambda *a, **k: None)
        mark_writes._STAMPED.clear()

    def steps(self) -> list[set[str]]:
        """The tables each step inserted, a step being inserts that overlapped."""
        out: list[set[str]] = []
        running: set[str] = set()
        for what, table in self.log:
            if what == "start":
                if not running:
                    out.append(set())
                out[-1].add(table)
                running.add(table)
            else:
                running.discard(table)
        return out


def _plan(docs: list[tuple[str, str]]) -> WavePlan:
    written = MarkWrites()
    for _, uri in docs:
        written.add(
            ORG, DocIdentity("-", "ada", "-"), before=None, after=_mark(uri), actor="human:ada"
        )
    anchors = [{"org": ORG, "code_namespace": "acme-billing", "version": 9} for _ in docs]
    parses = [{"namespace": ns, "source_uri": uri} for ns, uri in docs]
    return WavePlan(
        marks=written,
        anchors=anchors,  # type: ignore[arg-type]
        parses=parses,  # type: ignore[arg-type]
        touched={(ORG, "acme-billing")},
    )


async def test_a_claimed_wave_inserts_once_per_table_in_four_steps_under_its_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = FakeLeases.install(monkeypatch, heads=False)
    store = _Store(claims)
    store.install(monkeypatch)

    async def plan(held: list[tuple[str, str]]) -> WavePlan:
        return _plan(held)

    busy = await mark_writes.for_each_claimed_wave(ORG, DOCS, plan)
    assert busy == []
    assert store.steps() == [
        {document_marks.EPISODES},
        {document_marks.OPEN},
        {"loom.document_anchors", "stamp"},
        {"loom.document_parses", document_marks.EVENTS},
    ]
    starts = [t for what, t in store.log if what == "start"]
    assert len(starts) == len(set(starts))  # one insert per table
    names = {source_claims.claim_name(ORG, *k) for k in DOCS}
    assert all(names <= held for held in store.held_at_insert)
    assert claims.held == set()  # released once the wave is written


async def test_a_document_another_writer_holds_is_left_out_of_the_wave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = FakeLeases.install(monkeypatch, heads=False)
    claims.busy.add(source_claims.claim_name(ORG, *DOCS[1]))
    store = _Store(claims)
    store.install(monkeypatch)
    planned: list[list[tuple[str, str]]] = []

    async def plan(held: list[tuple[str, str]]) -> WavePlan:
        planned.append(held)
        return _plan(held)

    busy = await mark_writes.for_each_claimed_wave(ORG, DOCS, plan)
    assert busy == [DOCS[1]]
    assert planned == [[DOCS[0], DOCS[2]]]


async def test_waves_are_at_most_wave_max_documents_across_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(FakeLeases.install(monkeypatch, heads=False))
    store.install(monkeypatch)
    planned: list[list[tuple[str, str]]] = []

    async def plan(held: list[tuple[str, str]]) -> WavePlan:
        planned.append(held)
        return WavePlan()

    await mark_writes.for_each_claimed_wave(ORG, DOCS, plan, wave_max=2)
    assert planned == [DOCS[:2], DOCS[2:]]
    assert store.log == []  # an empty plan inserts nothing


def test_a_wave_counts_what_it_raised_and_cleared() -> None:
    m = _mark("doc://a.md")
    close = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=AT)
    done = marks.close_parts(m, {"k1"}, close)
    assert done is not None
    written = MarkWrites()
    written.add(ORG, DocIdentity("-", "ada", "-"), before=None, after=m, actor="human:ada")
    written.add(ORG, DocIdentity("-", "ada", "-"), before=m, after=done, actor="human:ada")
    assert written.raised == 1 and dict(written.cleared) == {"text_changed": 1}


async def test_a_new_open_row_is_written_past_its_keys_tombstone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mark opened again on a (section, cause) whose closed row another replica wrote
    with its clock ahead lands above that tombstone, so the open mark is served; a mark
    whose open row was read is written past that row without another read."""
    store = _Store(FakeLeases.install(monkeypatch, heads=False))
    store.install(monkeypatch)
    ahead = version_ns(AT) + 5_000_000_000  # a tombstone written 5 s ahead of this clock
    store.open_versions[("docs", "doc://a.md", "s1", "code")] = ahead
    fresh = _mark("doc://a.md")
    await mark_writes.write_wave(_plan([("docs", "doc://a.md")]), at=AT)
    (open_row,) = store.rows[document_marks.OPEN]
    (episode,) = store.rows[document_marks.EPISODES]
    assert open_row["version"] == episode["version"] == ahead + 1
    assert open_row["tombstoned_at"] is None
    assert store.versions_asked == [[("docs", "doc://a.md", "s1", "code")]]

    store.rows.clear()
    read = replace(fresh, version=ahead + 1)
    later = replace(read, section_sha256="h2", changed_at=AT)
    written = MarkWrites()
    written.add(ORG, DocIdentity("-", "ada", "-"), before=read, after=later, actor="human:ada")
    await mark_writes.write_wave(WavePlan(marks=written), at=AT)
    assert [r["version"] for r in store.rows[document_marks.OPEN]] == [ahead + 2]
    assert len(store.versions_asked) == 1  # its open row was read: no floor read


async def test_a_close_and_a_new_episode_of_one_section_land_the_new_one_above(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that closes a section's mark and opens a new episode there writes two
    rows of one open key: the new episode's is above the close's, so it is served."""
    store = _Store(FakeLeases.install(monkeypatch, heads=False))
    store.install(monkeypatch)
    read = replace(_mark("doc://a.md"), version=version_ns(AT) - 1)
    store.open_versions[("docs", "doc://a.md", "s1", "code")] = read.version
    close = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=AT)
    closed = marks.close_parts(read, {"k1"}, close)
    assert closed is not None
    again = replace(_mark("doc://a.md"), mark_id="e2")
    written = MarkWrites()
    who = DocIdentity("-", "ada", "-")
    written.add(ORG, who, before=read, after=closed, actor="human:ada")
    written.add(ORG, who, before=None, after=again, actor="human:ada")
    await mark_writes.write_wave(WavePlan(marks=written), at=AT)
    shut, opened = store.rows[document_marks.OPEN]
    assert shut["tombstoned_at"] is not None and opened["tombstoned_at"] is None
    assert opened["version"] > shut["version"] > read.version


def test_a_carried_or_reopened_mark_raises_nothing() -> None:
    """Only parts opened by the version count as raised: a move's carried copy, a
    restore's reopened episode and a relocated mark keep their parts' opening times."""
    m = _mark("doc://a.md")
    later = AT + timedelta(minutes=5)
    close = marks.Close(how="document_deleted", by="human:ada", by_kind="person", channel="", at=AT)
    closed = marks.close_parts(m, {"k1"}, close)
    assert closed is not None
    carried = marks.carried_open(m, org=ORG, namespace="notes", source_uri="doc://b.md", at=later)
    reopened = marks.reopened(closed, at=later)
    relocated = replace(m, section_key="s2", changed_at=later)
    written = MarkWrites()
    who = DocIdentity("-", "ada", "-")
    written.add(ORG, who, before=None, after=carried, actor="human:ada")
    written.add(ORG, who, before=None, after=reopened, actor="human:ada")
    written.add(ORG, who, before=m, after=relocated, actor="human:ada")
    assert written.raised == 0
    written.add(ORG, who, before=None, after=_mark("doc://c.md"), actor="human:ada")
    assert written.raised == 1


def test_a_write_stamp_names_its_own_repositorys_newest_anchor() -> None:
    mark_writes._STAMPED.clear()
    anchors = [
        {"org": ORG, "code_namespace": "acme-billing", "version": 9},
        {"org": ORG, "code_namespace": "acme-billing", "version": 12},
        {"org": "other", "code_namespace": "acme-billing", "version": 30},
    ]
    plan = WavePlan(anchors=anchors, touched={(ORG, "acme-billing")})  # type: ignore[arg-type]
    assert mark_writes._stamps(plan) == {(ORG, "acme-billing"): ("12", "")}


SHADOW = naming.shadow_of("docs")
REMOVED = ["docs#1:user:kim:shared"]
# A shadow head of set 7, and a stored parse taken from its text.
HEAD = {"version": 4, "content_sha256": "text-4", "label_set_id": 7, "reach_removed": []}
PARSED = {"content_sha256": "text-4", "doc_version": 4, "tombstoned_at": None}
# A stored parse taken from the text of version 3, a document the head replaced.
REPLACED = {"content_sha256": "text-3", "doc_version": 3, "tombstoned_at": None}


def _shadow_heads(monkeypatch: pytest.MonkeyPatch, **heads: dict[str, Any]) -> None:
    """Every shadow address's head is HEAD, but those `heads` names by its file name."""

    async def mark_label_heads(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        return {
            u: {**HEAD, **heads.get(u.removeprefix("doc://"), {}), "source_uri": u} for u in uris
        }

    monkeypatch.setattr(documents_repo, "mark_label_heads", mark_label_heads)


def _written(store: _Store) -> list[tuple[str, int, int]]:
    """(mark id, label set id, withheld) of each episode version written, in order."""
    rows = store.rows[document_marks.EPISODES]
    return [(r["mark_id"], r["label_set_id"], r.get("withheld")) for r in rows]


async def test_an_episode_carries_the_label_of_the_shadow_head_it_is_written_under(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wave's episode versions of a document stored in a derived shadow carry the label
    set and removals of the document's head, read under the wave's claims, a deleted head
    too: one read for the wave's documents of each shadow. A target document's carry none
    and read no head; a shadow document with no head carries no set, withheld from every
    reader; a row the wave rewrites as it was (`WavePlan.episodes`) keeps its own; an open
    row holds no label. Fails when a shadow document's episode is written with no label,
    which no history would serve, or with another document's, or when a target's head is
    read."""
    claims = FakeLeases.install(monkeypatch, heads=False)
    store = _Store(claims)
    store.install(monkeypatch)
    asked: list[tuple[str, list[str], bool]] = []

    async def mark_label_heads(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        held = {source_claims.claim_name(org, namespace, u) for u in uris} <= claims.held
        asked.append((namespace, sorted(uris), held))
        return {"doc://a.md": {**HEAD, "source_uri": "doc://a.md", "reach_removed": REMOVED}}

    monkeypatch.setattr(documents_repo, "mark_label_heads", mark_label_heads)
    store.stamps = {(SHADOW, "doc://a.md"): PARSED}
    docs = [(SHADOW, "doc://a.md"), (SHADOW, "doc://b.md"), ("docs", "doc://c.md")]
    kept = document_marks.mark_row(
        replace(_mark("doc://a.md"), namespace=SHADOW, mark_id="e-kept", open=False),
        document_marks.DocRow(ORG, DocIdentity("-", "ada", "-"), "human:ada", {}, 3),
    )
    kept = {**kept, "label_set_id": 9, "reach_removed": []}

    async def plan(held: list[tuple[str, str]]) -> WavePlan:
        written = MarkWrites()
        for ns, uri in held:
            after = replace(_mark(uri), namespace=ns)
            written.add(ORG, DocIdentity("-", "ada", "-"), before=None, after=after, actor="a")
        return WavePlan(marks=written, episodes=[kept])  # type: ignore[list-item]

    assert await mark_writes.for_each_claimed_wave(ORG, docs, plan) == []
    assert asked == [(SHADOW, ["doc://a.md", "doc://b.md"], True)]
    # The shadow's episodes' stored labels are read, the target's are not.
    assert store.labels_asked == [
        sorted(
            (ORG, SHADOW, uri, "code", _mark(uri).mark_id) for uri in ("doc://a.md", "doc://b.md")
        )
    ]
    labels = {
        (r["namespace"], r["source_uri"], r["mark_id"]): (
            r["label_set_id"],
            r["reach_removed"],
            r.get("withheld"),
        )
        for r in store.rows[document_marks.EPISODES]
    }
    ids = {uri: _mark(uri).mark_id for _, uri in docs}
    assert labels == {
        (SHADOW, "doc://a.md", ids["doc://a.md"]): (7, REMOVED, 0),
        (SHADOW, "doc://b.md", ids["doc://b.md"]): (0, [], 1),
        ("docs", "doc://c.md", ids["doc://c.md"]): (0, [], 0),
        (SHADOW, "doc://a.md", "e-kept"): (9, [], 0),
    }
    assert not any("label_set_id" in r or "withheld" in r for r in store.rows[document_marks.OPEN])


async def test_an_episode_of_another_documents_version_keeps_its_label_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At one shadow address the head is a document of set 7, whose parse is stored. An
    episode whose newest stored version carries set 7 keeps it, as does a new episode and a
    mark this wave opened before it moves it again. One whose stored version carries set 9
    (the document of set 9 its writer, who reads both sets, wrote over, whose open mark
    stayed at the address, or the address's document before a relabel) keeps set 9,
    withheld from every reader, so an erasure of set 9 still finds it once the versions
    merge. An open mark whose episode has no stored version (an erasure took it) takes the
    head's label, withheld. Fails when such an episode is served the head's readers, who
    would read another document's history for good, or loses the label of the version it
    describes."""
    claims = FakeLeases.install(monkeypatch, heads=False)
    store = _Store(claims)
    store.install(monkeypatch)
    _shadow_heads(monkeypatch)
    store.stamps = {(SHADOW, "doc://a.md"): PARSED}

    def mark(section: str) -> marks.Mark:
        m = replace(_mark("doc://a.md"), namespace=SHADOW, section_key=section)
        return replace(m, mark_id=f"m-{section}")

    own, other, erased, new = (mark(s) for s in ("own", "other", "erased", "new"))
    store.episode_labels = {
        (ORG, SHADOW, "doc://a.md", "code", own.mark_id): document_marks.EpisodeLabel(
            (7, ()), withheld=False
        ),
        (ORG, SHADOW, "doc://a.md", "code", other.mark_id): document_marks.EpisodeLabel(
            (9, ()), withheld=False
        ),
    }
    close = marks.Close(how="text_changed", by="human:ada", by_kind="human", channel="", at=AT)
    written = MarkWrites()
    who = DocIdentity("-", "ada", "-")
    for m in (own, other, erased):
        closed = marks.close_parts(m, {"k1"}, close)
        written.add(ORG, who, before=m, after=closed or m, actor="human:ada")
    written.add(ORG, who, before=None, after=new, actor="human:ada")
    closed_new = marks.close_parts(new, {"k1"}, close)
    written.add(ORG, who, before=new, after=closed_new or new, actor="human:ada")
    await mark_writes.write_wave(WavePlan(marks=written), at=AT)
    assert _written(store) == [
        ("m-own", 7, 0),
        ("m-other", 9, 1),
        ("m-erased", 7, 1),
        ("m-new", 7, 0),
        ("m-new", 7, 0),
    ]


async def test_a_new_episode_raised_from_a_parse_of_another_text_carries_that_versions_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass opens an episode at each of four shadow addresses whose head is a document of
    set 7. At `a.md` and `d.md` the stored parse was taken from the text of version 3: a
    write stored the head over a replaced document and the head's parse has not landed (its
    effects failed, or wait for the reconcile), so the sections and anchors the pass read
    are the replaced document's. The episode at `a.md` carries the label of version 3, set
    9, withheld from every reader; at `d.md` no stored row names the label of version 3, so
    its episode carries none, withheld. At `b.md` the wave writes the head's parse with its
    marks, and at `c.md` the stored parse was taken from the head's text: both carry set 7.
    The stored parses of the documents the wave parses no text of are read, then the labels
    of the versions those of another text were taken from. Fails when the episode at `a.md`
    is served the head's readers, who would read the replaced document's section and
    anchors for good, or loses set 9, which an erasure of set 9 finds it by."""
    claims = FakeLeases.install(monkeypatch, heads=False)
    store = _Store(claims)
    store.install(monkeypatch)
    _shadow_heads(monkeypatch)
    store.stamps = {
        (SHADOW, "doc://a.md"): REPLACED,
        (SHADOW, "doc://c.md"): PARSED,
        (SHADOW, "doc://d.md"): REPLACED,
    }
    store.version_labels = {(SHADOW, "doc://a.md", 3): (9, ())}
    written = MarkWrites()
    uris = ("doc://a.md", "doc://b.md", "doc://c.md", "doc://d.md")
    for uri in uris:
        after = replace(_mark(uri), namespace=SHADOW)
        written.add(ORG, DocIdentity("-", "ada", "-"), before=None, after=after, actor="a")
    parse = {**PARSED, "org": ORG, "namespace": SHADOW, "source_uri": "doc://b.md"}
    await mark_writes.write_wave(WavePlan(marks=written, parses=[parse]), at=AT)  # type: ignore[list-item]
    labels = {
        r["source_uri"]: (r["label_set_id"], r.get("withheld"))
        for r in store.rows[document_marks.EPISODES]
    }
    assert labels == {
        "doc://a.md": (9, 1),
        "doc://b.md": (7, 0),
        "doc://c.md": (7, 0),
        "doc://d.md": (0, 1),
    }
    assert store.stamps_asked == [[(SHADOW, u) for u in ("doc://a.md", "doc://c.md", "doc://d.md")]]
    assert store.versions_looked == [[(SHADOW, "doc://a.md", 3), (SHADOW, "doc://d.md", 3)]]


async def test_a_carried_or_closed_episode_is_withheld_once_another_text_is_in_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three shadow addresses whose episodes' newest stored versions carry set 7, their
    head's. At `a.md` the head's write stored its episodes and open marks and then failed
    before its parse, so the parse in force is the replaced document's: a pass that carries
    the episode reads that document's sections, and the version keeps set 7, withheld. At
    `b.md` the head is deleted and its parse tombstoned: the delete's close reads no other
    text, so its version is served. At `c.md` the stored version is withheld already and
    the head's parse is in force: it stays withheld. The stored parse of every shadow
    document the wave writes no parse of is read. Fails when the carry at `a.md` is served
    the head's readers, or when a withheld episode is served again."""
    claims = FakeLeases.install(monkeypatch, heads=False)
    store = _Store(claims)
    store.install(monkeypatch)
    _shadow_heads(monkeypatch, **{"b.md": {"superseded_at": AT, "content_sha256": ""}})
    store.stamps = {
        (SHADOW, "doc://a.md"): REPLACED,
        (SHADOW, "doc://b.md"): {**PARSED, "tombstoned_at": AT},
        (SHADOW, "doc://c.md"): PARSED,
    }
    who = DocIdentity("-", "ada", "-")
    written = MarkWrites()
    close = marks.Close(how="document_deleted", by="human:ada", by_kind="human", channel="", at=AT)
    for uri, withheld in (("doc://a.md", False), ("doc://b.md", False), ("doc://c.md", True)):
        m = replace(_mark(uri), namespace=SHADOW)
        key = (ORG, SHADOW, uri, "code", m.mark_id)
        store.episode_labels[key] = document_marks.EpisodeLabel((7, ()), withheld=withheld)
        after = marks.close_parts(m, {"k1"}, close) if uri == "doc://b.md" else m
        written.add(ORG, who, before=m, after=after or m, actor="worker")
    await mark_writes.write_wave(WavePlan(marks=written), at=AT)
    labels = {
        r["source_uri"]: (r["label_set_id"], r.get("withheld"))
        for r in store.rows[document_marks.EPISODES]
    }
    assert labels == {"doc://a.md": (7, 1), "doc://b.md": (7, 0), "doc://c.md": (7, 1)}
    assert store.stamps_asked == [[(SHADOW, u) for u in ("doc://a.md", "doc://b.md", "doc://c.md")]]
    assert store.versions_looked == []
