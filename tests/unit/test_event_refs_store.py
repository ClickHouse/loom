"""loom.memory_event_refs statements as real SQL on clickhouse-local: each read answers
with the newest version of every ref and narrows by the sort key, a namespace read stays
inside the read scope and leaves out the refs of a memory the request's labels hide, an
insert for a memory erased meanwhile is deleted again, and the ref sweep drops refs of gone
memories and old tombstones."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import event_refs as store
from server.memory.store.code_links import sweep_page
from tests.unit import clickhouse_local

pytestmark = [
    pytest.mark.skipif(
        clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
    ),
    pytest.mark.asyncio,
]

ID = {name: f"00000000-0000-0000-0000-00000000000{n}" for n, name in enumerate("abcdef", 1)}
TAG = "repo:2b362b4d78"
# The trunks the caller reads, which a namespace read binds; no tag is unread or folded.
TRUNKS = ["code-g", "code-w"]
READS = {"readable": TRUNKS, "folded": {}, "unread_tags": []}
STOP = "SYSTEM STOP MERGES loom.memory_event_refs"


def _ref(
    name: str,
    ref: str,
    version: int,
    *,
    cue: str = "waiting",
    cns: str = "code-w",
    ns: str = "n",
    gone: str = "NULL",
    agent: str = "a",
    user: str = "-",
    session: str = "-",
) -> str:
    return (
        "INSERT INTO loom.memory_event_refs (org, namespace, memory_id, code_namespace, ref, "
        "agent, user_id, session_id, memory_key, cue, cue_version, inputs_hash, written_at, "
        f"tombstoned_at, version) VALUES ('o', '{ns}', '{ID[name]}', '{cns}', '{ref}', '{agent}', "
        f"'{user}', '{session}', 'k-{name}', '{cue}', 1, 'h', '2026-12-01 09:00:00', {gone}, "
        f"{version})"
    )


def _refs_ch(*rows: str) -> clickhouse_local.LocalCH:
    return clickhouse_local.LocalCH(clickhouse_local.ddl("memory_event_refs"), STOP, *rows)


def _got(rows: list[dict[str, Any]]) -> list[tuple[str, str, str, int]]:
    return sorted((r["memory_key"], r["code_namespace"], r["ref"], int(r["version"])) for r in rows)


ROWS = (
    _ref("a", "12", 1, cue=""),
    _ref("a", "12", 2),  # rewritten with a cue
    _ref("a", "13", 1),
    _ref("a", "13", 2, gone="now()"),  # no longer named
    _ref("a", "14", 1, cue=""),
    _ref("b", "12", 1, cns=TAG),  # a repository not indexed here
    _ref("c", "12", 1),  # another memory
    _ref("d", "12", 1, ns="other"),  # another namespace's memory
)


def _at(name: str, agent: str = "a") -> tuple[str, str, str, str, str, str]:
    """Where the memory `name` of `_ref` is stored (`code_links.stored_at`)."""
    return ("n", agent, "-", "-", f"k-{name}", ID[name])


async def test_the_reads_by_memory_answer_with_each_refs_newest_version() -> None:
    # a copy of memory a restored under another agent keeps its id, and refs of its own
    ch = _refs_ch(*ROWS, _ref("a", "15", 1, agent="b"))
    keys = [_at("a"), _at("b"), _at("d")]
    assert _got(await store.refs_for_memories("o", keys, ch=ch)) == [
        ("k-a", "code-w", "12", 2),
        ("k-a", "code-w", "14", 1),
        ("k-b", TAG, "12", 1),
    ]
    assert _got(await store.refs_for_memories("o", [_at("a", "b")], ch=ch)) == [
        ("k-a", "code-w", "15", 1)
    ]
    named = [(at[0], at[-1]) for at in keys]  # by name and id: both stored rows of memory a
    cued = await store.cued_for_memories("o", named, ch=ch)
    assert sorted((r["agent"], r["ref"], int(r["version"])) for r in cued) == [
        ("a", "12", 2),
        ("b", "15", 1),
    ]
    assert {(r["memory_id"], r["org"]) for r in cued} == {(ID["a"], "o")}
    assert await store.refs_for_memories("o", [], ch=ch) == []


async def test_the_namespace_read_keeps_the_refs_that_can_mark_in_key_order() -> None:
    """The refs that can mark, in key order; only those into the trunks the caller reads,
    left out before the limit: with a limit of one and code-g alone readable, the read
    answers memory e's ref, though memory a's and c's sort first. No trunk reads
    nothing, with no statement."""
    ch = _refs_ch(*ROWS, _ref("e", "20", 1, cns="code-g"))
    got = await store.cued_in_namespace("o", "n", scope=WHOLE_NAMESPACE, readable=TRUNKS, ch=ch)
    assert [(r["memory_key"], r["ref"]) for r in got] == [
        ("k-a", "12"),
        ("k-c", "12"),
        ("k-e", "20"),
    ]
    by_repo = await store.cued_in_namespace(
        "o", "n", scope=WHOLE_NAMESPACE, readable=["code-g"], limit=1, ch=ch
    )
    assert [r["memory_key"] for r in by_repo] == ["k-e"]
    by_key = await store.cued_in_namespace(
        "o", "n", scope=WHOLE_NAMESPACE, readable=TRUNKS, keys=["k-c", "k-e"], limit=1, ch=ch
    )
    assert [r["memory_key"] for r in by_key] == ["k-c"]
    recording = _Recording()
    none = await store.cued_in_namespace("o", "n", scope=WHOLE_NAMESPACE, readable=[], ch=recording)
    assert (none, recording.reads) == ([], [])


OWN_USER = ReadFilters(scope="own_user", user_id="u1", session_id=None)
OWN_SESSION = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
NO_REFS = ReadFilters(scope="own_user", user_id="u3", session_id=None)


async def test_the_namespace_reads_stay_inside_the_read_scope() -> None:
    """Refs of one user in two sessions, of a second user and of no user: under
    `own_user` the namespace read answers the first user's, under `own_session` that
    session's, and over the whole namespace all of them. The cued-ref check is false
    under the scope of a user who holds none and true over the whole namespace, and the
    repositories the refs name are those of the refs inside the scope."""
    ch = _refs_ch(
        _ref("a", "12", 1, cue="in_progress", user="u1", session="s1"),
        _ref("b", "13", 1, cue="in_progress", user="u1", session="s2"),
        _ref("c", "14", 1, cue="in_progress", user="u2", session="s1", cns="code-g"),
        _ref("d", "15", 1, cue="in_progress"),  # stamped '-': no user's
    )

    async def keys(scope: ReadFilters, **kw: Any) -> list[str]:
        kw.setdefault("readable", TRUNKS)
        rows = await store.cued_in_namespace("o", "n", scope=scope, ch=ch, **kw)
        return [r["memory_key"] for r in rows]

    assert await keys(OWN_USER) == ["k-a", "k-b"]
    assert await keys(OWN_SESSION) == ["k-a"]
    assert await keys(WHOLE_NAMESPACE) == ["k-a", "k-b", "k-c", "k-d"]
    assert await keys(OWN_USER, readable=["code-w"]) == ["k-a", "k-b"]
    assert await keys(OWN_USER, keys=["k-b", "k-c"]) == ["k-b"]

    async def has(scope: ReadFilters) -> bool:
        return await store.has_cued_refs("o", "n", ["code-w"], scope=scope, ch=ch)

    assert await has(NO_REFS) is False
    assert await has(OWN_USER) is True
    assert await has(ReadFilters(scope="own_session", user_id="u1", session_id="s9")) is False
    assert await has(WHOLE_NAMESPACE) is True

    async def repos(scope: ReadFilters) -> list[str]:
        return sorted(await store.code_namespaces_of("o", "n", scope=scope, **READS, ch=ch))

    assert await repos(NO_REFS) == []
    assert await repos(OWN_USER) == ["code-w"]
    assert await repos(WHOLE_NAMESPACE) == ["code-g", "code-w"]


# A removal the request does not hold, and the label scopes of namespace `n`: one that
# leaves out the heads that carry it, one whose removal summary went unread (every head
# that carries a removal left out), one that reads the shadow alone, and one that leaves
# out no row.
LAPSED = "team#0:everyone"
HIDING = {
    "unheld": LabelScope(targets=("n",), unheld={"n": (LAPSED,)}),
    "unread": LabelScope(targets=("n",), summary_unread=True),
    "shadows_only": LabelScope(targets=("n",), shadows_only=frozenset({"n"})),
}


def _labels(scope: LabelScope, *, labelled_org: bool = True) -> None:
    """The request's label scope of `n` is `scope`; `labelled_org` False: the org holds no
    row that not every reader of its namespace reads."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    async def possible(org: str) -> bool:
        return labelled_org

    label_scope.install(load, possible)


