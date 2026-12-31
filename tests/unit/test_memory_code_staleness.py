"""memory.ask staleness note: built from the pool memories' code links — a memory whose
code moved, changed or is gone is named, with where the code is now when that is another
path or symbol than it was written against; a link where it was written, or none, gives
no note."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.naming import shadow_of
from server.memory.app import code_grounding as ma
from server.memory.app import code_link_reads
from server.memory.app.ask import synthesis
from server.memory.store import code_links


def _mem(
    key: str, memory_type: str = "semantic", user: str = "-", *, source: str = "fact"
) -> SimpleNamespace:
    return SimpleNamespace(
        memory_key=key,
        memory_type=memory_type,
        source=source,
        namespace="",
        content_excerpt="",
        _row_identity=("a", user, "-"),
    )


def _head(key: str, user: str = "-") -> dict[str, Any]:
    return {
        "mid": f"id-{key}-{user}",
        "namespace": "agent-a",
        "memory_key": key,
        "agent": "a",
        "user_id": user,
        "session_id": "-",
    }


def _link(key: str, state: str, **kw: Any) -> dict[str, Any]:
    return code_links.LINK_COLS | {
        "memory_id": f"id-{key}-{kw.get('user', '-')}",
        "memory_key": key,
        "code_namespace": kw.get("cns", "code-a"),
        "state": state,
        "qualified_name": kw.get("qn", "DB::Reader::read"),
        "path": kw.get("path", "src/new.cpp"),
        "anchored_path": kw.get("prev", kw.get("path", "src/new.cpp")),
        "anchored_name": kw.get("prev_qn", kw.get("qn", "DB::Reader::read")),
    }


def _links(monkeypatch, heads: list[dict[str, Any]], rows: list[dict[str, Any]]) -> None:
    cols = ("namespace", "agent", "user_id", "session_id", "memory_key")
    who = {h["mid"]: {c: h[c] for c in cols} for h in heads}

    async def live_links(org, idents):
        found = [r | who[r["memory_id"]] for r in rows if r["memory_id"] in who]
        return [r for r in found if tuple(r[c] for c in cols) in set(idents)]

    async def served_heads(org, idents, *, scope):
        return [h for h in heads if tuple(h[c] for c in cols) in set(idents)]

    async def readable(org, nss):
        return {n for n in nss if n != "code-secret"}

    monkeypatch.setattr(code_links, "live_links", live_links)
    monkeypatch.setattr(code_links, "served_heads", served_heads)
    monkeypatch.setattr("server.code.app.memory_links.code_namespaces", lambda: ["code-a"])
    monkeypatch.setattr("server.memory.app.code_link_reads.readable_namespaces", readable)
    monkeypatch.setattr("server.memory.app.code_link_reads.current", lambda org, m, links: links)


_IN = SimpleNamespace(
    org="o", namespace="agent-a", scope="private", agent="*", user_id=None, session_id=None
)


@pytest.mark.asyncio
async def test_names_moved_changed_and_removed_code(monkeypatch) -> None:
    _links(
        monkeypatch,
        [_head(k) for k in ("m1", "m2", "m3")],
        [
            _link("m1", "moved", prev="src/old.cpp"),
            _link("m2", "changed"),
            _link("m3", "missing", qn="", path="docs/gone.md"),
            _link("m3", "missing", cns="code-secret"),  # a repository the caller cannot read
        ],
    )
    note = await ma._annotate_stale_code_memories([_mem("m1"), _mem("m2"), _mem("m3")], _IN)
    assert note is not None and "STALENESS" in note.content_excerpt
    text = note.content_excerpt
    assert "[m1]: `DB::Reader::read` is now at src/new.cpp" in text
    assert "[m2]" in text and "changed" in text and "docs/gone.md" in text
    assert text.split("\n- ")[3] == (
        "memory [m3] is about docs/gone.md, which the code index no longer has"
    )
    assert "DB::Reader::read, which the code index" not in text
    assert note.derived_from == ["m1", "m2", "m3"]


@pytest.mark.asyncio
async def test_a_rename_within_its_file_names_the_old_and_the_new_symbol(monkeypatch) -> None:
    renamed = _link("m1", "moved", qn="reader::load_rows", path="reader.py", prev="reader.py")
    renamed |= {"anchored_name": "reader::fetch_rows", "start_line": 12, "end_line": 40}
    _links(monkeypatch, [_head("m1")], [renamed])
    note = await ma._annotate_stale_code_memories([_mem("m1")], _IN)
    assert note is not None
    assert (
        "[m1]: `reader::fetch_rows` is now `reader::load_rows` at reader.py:12-40"
        in note.content_excerpt
    )


@pytest.mark.asyncio
async def test_a_module_prefix_that_follows_its_file_reads_as_a_rename(monkeypatch) -> None:
    moved = _link(
        "m1",
        "moved",
        qn="loader::fetch_rows",
        path="loader.py",
        prev="reader.py",
        prev_qn="reader::fetch_rows",
    )
    _links(monkeypatch, [_head("m1")], [moved])
    note = await ma._annotate_stale_code_memories([_mem("m1")], _IN)
    assert note is not None
    assert (
        "[m1]: `reader::fetch_rows` is now `loader::fetch_rows` at loader.py"
        in note.content_excerpt
    )


@pytest.mark.asyncio
async def test_two_renames_name_what_the_memory_was_written_against(monkeypatch) -> None:
    renamed = _link("m1", "moved", qn="n::retrieve_rows", path="src/n.py", prev="src/m.py")
    renamed["anchored_name"] = "n::fetch_rows"
    renamed["former"] = [
        {"path": "src/m.py", "name": "n::fetch_rows"},
        {"path": "src/l.py", "name": "n::load_rows"},
    ]
    _links(monkeypatch, [_head("m1")], [renamed])
    note = await ma._annotate_stale_code_memories([_mem("m1")], _IN)
    assert note is not None
    text = note.content_excerpt
    assert "`n::fetch_rows` is now `n::retrieve_rows` at src/n.py" in text
    assert "load_rows" not in text and "src/l.py" not in text


@pytest.mark.asyncio
async def test_an_edited_or_re_anchored_rename_names_where_the_code_is(monkeypatch) -> None:
    edited = _link("m1", "changed", qn="reader::load_rows", path="reader.py")
    edited["anchored_name"] = "reader::fetch_rows"
    # the `revise` policy found the claim to hold: anchored where the code is, and fresh
    held = _link("m2", "fresh", qn="reader::load_rows", path="reader.py")
    held["former"] = [{"path": "reader.py", "name": "reader::fetch_rows"}]
    for row in (edited, held):
        row |= {"start_line": 12, "end_line": 40}
    _links(monkeypatch, [_head("m1"), _head("m2")], [edited, held])
    note = await ma._annotate_stale_code_memories([_mem("m1"), _mem("m2")], _IN)
    assert note is not None
    now = "`reader::fetch_rows` is now `reader::load_rows` at reader.py:12-40"
    changed = "[m1] is about reader::load_rows, which changed after it was written"
    assert f"{changed}; {now}" in note.content_excerpt
    assert f"[m2]: {now}" in note.content_excerpt


@pytest.mark.asyncio
async def test_fresh_links_and_injected_code_facts_give_no_note(monkeypatch) -> None:
    _links(monkeypatch, [_head("m1"), _head("pr")], [_link("m1", "fresh"), _link("pr", "missing")])
    # the pull request fact the grounding injected: a row of the code index
    injected = _mem("pr", "code", source="code_index")
    assert await ma._annotate_stale_code_memories([_mem("m1"), injected], _IN) is None


@pytest.mark.asyncio
async def test_a_memory_gets_its_line_of_the_note_whatever_type_its_writer_gave_it(
    monkeypatch,
) -> None:
    """The pool holds a memory typed `semantic` and one its writer typed `code`, each
    about code that changed, and a row of the code index whose link is missing. The note
    names both memories, each on a line of its own, and has no line for the row of the
    code index. Fails when the note tells a row of the code index by its type, which a
    memory's writer chooses, or reads every row of the pool."""
    _links(
        monkeypatch,
        [_head("m1"), _head("m2"), _head("unit")],
        [_link("m1", "changed"), _link("m2", "changed"), _link("unit", "missing")],
    )
    pool = [_mem("m1"), _mem("m2", "code"), _mem("unit", "code", source="code_index")]
    note = await ma._annotate_stale_code_memories(pool, _IN)
    assert note is not None
    assert note.derived_from == ["m1", "m2"]
    changed = "is about DB::Reader::read, which changed after it was written"
    lines = note.content_excerpt.split("\n- ")[1:]
    assert lines == [f"memory [m1] {changed}", f"memory [m2] {changed}"]


