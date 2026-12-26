"""A source's re-derivation after a profile change against a ClickHouse server, through
the profile calls and the `knowledge_item_derive` pass run in this process
(`tests/integration/_in_process.py`): the pass's first lap derives the stored items
under the stored profile; a dry run counts the items an apply would re-derive and writes
nothing; an apply starts a backfill that the pass runs to its end, every item's record
then at the new profile version with the links the new rule states; a cancel stops the
walk until a resume, after which the lap ends, a writer cannot send one, and an
administrator of another namespace finds no source of the name there; an apply that adds
a key output writes again, through the write path and with no embedder call, the item
whose chunks lack its key, with every field of its row but those a new version takes, so
a fact citing it reads no change and a definition taken from it reads changed, and
stamps the other; one org's backfill leaves another org's items of the same
source name and addresses alone; a pass over a settled source reads no document text;
and the alias catch-up gives a pushed document stored before the link writers ran its
lookup alias, then reads its namespace no more.

A defect these fail on: a statement of the lap's key, record, count, chunk-key,
namespace or pending-record reads that ClickHouse refuses or that misses a live copy; a
lap that never ends, or ends before every item is derived; a state or control row
written where the answer does not read it; a cancel the pass does not honour or another
namespace's caller reaches; a rewrite that calls the embedder, leaves its chunks without
the key, drops a field of the row or changes the hash a citation compares;
a read or write of another org's rows; a settled pass that reads `content`; an alias
catch-up that skips a pushed document or walks a done namespace again. The pass's other
cases are the unit tests' (`test_item_derive_pass.py`), with the stores stubbed. Skips
without LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.ch import quota_key_var
from server.core.errors import AuthInsufficientError, NotFoundError
from server.embedding import get_embedder
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import (
    item_derive,
    item_links_read,
    item_links_write,
    links_expand,
    source_sync,
    sources,
)
from server.knowledge.app import source_profile as profiles
from server.knowledge.app.document_state import HeadState
from server.knowledge.domain import item_derive as derive_domain
from server.knowledge.domain.item_links import AliasReason
from server.knowledge.domain.source_profile import (
    KEYS_CLASS,
    SourceProfile,
    class_digests,
    digest_parts,
)
from server.knowledge.domain.sources import (
    DERIVE_ALIASES_KEY,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
)
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import documents as documents_store
from server.knowledge.store import item_derive as derive_store
from server.knowledge.store import item_links as links_store
from server.knowledge.store import sources as sources_store
from server.knowledge.workers import item_derive as worker
from server.memory.app import curator_citing
from server.memory.domain import curator
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from tests.integration._in_process import drain, stores
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
NAME = "tickets"
ITEMS = 30
FIXED_BY = {
    "id": "fixed_by",
    "field": "fixed_by",
    "relation": "fixed_by",
    "template": "https://code.example.com/acme/app/changes/{value}",
}
ERROR_KEYS: dict[str, Any] = {
    "id": "error_codes",
    "pattern": r"\berror (?P<code>[0-9]{1,4})\b",
    "address": {"template": "https://errors.example.com/{code}", "context": "none"},
    "output": [{"type": "key", "kind": "error_code", "capture": "code"}],
}


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    yield


@pytest.fixture
def only(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """The pass reaches the sources of `orgs` alone, and the alias catch-up of none of
    them unless `aliases`: the store holds every other test's sources and documents."""

    def scope(*orgs: str, aliases: bool = False) -> None:
        every = sources_store.all_active_sources

        async def ours(**kw: Any) -> list[KnowledgeSource]:
            return [s for s in await every(**kw) if s.org in orgs]

        async def directory() -> list[str]:
            return sorted(orgs) if aliases else []

        monkeypatch.setattr(item_derive.source_store, "all_active_sources", ours)
        monkeypatch.setattr(item_derive.store, "directory_orgs", directory)

    return scope


def _caller(org: str, role: Role = Role.ADMIN, namespace: str = NS) -> AuthInfo:
    return AuthInfo(
        subject="ops@example.com",
        org=org,
        namespaces=(namespace,),
        roles=(role,),
        is_service_account=True,
    )


def _admin(org: str) -> AuthInfo:
    return _caller(org)


async def _as[T](caller: AuthInfo, call: Callable[[], Awaitable[T]]) -> T:
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


def _uri(n: int) -> str:
    return f"https://tracker.example.com/acme/{n}"