def _labelled_head(name: str, removed: tuple[str, ...] = (), version: int = 1) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, status, reach_removed, version) VALUES ('o', 'n', 'a', '-', '-', "
        f"'k-{name}', '{ID[name]}', '\"t\"', 'active', {list(removed)!r}, {version})"
    )


@pytest.mark.parametrize("form", sorted(HIDING))
async def test_the_namespace_reads_leave_out_the_refs_of_a_head_the_labels_hide(
    form: str,
) -> None:
    """Fails when a namespace read of the refs counts a ref of a memory whose head the
    request's label condition leaves out: memory `a`, whose ref sorts first, carries a
    removal the request does not hold. Its refs answer as refs that do not exist, in each
    read, and before the limit of each limited one: the read of one ref answers `b`'s, and
    the check for a ref of `code-g` or `code-w` finds `b`'s, where reads that left `a`'s out
    after their limit would answer none and False. A request whose labels leave out no row
    reads them. A ref whose memory holds no head here (`c`) reads the same under every scope that
    reads `n`'s own rows; the fail-closed guard for a scope that reads none of them
    (`shadows_only`) reads no ref of `n`."""
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"),
        clickhouse_local.ddl("memory_event_refs"),
        _labelled_head("a", (LAPSED,)),
        _labelled_head("b"),
        _ref("a", "12", 1, cue="in_progress", cns="code-g"),
        _ref("b", "13", 1, cue="in_progress"),
        _ref("c", "14", 1, cue="in_progress"),
        # one part, in sort-key order: a read that stops at its first row meets `a`'s first
        "OPTIMIZE TABLE loom.memory_event_refs FINAL",
    )

    async def reads() -> tuple[list[str], list[str], list[str], bool, bool]:
        first = await store.cued_in_namespace(
            "o", "n", scope=WHOLE_NAMESPACE, readable=TRUNKS, limit=1, ch=ch
        )
        every = await store.cued_in_namespace(
            "o", "n", scope=WHOLE_NAMESPACE, readable=TRUNKS, ch=ch
        )
        named = await store.code_namespaces_of("o", "n", scope=WHOLE_NAMESPACE, **READS, ch=ch)
        has = await store.has_cued_refs("o", "n", ["code-g"], scope=WHOLE_NAMESPACE, ch=ch)
        either = await store.has_cued_refs(
            "o", "n", ["code-g", "code-w"], scope=WHOLE_NAMESPACE, ch=ch
        )
        keys = [r["memory_key"] for r in first], [r["memory_key"] for r in every]
        return *keys, named, has, either

    _labels(HIDING[form])
    hidden = await reads()
    _labels(LabelScope(targets=("n",)))
    shown = await reads()
    if form == "shadows_only":
        assert hidden == ([], [], [], False, False)
    else:
        assert hidden == (["k-b"], ["k-b", "k-c"], ["code-w"], False, True)
    assert shown == (["k-a"], ["k-a", "k-b", "k-c"], ["code-g", "code-w"], True, True)


