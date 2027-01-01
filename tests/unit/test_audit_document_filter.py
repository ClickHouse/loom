"""`audit.list`'s document check: `document` (an address, or a Drive or Slack link to
it) and `document_source` with `document_day` (a recording source's transcripts by
meeting day). One admin check per call, never per row; the rows are matched on the
address hashes and clear addresses the writers store (the keyed hash this build writes,
the sha256 an earlier build wrote), and a day's documents on the `.removed` and
`.deferred` rows' source and item time. CH-free: the statements are
recorded (`tests/unit/ch_fake.py`)."""

from __future__ import annotations

from datetime import date
from typing import Any

import pydantic
import pytest

from server.auth import authz
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.errors import AuthInsufficientError, ValidationError
from server.insights.api.models_audit import AuditListInput
from server.insights.app import audit as handler
from server.insights.store import audit as audit_store
from server.knowledge.app import sources
from server.knowledge.app.removal_audit import address_hmac, address_sha256, sha256_hmac
from server.knowledge.domain.source_links import document_addresses
from server.knowledge.store import sources as sources_store
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "legal"
TEAM, CHANNEL = "T0123ABCD", "C0123ABCD"
PERMALINK = f"https://acme.slack.com/archives/{CHANNEL}/p1701234567123456"
DOC = "https://docs.google.com/document/d/1AbC/edit"
# The scope gate itself, before the `admin` fixture stubs it.
_ROW_IN_SCOPE = authz.row_in_scope
_ADMIN = AuthInfo(
    subject="ann", org=ORG, namespaces=(NS,), roles=(handler.Role.ADMIN,), is_service_account=False
)


@pytest.fixture()
def admin(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Any]]:
    """The caller is an admin of every namespace; the admin checks asked, recorded."""
    import server.auth.authz as authz
    import server.identity.app.restricted_access as restricted

    asked: list[tuple[str, str, Any]] = []

    async def reach(org: str, namespace: str, role: Any = None) -> bool:
        asked.append((org, namespace, role))
        return True

    async def in_scope(*_: Any, **__: Any) -> bool:
        return True

    async def noted(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(authz, "row_in_scope", in_scope)
    monkeypatch.setattr(restricted, "note_restricted_access", noted)
    return asked


@pytest.fixture()
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    fake = RecordingCH().on("FROM loom.audit_log", [])
    return fake.install(monkeypatch, "server.insights.app.audit")


def _check(**fields: Any) -> AuditListInput:
    return AuditListInput(org=ORG, **fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"document": DOC},
        {"namespace": NS, "document_source": "board-calls"},
        {"namespace": NS, "document_day": date(2026, 11, 4)},
        {"namespace": NS, "document": DOC, "document_source": "board-calls"},
        {"namespace": NS, "document": DOC, "document_day": date(2026, 11, 4)},
        {"namespace": NS, "document": "  \n"},
        {"namespace": NS, "document_source": " ", "document_day": date(2026, 11, 4)},
    ],
)
async def test_a_check_without_its_fields_is_refused_before_any_read(
    fields: dict[str, Any], admin: list, ch: RecordingCH
) -> None:
    with pytest.raises(ValidationError) as e:
        await handler.handle_audit_list(_check(**fields))
    assert e.value.code == "VALIDATION_FAILED"
    assert not ch.calls and not admin


@pytest.mark.parametrize("field", ["document", "document_source"])
def test_an_empty_value_is_refused_by_the_input(field: str) -> None:
    """Fails when `document: ""` reaches the handler: read as no filter, it answered every
    row of the namespace, with no admin check, as the document's record."""
    with pytest.raises(pydantic.ValidationError):
        AuditListInput(org=ORG, namespace=NS, **{field: ""})