async def _seeded(ch_client: Any, org: str) -> KnowledgeSource:
    """The source and its ITEMS stored copies, as its sync wrote them, each naming the
    change that fixed it."""
    seed_source(ch_client, org, NS, NAME)
    src = await sources_store.get_source(org, NS, NAME)
    assert src is not None
    for n in range(1, ITEMS + 1):
        await document(
            org,
            NS,
            _uri(n),
            f"Ticket {n}.",
            title=f"Ticket {n}",
            tags=(f"source:{NAME}",),
            actor=SYNC_WORKER_ACTOR,
            metadata={"fixed_by": str(n)},
            source_class="imported",
            user_id="ada@example.com",
        )
    return src


async def _source(ch_client: Any, org: str) -> KnowledgeSource:
    seed_source(ch_client, org, NS, NAME)
    src = await sources_store.get_source(org, NS, NAME)
    assert src is not None
    return src


async def _synced(src: KnowledgeSource, uri: str, content: str) -> None:
    """`uri` written as the source's sync writes an item, through the write path."""
    when = datetime.now(UTC).replace(microsecond=0).isoformat()
    item = {"id": uri.rsplit("/", 1)[-1], "name": "Ticket", "modifiedTime": when}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(src, item, uri, content, ingested_format="")
    await drain()


async def _passes(until: Callable[[], Awaitable[bool]], most: int = 5) -> None:
    for _ in range(most):
        await item_derive.run_pass(deadline_s=60)
        if await until():
            return
    raise AssertionError("the lap did not end")


async def _shown(src: KnowledgeSource) -> Any:
    found = await item_derive.shown_derivation(src, await profiles.read(src), counts=True)
    assert found is not None
    return found


async def _records(org: str) -> dict[str, Any]:
    return await links_store.derivation_records(org, NS, [_uri(n) for n in range(1, ITEMS + 1)])


async def _fixed_by(org: str) -> set[str]:
    """The items holding a live link of the `fixed_by` field rule, whatever direction the
    relation's ontology stores it in."""
    owned = await links_store.live_owned(org, NS, [_uri(n) for n in range(1, ITEMS + 1)])
    return {
        uri
        for uri, rows in owned.items()
        if any(r.asserter == "field:fixed_by" and not r.removed for r in rows.values())
    }


async def test_an_apply_backfills_every_item_and_reports_its_progress(
    ch_client: Any, gate_open: None, only: Callable[[str], None]
) -> None:
    org = unique_org("derive-apply")
    only(org)
    sent = SourceProfile.model_validate({"links": [FIXED_BY]})
    async with stores():
        src = await _seeded(ch_client, org)

        async def current() -> bool:
            return (await _shown(src)).state == "current"

        # The first lap derives every copy under the defaults.
        await _passes(current)
        before = await _records(org)
        assert len(before) == ITEMS and await _fixed_by(org) == set()

        preview = await _as(_admin(org), lambda: profiles.preview(src, sent))
        assert preview.backfill is not None
        assert (preview.backfill.items, preview.backfill.classes) == (ITEMS, ["links"])
        assert await _records(org) == before

        answer = await _as(_admin(org), lambda: profiles.apply(src, sent))
        assert answer.changed
        started = await _shown(src)
        assert (started.state, started.profile_version) == ("backfill", answer.profile_version)

        await _passes(current)
        ended = await _shown(src)
        records = await _records(org)
        linked = await _fixed_by(org)
    assert (ended.done, ended.total, ended.unprocessed) == (ITEMS, ITEMS, {})
    assert ended.finished_at
    assert {r.profile_version for r in records.values()} == {answer.profile_version}
    assert {r.state for r in records.values()} == {"current"}
    assert linked == {_uri(n) for n in range(1, ITEMS + 1)}


async def test_a_cancel_stops_the_backfill_until_a_resume(
    ch_client: Any, gate_open: None, only: Callable[[str], None]
) -> None:
    org = unique_org("derive-cancel")
    only(org)
    sent = SourceProfile.model_validate({"links": [FIXED_BY]})
    async with stores():
        src = await _seeded(ch_client, org)

        async def current() -> bool:
            return (await _shown(src)).state == "current"

        await _passes(current)
        answer = await _as(_admin(org), lambda: profiles.apply(src, sent))
        cancelled = await _as(_admin(org), lambda: item_derive.set_derivation(src, "cancel"))
        assert cancelled.state == "cancelled"
        for _ in range(2):
            await item_derive.run_pass(deadline_s=60)
        held = await _shown(src)
        assert (held.state, held.done) == ("cancelled", 0)
        assert await _fixed_by(org) == set()

        resumed = await _as(_admin(org), lambda: item_derive.set_derivation(src, "resume"))
        assert resumed.state == "backfill"
        await _passes(current)
        records = await _records(org)
        linked = await _fixed_by(org)
    assert {r.profile_version for r in records.values()} == {answer.profile_version}
    assert len(linked) == ITEMS