@pytest.mark.parametrize("newest_hidden", [False, True], ids=["removal-lifted", "removal-added"])
async def test_a_memory_is_judged_by_its_newest_version(newest_hidden: bool) -> None:
    """Fails when a namespace read judges a memory by a version older than its newest: `a`
    holds two versions in two parts, one carrying a removal the request does not hold. Its
    ref is read when the newest version lifted the removal, and left out when the newest
    added it, in each read."""
    removed: tuple[str, ...] = (LAPSED,)
    older, newer = ((), removed) if newest_hidden else (removed, ())
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"),
        clickhouse_local.ddl("memory_event_refs"),
        "SYSTEM STOP MERGES loom.memory",
        _labelled_head("a", older, version=1),
        _labelled_head("a", newer, version=2),
        _ref("a", "12", 1, cue="in_progress"),
    )
    _labels(HIDING["unheld"])
    every = await store.cued_in_namespace("o", "n", scope=WHOLE_NAMESPACE, readable=TRUNKS, ch=ch)
    named = await store.code_namespaces_of("o", "n", scope=WHOLE_NAMESPACE, **READS, ch=ch)
    has = await store.has_cued_refs("o", "n", ["code-w"], scope=WHOLE_NAMESPACE, ch=ch)
    read = ([r["memory_key"] for r in every], named, has)
    assert read == (([], [], False) if newest_hidden else (["k-a"], ["code-w"], True))