@pytest.mark.asyncio
async def test_another_users_memory_under_the_same_key_lends_it_no_state(monkeypatch) -> None:
    _links(monkeypatch, [_head("lunch", "bob")], [_link("lunch", "missing", user="bob")])
    assert await ma._annotate_stale_code_memories([_mem("lunch", user="alice")], _IN) is None


@pytest.mark.asyncio
async def test_a_labelled_memory_is_named_by_the_links_of_its_own_row(monkeypatch) -> None:
    """A labelled hit keeps the derived shadow its row is stored in (`_row_namespace`),
    where the link worker wrote its links: the note names the code of that row, `m1`'s
    changed code and `m2`'s gone code, and not the code of the target's row at `m1`'s
    identity (the shared version beside a kept one), which is gone."""
    shadow = shadow_of("agent-a")
    kept = [{**_head(k), "mid": f"kept-{k}", "namespace": shadow} for k in ("m1", "m2")]
    _links(
        monkeypatch,
        [_head("m1"), *kept],
        [
            _link("m1", "missing", qn="DB::shared_only"),
            {**_link("m1", "changed"), "memory_id": "kept-m1"},
            {**_link("m2", "missing", qn="DB::gone"), "memory_id": "kept-m2"},
        ],
    )
    labelled = [_mem("m1"), _mem("m2")]
    for m in labelled:
        m._row_namespace = shadow
    note = await ma._annotate_stale_code_memories(labelled, _IN)
    assert note is not None
    assert note.content_excerpt.split("\n- ")[1:] == [
        "memory [m1] is about DB::Reader::read, which changed after it was written",
        "memory [m2] is about DB::gone, which the code index no longer has",
    ]