async def test_only_the_sources_namespace_admin_cancels_a_backfill(
    ch_client: Any, gate_open: None, only: Callable[..., None]
) -> None:
    """A writer of the source's namespace is refused, and an administrator of another
    namespace, which holds no source of the name, gets the answer for a missing source."""
    org = unique_org("derive-writer")
    only(org)
    sent = SourceProfile.model_validate({"links": [FIXED_BY]})
    ask = KnowledgeSourceUpdateInput(org=org, namespace=NS, name=NAME, derivation="cancel")
    elsewhere = KnowledgeSourceUpdateInput(org=org, namespace="ops", name=NAME, derivation="cancel")
    async with stores():
        src = await _seeded(ch_client, org)
        await _passes(lambda: _is_current(src))
        await _as(_admin(org), lambda: profiles.apply(src, sent))
        with pytest.raises(AuthInsufficientError):
            await _as(
                _caller(org, Role.WRITER), lambda: sources.handle_knowledge_source_update(ask)
            )
        with pytest.raises(NotFoundError) as missing:
            await _as(
                _caller(org, namespace="ops"),
                lambda: sources.handle_knowledge_source_update(elsewhere),
            )
        held = await _shown(src)
    assert missing.value.to_detail()["code"] == "SOURCE_NOT_FOUND"
    assert held.state == "backfill"