async def test_the_heads_are_read_only_where_the_labels_leave_a_row_out() -> None:
    """A request whose labels leave out no row of the namespace sends each namespace read
    of the refs alone, as a namespace without labels: no head is read. One whose labels
    leave rows out reads the heads of those refs' memories by their identities within the
    namespace's own name, under FINAL, with the set of identities handed the index capped,
    and still narrows the refs by the sort key's (org, namespace) prefix. Each
    holds the request's store figures back as a read at keys does: under labels that leave
    rows out, and in an org that may hold a labelled row, whose derived shadow's refs a
    granule at the edge of the namespace's can hold; an org that holds none keeps them."""
    plain = LabelScope(targets=("n",))
    sent: dict[str, _Recording] = {}
    withheld: dict[str, bool] = {}
    for name, label, labelled_org in (
        ("plain", plain, False),
        ("plain in a labelled org", plain, True),
        ("hiding", HIDING["unheld"], True),
    ):
        _labels(label, labelled_org=labelled_org)
        ch, work = _Recording(), request_work.RequestWork()
        with request_work.bind(work):
            await store.cued_in_namespace("o", "n", scope=WHOLE_NAMESPACE, readable=TRUNKS, ch=ch)
            await store.cued_in_namespace(
                "o", "n", scope=OWN_SESSION, readable=TRUNKS, keys=["k-a"], ch=ch
            )
            await store.code_namespaces_of("o", "n", scope=WHOLE_NAMESPACE, **READS, ch=ch)
            await store.has_cued_refs("o", "n", ["code-w"], scope=WHOLE_NAMESPACE, ch=ch)
        sent[name], withheld[name] = ch, work.store_parts_withheld
    assert withheld == {"plain": False, "plain in a labelled org": True, "hiding": True}
    assert [r[0] for r in sent["plain"].reads] == [
        r[0] for r in sent["plain in a labelled org"].reads
    ]
    assert len(sent["plain"].reads) == len(sent["hiding"].reads) == 4
    assert not any("loom.memory " in sql or "SETTINGS" in sql for sql, _ in sent["plain"].reads)
    heads = (
        "FROM loom.memory FINAL WHERE org = {org:String} AND namespace IN {lk_n:Array(String)} "
        "AND (namespace, agent, user_id, session_id, memory_key) IN "
    )
    cap = "SETTINGS use_index_for_in_with_subqueries_max_values = 1000"
    assert all(heads in sql and sql.endswith(cap) for sql, _ in sent["hiding"].reads)
    assert all(params["lk_n"] == ["n"] for _, params in sent["hiding"].reads)
    setup = [
        clickhouse_local.ddl("memory_event_refs"),
        clickhouse_local.ddl("memory"),
        _ref("a", "12", 1),
        _labelled_head("a"),
    ]
    for sql, params in sent["hiding"].reads:
        assert _primary_keys(setup, sql, params)[:2] == ["org", "namespace"]