@pytest.mark.parametrize(
    "fields",
    [
        {"document": DOC},
        {"document_source": "board-calls", "document_day": date(2026, 11, 4)},
    ],
)
async def test_a_writer_cannot_check_a_document(
    fields: dict[str, Any], monkeypatch: pytest.MonkeyPatch, ch: RecordingCH
) -> None:
    """Fails when a check is answered for a caller below namespace admin: it would list
    what was deleted and why to a writer."""
    import server.auth.authz as authz

    async def writer(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(authz, "row_reach", writer)
    with pytest.raises(AuthInsufficientError) as e:
        await handler.handle_audit_list(_check(namespace=NS, **fields))
    assert e.value.code == "AUTH_INSUFFICIENT"
    assert not ch.calls


@pytest.mark.parametrize("verdict", [None, False])
async def test_an_unread_admin_check_is_the_servers_refusal(
    verdict: bool | None, monkeypatch: pytest.MonkeyPatch, ch: RecordingCH
) -> None:
    """Fails when a check refused because the admin grant could not be read counts as
    the caller's error, or when a refusal the grant decided counts as the server's."""
    from server.auth import fail_closed

    async def reach(*_: Any, **__: Any) -> bool | None:
        return verdict

    monkeypatch.setattr(authz, "row_reach", reach)
    request_work.begin()
    with pytest.raises(AuthInsufficientError):
        await handler.handle_audit_list(_check(namespace=NS, document=DOC))
    assert fail_closed.answered_unverified() is (verdict is None)
    assert not ch.calls


async def test_a_day_reads_its_hashes_then_matches_them(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the day read is not bounded on the sorting key's `ts` an hour before the
    day, when it bounds `ts` above, or when its hashes do not reach the page read alone:
    the keyed hash a row of this build holds, and the sha256 a row of an earlier build
    holds, each matched against its own fields, with the keyed hash of that sha256, which
    the answer pairs with it and which takes no other read."""
    rows = [{"k": "a" * 64, "h": ""}, {"k": "", "h": "b" * 64}]
    fake = RecordingCH().on("AS h", rows).on("SELECT ts", [])
    fake.install(monkeypatch, "server.insights.app.audit")
    day = {"document_source": "board-calls", "document_day": date(2026, 11, 4)}
    out = await handler.handle_audit_list(_check(namespace=NS, **day))
    assert out.rows == [] and admin == [(ORG, NS, handler.Role.ADMIN)]
    keyed = sha256_hmac(ORG, NS, "b" * 64)
    assert out.document_sha256_of == {keyed: "b" * 64}
    [read] = fake.statements("'address_hmac') AS k")
    sql = " ".join(read.sql.split())
    assert "ts >= toDateTime64('2026-11-03 23:00:00.000', 3, 'UTC')" in sql
    assert "ts <" not in sql and "ts <=" not in sql
    assert "JSONExtractString(subject, 'source') = {source:String}" in sql
    assert "JSONExtractString(subject, 'address_hmac') AS k" in sql
    assert "JSONExtractString(subject, 'address_sha256') AS h" in sql
    assert ">= toDateTime64('2026-11-04 00:00:00.000', 3, 'UTC')" in sql
    assert "< toDateTime64('2026-11-05 00:00:00.000', 3, 'UTC')" in sql
    assert read.params["types"] == ["knowledge.document.removed", "knowledge.document.deferred"]
    assert (read.params["source"], read.params["lim"]) == ("board-calls", 200)
    [page] = fake.statements("SELECT ts")
    assert (page.params["doc_k"], page.params["doc_h"]) == (sorted(["a" * 64, keyed]), ["b" * 64])
    assert page.params["doc_u"] == []
    assert len(fake.calls) == 2


async def test_a_day_with_no_document_reads_no_page(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an empty day skips the scope gate: a restricted namespace's read then
    leaves no `namespace.restricted_access` row."""
    import server.identity.app.restricted_access as restricted

    noted: list[dict[str, Any]] = []

    async def note(_auth: Any, **at: Any) -> None:
        noted.append(at)

    monkeypatch.setattr(restricted, "note_restricted_access", note)
    # The scope gate over the fixture's role check: it notes the namespace it admits the
    # caller on, and the transport writes the row once the handler has answered.
    monkeypatch.setattr(authz, "row_in_scope", _ROW_IN_SCOPE)
    fake = RecordingCH().on("AS h", []).install(monkeypatch, "server.insights.app.audit")
    day = {"document_source": "board-calls", "document_day": date(2026, 11, 4)}
    request_work.begin()
    out = await gates.handled(
        OPERATIONS_BY_NAME["audit.list"],
        _ADMIN,
        None,
        _check(namespace=NS, **day),
        transport="http",
    )
    assert out.rows == [] and out.next_cursor is None
    assert out.document_hmacs == [] and out.document_sha256s == []
    assert len(fake.calls) == 1
    assert [(n["op"], n["namespace"]) for n in noted] == [("audit.list", NS)]


async def test_a_source_name_is_matched_as_stored(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the day read compares the name as typed: names are stored lower-case,
    so `Board-Calls` answered that no transcript of the day was deleted."""
    fake = RecordingCH().on("AS h", []).install(monkeypatch, "server.insights.app.audit")
    day = {"document_source": " Board-Calls ", "document_day": date(2026, 11, 4)}
    await handler.handle_audit_list(_check(namespace=NS, **day))
    [read] = fake.statements("AS h")
    assert read.params["source"] == "board-calls"


async def test_a_day_answers_its_cap_in_documents_of_rows_in_both_forms(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a day's check caps the hashes it reads rather than the documents they
    name: a transcript a sha256 row and a keyed row name takes two of the read's places
    and makes one group, so a day past the cap answered fewer groups than the cap and no
    client said it showed only the first ones."""
    monkeypatch.setattr(handler, "MAX_DAY_DOCUMENTS", 2)
    earlier = "c" * 64
    rows = [
        {"k": "", "h": earlier},
        {"k": sha256_hmac(ORG, NS, earlier), "h": ""},
        {"k": "d" * 64, "h": ""},
        {"k": "e" * 64, "h": ""},
    ]
    fake = RecordingCH().on("AS h", rows).on("SELECT ts", [])
    fake.install(monkeypatch, "server.insights.app.audit")
    day = {"document_source": "board-calls", "document_day": date(2026, 11, 4)}
    out = await handler.handle_audit_list(_check(namespace=NS, **day))
    [read] = fake.statements("'address_hmac') AS k")
    assert read.params["lim"] == 4
    kept = out.document_hmacs or []
    assert len(kept) == 2 and set(kept) < {r["k"] or sha256_hmac(ORG, NS, r["h"]) for r in rows}
    pairs = out.document_sha256_of or {}
    assert set(pairs) <= set(kept) and out.document_sha256s == sorted(pairs.values())
    [page] = fake.statements("SELECT ts")
    assert page.params["doc_k"] == kept


async def test_a_cut_day_keeps_its_first_documents_whatever_the_reads_limit_cut(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the documents a day past the cap keeps depend on where the read's limit
    fell: the read takes every sha256 before any keyed hash, so a cap taken by keyed hash
    over what it read keeps a document of this build that sorts first among those read
    over one the limit cut that sorts before it, and the same day answers other
    transcripts as the read's limit moves. The day's documents in the read's order, an
    earlier build's by sha256 and then this build's alone by keyed hash, keep the first
    ones whole whether the read was cut or not."""
    monkeypatch.setattr(handler, "MAX_DAY_DOCUMENTS", 2)
    earlier = ["1" * 64, "2" * 64, "3" * 64]
    keyed = ["0" * 63 + "1", "0" * 63 + "2"]
    whole = [{"k": "", "h": h} for h in earlier] + [{"k": k, "h": ""} for k in keyed]
    day = {"document_source": "board-calls", "document_day": date(2026, 11, 4)}
    answers = []
    for read in (whole[:4], whole):  # cut at the limit of 2 * 2 hashes, and whole
        fake = RecordingCH().on("AS h", read).on("SELECT ts", [])
        fake.install(monkeypatch, "server.insights.app.audit")
        answers.append(await handler.handle_audit_list(_check(namespace=NS, **day)))
    first = {sha256_hmac(ORG, NS, h): h for h in earlier[:2]}
    for out in answers:
        assert out.document_hmacs == sorted(first)
        assert out.document_sha256_of == first and out.document_sha256s == earlier[:2]


async def test_the_answer_names_the_hashes_it_matched(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check does not answer the hashes the rows were matched on: a client
    then cannot tell which list of an exclusion call that excluded one document and let
    another back in names the one checked. The keyed hashes are computed on the server,
    in the namespace checked, from the addresses the value names; the sha256s match the
    rows an earlier build wrote, and each keyed hash is paired with its address's sha256,
    so a client tells one address's rows from another's the value names. A plain read
    answers null."""
    fake = RecordingCH().on("AS h", [{"k": "a" * 64, "h": ""}]).on("SELECT ts", [])
    fake.install(monkeypatch, "server.insights.app.audit")
    checked = await handler.handle_audit_list(_check(namespace=NS, document=DOC))
    addresses = document_addresses(DOC)
    assert checked.document_hmacs == [address_hmac(ORG, NS, a) for a in addresses]
    assert checked.document_sha256s == [address_sha256(a) for a in addresses]
    assert checked.document_sha256_of == {
        address_hmac(ORG, NS, a): address_sha256(a) for a in addresses
    }
    day = {"document_source": "board-calls", "document_day": date(2026, 11, 4)}
    by_day = await handler.handle_audit_list(_check(namespace=NS, **day))
    assert (by_day.document_hmacs, by_day.document_sha256s) == (["a" * 64], [])
    assert by_day.document_sha256_of == {}
    plain = await handler.handle_audit_list(_check(namespace=NS))
    assert plain.model_dump() == {
        "rows": [],
        "next_cursor": None,
        "document_hmacs": None,
        "document_sha256s": None,
        "document_sha256_of": None,
        "documents_withheld": None,
    }


async def test_a_document_matches_every_row_kind_that_names_it(
    admin: list, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row kind that names a document is not matched: the ten event types,
    and the keyed hash in `address_hmac`, `address_hmacs` or `released_hmacs`, the sha256
    an earlier build wrote in `address_sha256`, `address_sha256s` or `released_sha256s`,
    or the address in `source_uri` or `source_uris`."""
    teams: list[str] = []

    async def no_teams(org: str, namespace: str) -> tuple[str, ...]:
        teams.append(namespace)
        return ()

    monkeypatch.setattr(sources, "slack_team_ids", no_teams)
    await handler.handle_audit_list(_check(namespace=NS, document=f"{DOC}?usp=sharing"))
    assert teams == []  # a Drive link reads no team
    [page] = ch.statements("FROM loom.audit_log")
    sql = " ".join(page.sql.split())
    for match in (
        "JSONExtractString(subject, 'address_hmac') IN {doc_k:Array(String)}",
        "hasAny(JSONExtract(subject, 'address_hmacs', 'Array(String)'), {doc_k:Array(String)})",
        "hasAny(JSONExtract(subject, 'released_hmacs', 'Array(String)'), {doc_k:Array(String)})",
        "JSONExtractString(subject, 'address_sha256') IN {doc_h:Array(String)}",
        "hasAny(JSONExtract(subject, 'address_sha256s', 'Array(String)'), {doc_h:Array(String)})",
        "hasAny(JSONExtract(subject, 'released_sha256s', 'Array(String)'), {doc_h:Array(String)})",
        "JSONExtractString(subject, 'source_uri') IN {doc_u:Array(String)}",
        "hasAny(JSONExtract(subject, 'source_uris', 'Array(String)'), {doc_u:Array(String)})",
        "event_type IN {doc_events:Array(String)}",
    ):
        assert match in sql, match
    assert len(page.params["doc_events"]) == 10
    assert {"knowledge.document.rewritten", "erasure.hold_wait.finished"} <= set(
        page.params["doc_events"]
    )
    assert DOC in page.params["doc_u"]
    assert page.params["doc_k"] == [address_hmac(ORG, NS, u) for u in page.params["doc_u"]]
    assert page.params["doc_h"] == [address_sha256(u) for u in page.params["doc_u"]]


async def test_a_permalink_matches_through_the_namespace_s_team_ids(
    admin: list, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the team ids are read more than once, or do not reach the candidates:
    a Slack link then matches none of a thread's removal rows."""
    reads: list[str] = []

    async def team(org: str, namespace: str) -> tuple[str, ...]:
        reads.append(namespace)
        return (TEAM,)

    monkeypatch.setattr(sources, "slack_team_ids", team)
    await handler.handle_audit_list(_check(namespace=NS, document=PERMALINK))
    assert reads == [NS]
    [page] = ch.statements("FROM loom.audit_log")
    thread = f"slack://{TEAM}/{CHANNEL}/1701234567.123456"
    day = f"slack://{TEAM}/{CHANNEL}/day/2023-11-29"
    assert {address_sha256(thread), address_sha256(day)} <= set(page.params["doc_h"])
    assert {address_hmac(ORG, NS, thread), address_hmac(ORG, NS, day)} <= set(page.params["doc_k"])


async def test_team_ids_come_from_the_row_and_the_sync_state_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a leg reads only one place (an older build's rewrite empties the row's
    config and keeps the sync state's copy), names a kind (a Slack row written for an
    older build has `kind` empty), or reads the governance and exclusion rows."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)
    fake = RecordingCH().on("team_id", [{"team_id": TEAM}])
    assert await sources_store.slack_team_ids(ORG, NS, ch=fake) == (TEAM,)
    [read] = fake.calls
    sql = " ".join(read.sql.split())
    assert "JSONExtractString(config_json, 'team_id')" in sql
    assert "FROM loom.knowledge_sources FINAL" in sql
    assert "JSONExtractString(detail, 'slack_config', 'team_id')" in sql
    assert "FROM loom.code_index_state FINAL" in sql
    assert sql.count("org = {org:String} AND namespace = {ns:String}") == 2
    assert "startsWith(state_key, {p:String})" in sql and read.params["p"] == "knowledge_source:"
    assert "kind" not in sql.replace("source_kind", "")
    assert read.params["lim"] == 20


async def test_in_postgres_mode_the_source_rows_and_sync_state_copies_are_read_from_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source rows are the Postgres registry's, every one active or removed:
    ClickHouse's registry table is not written in that mode."""
    from server.core import pg, pg_cursors
    from server.knowledge.store import pg_sources

    monkeypatch.setattr(pg, "enabled", lambda: True)

    async def done(record: str) -> None:
        return None

    async def configs(org: str, namespace: str) -> list[str]:
        assert (org, namespace) == (ORG, NS)
        return [f'{{"team_id": "{TEAM}"}}', "{}", "not json"]

    async def details(consumer: str, org: str, namespace: str) -> list[str]:
        assert (consumer, org, namespace) == ("knowledge_source", ORG, NS)
        return ['{"slack_config": {"team_id": "T0999WXYZ"}}', "{}", "not json"]

    monkeypatch.setattr(pg_cursors, "require_done", done)
    monkeypatch.setattr(pg_sources, "configs", configs)
    monkeypatch.setattr(pg_cursors, "details", details)
    fake = RecordingCH()
    assert await sources_store.slack_team_ids(ORG, NS, ch=fake) == (TEAM, "T0999WXYZ")
    assert fake.calls == []


def test_the_store_matches_the_ten_event_types() -> None:
    assert audit_store.DOCUMENT_EVENTS == (
        "knowledge.delete",
        "knowledge.bulk_delete",
        "knowledge.move",
        "knowledge.restore",
        "knowledge.source.exclude",
        "knowledge.document.removed",
        "knowledge.document.deferred",
        "knowledge.document.purged",
        "knowledge.document.rewritten",
        "erasure.hold_wait.finished",
    )