async def test_a_key_apply_rewrites_with_stored_vectors_and_stamps_the_rest(
    ch_client: Any, gate_open: None, only: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("derive-keys")
    only(org)
    keyed, plain = _uri(1), _uri(2)
    async with stores():
        src = await _source(ch_client, org)
        await _synced(src, keyed, "The deploy failed with error 62.")
        await _synced(src, plain, "Nothing here names a code.")
        await _passes(lambda: _is_current(src))
        before = await documents_store.get_many_by_uris(org, NS, [keyed, plain])
        embedded = _counted_embeds(monkeypatch)
        sent = SourceProfile.model_validate({"extractors": [ERROR_KEYS]})
        await _as(_admin(org), lambda: profiles.apply(src, sent))
        await _passes(lambda: _is_current(src))
        model = get_embedder().model_name
        held = await chunks_store.live_keys_by_uri(org, NS, [keyed, plain], embedding_model=model)
        records = await links_store.derivation_records(org, NS, [keyed, plain])
        after = await documents_store.get_many_by_uris(org, NS, [keyed, plain])
        wanted = class_digests(sent, item_links_write.WRITE_PATH_CLASSES)[KEYS_CLASS]
    assert embedded == []
    assert held.get(keyed) == {"error_code:62"} and not held.get(plain)
    assert {u: digest_parts(r.profile_digest).get(KEYS_CLASS) for u, r in records.items()} == {
        keyed: wanted,
        plain: wanted,
    }
    revisions = {r.source_uri: r.revision for r in before}
    moved = {r.source_uri for r in after if r.revision != revisions[r.source_uri]}
    assert moved == {keyed}  # the item whose chunks already held its keys is not written
    # The rewrite keeps every field of the row but those a new version takes.
    was, now = ({r.source_uri: r for r in rows}[keyed] for rows in (before, after))
    new_version = {"revision", "version", "doc_id", "ingested_at"}
    assert now.model_dump(exclude=new_version) == was.model_dump(exclude=new_version)
    # A fact citing the item compares the hash of its title and text, which the rewrite
    # keeps: no changed evidence. A definition taken from it compares the row's version,
    # which every write moves: listed as changed, as after any write of the same text.
    head = HeadState(now.version, now.content_sha256, deleted=False)
    assert (
        was.content_sha256 and curator.citation_state(was.content_sha256, head.content_sha256) == ""
    )
    assert curator_citing._definition_state(was.version, head) == curator.SOURCE_CHANGED


async def test_one_orgs_backfill_leaves_another_orgs_items_alone(
    ch_client: Any, gate_open: None, only: Callable[..., None]
) -> None:
    ours, theirs = unique_org("derive-ours"), unique_org("derive-theirs")
    only(ours, theirs)
    sent = SourceProfile.model_validate({"links": [FIXED_BY]})
    async with stores():
        src = await _seeded(ch_client, ours)
        other = await _seeded(ch_client, theirs)
        await _passes(lambda: _all_current([src, other]))
        kept = await _records(theirs)
        answer = await _as(_admin(ours), lambda: profiles.apply(src, sent))
        await _passes(lambda: _is_current(src))
        records, linked = await _records(ours), await _fixed_by(ours)
        their_records, their_links = await _records(theirs), await _fixed_by(theirs)
        their_state = await _shown(other)
    assert {r.profile_version for r in records.values()} == {answer.profile_version}
    assert len(linked) == ITEMS
    assert their_records == kept and their_links == set()
    assert (their_state.state, their_state.profile_version) == ("current", 0)


async def test_a_pass_over_a_settled_source_reads_no_text(
    ch_client: Any, gate_open: None, only: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("derive-quiet")
    only(org, aliases=True)
    async with stores() as ch:
        src = await _seeded(ch_client, org)
        await _passes(lambda: _settled(src))
        # Every repair check is due, the source's and the alias catch-up's.
        monkeypatch.setattr(derive_domain, "REPAIR_EVERY_S", 0)
        monkeypatch.setattr(item_derive, "REPAIR_EVERY_S", 0)
        start = (await ch.query_one("SELECT toString(now64(6)) AS t"))["t"]
        # A quota key of the test's own marks every statement of the pass, whatever its
        # query tag: a step under a tag of its own replaces the worker's.
        key = f"{org}:settled-pass"
        marked = quota_key_var.set(key)
        try:
            await worker.run_pass()
        finally:
            quota_key_var.reset(marked)
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        logged = await ch.query_all(
            "SELECT query, columns FROM system.query_log "
            "WHERE type = 'QueryFinish' AND event_time_microseconds >= toDateTime64({t:String}, 6) "
            "AND quota_key = {key:String}",
            params={"t": start, "key": key},
        )
    assert any("item_derivations" in r["query"] for r in logged)  # the repairs ran
    assert any("knowledge_source_rules" in r["query"] for r in logged)  # under its own tag
    assert [r["query"] for r in logged if "loom.documents.content" in r["columns"]] == []


async def test_a_pushed_document_stored_before_the_link_writers_gets_its_alias(
    ch_client: Any, gate_open: None, only: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("derive-alias")
    only(org, aliases=True)
    pushed = "https://wiki.example.com/acme/runbook"
    async with stores():
        src = await _seeded(ch_client, org)
        # Written as a person's push before the link writers ran: no alias, no record.
        await document(org, "ns3", pushed, "Runbook.", title="Runbook", actor="user:ada")
        await _passes(lambda: _settled(src))
        aliases = await links_store.live_aliases(org, "ns3", [pushed])
        position = await derive_store.alias_position(org)
        pages: list[str] = []
        walked = derive_store.page_all_keys

        async def page_all_keys(org: str, namespace: str, **kw: Any) -> Any:
            pages.append(namespace)
            return await walked(org, namespace, **kw)

        monkeypatch.setattr(derive_store, "page_all_keys", page_all_keys)
        await item_derive.run_pass(deadline_s=60)
    assert [a.reason for a in aliases.get(pushed, {}).values() if not a.removed] == [
        AliasReason.LOOKUP_FORM
    ]
    assert position == ("ns3", {"cursor": "", "done": True})
    assert pages == []  # a namespace done is not read again


async def _is_current(src: KnowledgeSource) -> bool:
    return (await _shown(src)).state == "current"


async def _all_current(srcs: Sequence[KnowledgeSource]) -> bool:
    return all([await _is_current(s) for s in srcs])


async def _settled(src: KnowledgeSource) -> bool:
    """The source's lap ended and its org's alias catch-up is done."""
    held = await derive_store.read_keyed(src.org, [("", DERIVE_ALIASES_KEY)])
    return await _is_current(src) and held.get(("", DERIVE_ALIASES_KEY), {}).get("done") is True


def _counted_embeds(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The texts each embedder call is asked for, from now on."""
    calls: list[int] = []
    kind = type(get_embedder())
    one, many = kind.embed, kind.embed_many

    async def embed(self: Any, text: str) -> list[float]:
        calls.append(1)
        return await one(self, text)

    async def embed_many(self: Any, texts: list[str]) -> list[list[float]]:
        calls.append(len(texts))
        return await many(self, texts)

    monkeypatch.setattr(kind, "embed", embed)
    monkeypatch.setattr(kind, "embed_many", embed_many)
    return calls