async def test_the_repository_reads_name_where_refs_live() -> None:
    ch = _refs_ch(*ROWS)
    assert await store.code_namespaces_of("o", "n", scope=WHOLE_NAMESPACE, **READS, ch=ch) == [
        "code-w",
        TAG,
    ]
    assert sorted(await store.ref_repos(ch=ch)) == [("o", "code-w")]


async def test_the_repository_read_takes_its_places_by_name_from_what_the_caller_reads() -> None:
    """Fails when the namespace's repository read fills its limit in the order it meets
    the refs, or before it leaves out a repository the caller may not read: a trunk not
    among `readable`, and the `repo:` tag of a repository indexed here whose trunk the
    caller may not read (`unread_tags`). It names the rest first by name, a `repo:` tag of
    a repository not indexed here among them."""
    unread = "repo:0000000000"
    ch = _refs_ch(
        *ROWS,
        _ref("e", "20", 1, cns="code-s"),
        _ref("e", "21", 1, cns=unread),
        _ref("f", "22", 1, cns="code-g"),
    )

    async def named(readable: list[str], unread_tags: list[str], limit: int = 20) -> list[str]:
        return await store.code_namespaces_of(
            "o",
            "n",
            scope=WHOLE_NAMESPACE,
            readable=readable,
            folded={},
            unread_tags=unread_tags,
            limit=limit,
            ch=ch,
        )

    every = ["code-g", "code-s", "code-w"]
    assert await named(every, []) == [*every, unread, TAG]
    assert await named(every, [], limit=1) == ["code-g"]
    assert await named(["code-w"], [unread], limit=2) == ["code-w", TAG]
    assert await named([], [unread]) == [TAG]
    assert await named([], [unread, TAG]) == []


async def test_a_repository_takes_one_place_under_its_trunk_and_its_tag() -> None:
    """Fails when a repository whose refs are stored under its trunk and under its
    `repo:` tag takes two places of the repository read: a tag in `folded` names its
    trunk, so of two places the second goes to the next repository by name. It answers
    alike, and the namespace's refs read too, with lists longer than one form field,
    each bound in as many parameters as it takes."""
    last = "repo:ffffffffff"  # a repository not indexed here, its tag sorting last
    ch = _refs_ch(*ROWS, _ref("e", "20", 1, cns=last))

    async def named(client: Any = ch, **reads: Any) -> list[str]:
        return await store.code_namespaces_of(
            "o", "n", scope=WHOLE_NAMESPACE, **(READS | reads), limit=2, ch=client
        )

    assert await named() == ["code-w", TAG]
    assert await named(folded={TAG: "code-w"}) == ["code-w", last]
    many = [f"code-x{n:05d}" for n in range(6000)]
    wide = {
        "readable": [*many, *TRUNKS],
        "folded": {f"repo:f{n:09x}": cns for n, cns in enumerate(many)} | {TAG: "code-w"},
        "unread_tags": [f"repo:0{n:09x}" for n in range(6000)],
    }
    assert await named(**wide) == ["code-w", last]
    refs = await store.cued_in_namespace(
        "o", "n", scope=WHOLE_NAMESPACE, readable=wide["readable"], ch=ch
    )
    assert _got(refs) == [("k-a", "code-w", "12", 2), ("k-c", "code-w", "12", 1)]
    recording = _Recording()
    await named(recording, **wide)
    await store.cued_in_namespace(
        "o", "n", scope=WHOLE_NAMESPACE, readable=wide["readable"], ch=recording
    )
    (_, repos), (_, cued) = recording.reads
    assert {"readable_1", "unread_1", "fold_tag_1", "fold_trunk_1"} <= repos.keys()
    assert "readable_1" in cued