@pytest.mark.asyncio
async def test_an_unreadable_link_table_gives_no_note(monkeypatch) -> None:
    async def broken(org, idents):
        raise RuntimeError("down")

    monkeypatch.setattr(code_links, "live_links", broken)
    assert await ma._annotate_stale_code_memories([_mem("m1")], _IN) is None


@pytest.mark.asyncio
async def test_only_the_hits_the_search_left_unread_are_read(monkeypatch) -> None:
    _links(monkeypatch, [_head("m1"), _head("m2")], [_link("m2", "missing", qn="DB::gone")])
    asked: list[Any] = []
    read = code_link_reads.hit_memories

    async def hit_memories(input, hits):
        asked.extend(h.memory_key for h in hits)
        return await read(input, hits)

    monkeypatch.setattr(code_link_reads, "hit_memories", hit_memories)
    searched = _mem("m1")
    searched._code_links = [_link("m1", "changed", qn="DB::edited")]
    note = await ma._annotate_stale_code_memories([searched, _mem("m2")], _IN)
    assert asked == ["m2"]
    assert "DB::edited" in note.content_excerpt and "DB::gone" in note.content_excerpt


@pytest.mark.asyncio
async def test_the_note_carries_the_key_of_the_memory_of_each_line(monkeypatch) -> None:
    """The note prints one line for `m2`, whose code changed, one for `m1`, whose code
    moved, and one for `m4`, whose code was renamed or removed, and none for `m3`: its
    link stands where it was written, and its other link is in a repository the caller
    cannot read. The hit carries the keys of its three lines in the order of the lines
    (`derived_from`), and a cached model response of an ask lists the note under them.
    Fails when the hit carries no key of a memory a line names, the key of a memory no
    line names, or the keys in another order than the lines."""
    _links(
        monkeypatch,
        [_head(k) for k in ("m1", "m2", "m3", "m4")],
        [
            _link("m1", "moved", prev="src/old.cpp"),
            _link("m2", "changed"),
            _link("m3", "fresh"),
            _link("m3", "missing", cns="code-secret"),
            _link("m4", "unresolved"),
        ],
    )
    pool = [_mem("m2"), _mem("m1"), _mem("m3"), _mem("m4")]
    note = await ma._annotate_stale_code_memories(pool, _IN)
    assert note is not None
    lines = note.content_excerpt.split("\n- ")[1:]
    assert [line.split("]")[0] for line in lines] == ["memory [m2", "memory [m1", "memory [m4"]
    assert lines[2] == (
        "memory [m4] is about DB::Reader::read, which was renamed or removed: find it again"
    )
    assert note.derived_from == ["m2", "m1", "m4"]
    assert synthesis._quoted_keys(note) == ["m2", "m1", "m4"]


@pytest.mark.asyncio
async def test_the_note_carries_no_key_of_a_line_it_does_not_print(monkeypatch) -> None:
    """`m1` holds eight links whose code changed and `m2` one. The note prints eight
    lines, all of `m1`, and carries that key once; the ninth line, the one of `m2`, is
    not printed and adds no key. Fails when the hit carries the key of every memory with
    a stale link, printed or not, or one key a line."""
    eight = [_link("m1", "changed", qn=f"DB::Reader::read{n}") for n in range(8)]
    _links(
        monkeypatch,
        [_head("m1"), _head("m2")],
        [*eight, _link("m2", "changed", qn="DB::Writer::write")],
    )
    note = await ma._annotate_stale_code_memories([_mem("m1"), _mem("m2")], _IN)
    assert note is not None
    lines = note.content_excerpt.split("\n- ")[1:]
    assert len(lines) == 8 and all(line.startswith("memory [m1] is about") for line in lines)
    assert "[m2]" not in note.content_excerpt and "DB::Writer::write" not in note.content_excerpt
    assert note.derived_from == ["m1"]