async def test_the_cued_ref_check_honours_only_kept_wording() -> None:
    """S8: whether a memory of the namespace names a repository's items in wording a read
    honours. A ref of a dropped class (`waiting`), a cue-less one and a tombstoned one do
    not count; a tag row of a repository not indexed here does; an empty list reads
    nothing."""
    ch = _refs_ch(
        _ref("a", "12", 1),  # `waiting`: no read honours it any more
        _ref("a", "13", 1, cue=""),
        _ref("b", "12", 1, cue="draft", gone="now()"),
        _ref("c", "12", 1, cue="until", cns=TAG),
        _ref("d", "12", 1, cue="in_progress", ns="other"),
    )
    whole = WHOLE_NAMESPACE
    assert await store.has_cued_refs("o", "n", ["code-w"], scope=whole, ch=ch) is False
    assert await store.has_cued_refs("o", "n", ["code-w", TAG], scope=whole, ch=ch) is True
    assert await store.has_cued_refs("o", "other", ["code-w"], scope=whole, ch=ch) is True
    recording = _Recording()
    assert await store.has_cued_refs("o", "n", [], scope=whole, ch=recording) is False
    assert recording.reads == []


SHA = {s: s * 64 for s in "abc"}


def _version(sha: str, version: int, at: str, *, key: str = "k-a") -> str:
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, value, content_sha256, updated_at, created_at, version) "
        f"VALUES ('o', 'n', 'a', '-', '-', '{key}', '{ID['a']}', '\"t\"', '{SHA[sha]}', "
        f"'{at}', '{at}', {version})"
    )


def _versions_ch() -> clickhouse_local.LocalCH:
    return clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory_versions"),
        "SYSTEM STOP MERGES loom.memory_versions",
        _version("a", 1, "2026-11-01 09:00:00"),
        _version("a", 2, "2026-11-20 09:00:00"),  # a pin writes the text again
        _version("b", 3, "2026-12-01 09:00:00"),
        _version("a", 4, "2026-12-05 09:00:00"),  # back to the first text
        _version("c", 1, "2026-10-01 09:00:00", key="k-other"),
    )


def _head(sha: str, key: str = "k-a") -> dict[str, Any]:
    return {
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "mid": ID["a"],
        "sha": sha,
    }


async def test_first_written_is_the_earliest_version_of_that_text() -> None:
    ch = _versions_ch()
    got = await store.first_written("o", [_head(SHA["a"]), _head(SHA["b"]), _head("0")], ch=ch)
    # clickhouse-local answers a DateTime as text; the driver as a datetime
    assert {k: str(v) for k, v in got.items()} == {
        (ID["a"], SHA["a"]): "2026-11-01 09:00:00",
        (ID["a"], SHA["b"]): "2026-12-01 09:00:00",
    }
    assert await store.first_written("o", [_head(SHA["c"])], ch=ch) == {}  # not this key's text


class _Recording:
    """A client that keeps each statement and its parameters and returns no rows."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.reads.append((sql, dict(params or {})))
        return []


def _primary_keys(setup: list[str], sql: str, params: dict[str, Any]) -> list[str]:
    """The sort-key columns ClickHouse narrows `sql` by."""
    rows = clickhouse_local.run(setup, f"EXPLAIN indexes = 1 {sql}", params)
    plan = "\n".join(row["explain"] for row in rows)
    primary = plan.split("PrimaryKey", 1)[1].split("Condition:", 1)[0]
    return re.findall(r"^[\s│]+(\w+)$", primary.split("Keys:", 1)[1], re.M)


async def test_every_read_narrows_by_the_sort_key() -> None:
    ch = _Recording()
    await store.refs_for_memories("o", [_at("a")], ch=ch)
    await store.cued_for_memories("o", [("n", ID["a"])], ch=ch)
    for scope in (WHOLE_NAMESPACE, OWN_SESSION):
        await store.cued_in_namespace("o", "n", scope=scope, readable=TRUNKS, ch=ch)
        await store.cued_in_namespace("o", "n", scope=scope, readable=TRUNKS, keys=["k-a"], ch=ch)
        await store.has_cued_refs("o", "n", ["code-w"], scope=scope, ch=ch)
    refs = [clickhouse_local.ddl("memory_event_refs"), _ref("a", "12", 1)]
    keyed = [_primary_keys(refs, sql, params) for sql, params in ch.reads]
    # the reads by memory narrow by memory_id; the namespace reads by its prefix, under a
    # read scope too
    assert keyed[0][:3] == keyed[1][:3] == ["org", "namespace", "memory_id"]
    assert len(keyed[2:]) == 6 and all(k[:2] == ["org", "namespace"] for k in keyed[2:])
    assert all("scope_sid" in params for _, params in ch.reads[5:])
    ch = _Recording()
    await store.first_written("o", [_head(SHA["a"])], ch=ch)
    ((sql, params),) = ch.reads
    versions = [clickhouse_local.ddl("memory_versions"), _version("a", 1, "2026-11-01 09:00:00")]
    assert _primary_keys(versions, sql, params) == [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_key",
    ]


def _memory(name: str, *, gone: bool = False) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, status, tombstoned_at, version) VALUES ('o', 'n', 'a', '-', '-', "
        f"'k-{name}', '{ID[name]}', '\"t\"', 'active', {'now()' if gone else 'NULL'}, 1)"
    )


def _kept(tmp_path: Any) -> clickhouse_local.KeptCH:
    return clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_event_refs")
    )


async def _left(ch: clickhouse_local.KeptCH) -> list[tuple[str, str, int]]:
    """The newest version of each ref left, a tombstone included."""
    rows = await ch.query_all(
        "SELECT memory_key, ref, version FROM loom.memory_event_refs FINAL ORDER BY memory_key, ref"
    )
    return [(r["memory_key"], r["ref"], int(r["version"])) for r in rows]


async def test_insert_after_erasure_is_redeleted(tmp_path: Any) -> None:
    """Refs written from a head read before an erasure are deleted again."""
    ch = _kept(tmp_path)
    await ch.execute(_memory("a"))  # "b" was erased: no row left
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, "
        f"status, version) VALUES ('{ID['f']}', 'o', 'user', 'u', 'op', 'in_progress', 1)"
    )
    rows = [
        store.ref_row(
            org="o",
            namespace="n",
            memory_id=ID[n],
            memory_key=f"k-{n}",
            ref="12",
            written_at=datetime(2026, 12, 1),
        )
        for n in "ab"
    ]
    await store.insert(rows, ch=ch)
    assert [key for key, _, _ in await _left(ch)] == ["k-a"]


async def test_the_ref_sweep_drops_gone_memories_and_old_tombstones(tmp_path: Any) -> None:
    ch = _kept(tmp_path)
    for statement in (
        _memory("a"),
        _memory("b", gone=True),
        _ref("a", "12", 1),
        _ref("a", "13", 1),
        _ref("a", "13", 2, gone="now() - INTERVAL 30 DAY"),  # long tombstoned
        _ref("a", "14", 1),
        _ref("a", "14", 2, gone="now()"),  # tombstoned today: kept a while
        _ref("b", "12", 1),  # a deleted memory's
        _ref("c", "12", 1),  # an erased memory's
    ):
        await ch.execute(statement)
    nxt, dropped = await sweep_page(None, 10, table=store.TABLE, ch=ch)
    assert (nxt, dropped) == (None, 2)
    # the tombstone of today stays, and so would the versions under it
    assert await _left(ch) == [("k-a", "12", 1), ("k-a", "14", 2)]


async def test_sweep_drops_refs_of_a_retained_out_memory(tmp_path: Any) -> None:
    """A memory that left by retention or a mutation has no row: its refs go."""
    ch = _kept(tmp_path)
    await ch.execute(_ref("e", "12", 1))
    assert await sweep_page(None, 10, table=store.TABLE, ch=ch) == (None, 1)
    assert await _left(ch) == []
