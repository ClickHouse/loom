"""`credentials.list` over fake row sources: each caller is listed what its view holds and
nothing else, a hidden row never shortens a page or names a cursor, a page walk visits the
rows one listing returns, no sealed value or head reaches the answer, and a value's root is
told only for a row shown."""

from __future__ import annotations

import base64
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import fail_closed
from server.auth.consent import Consent
from server.core import admission, ch_params, pg, request_work
from server.core.admission import PayloadTooLargeError
from server.core.cell import ORG_MAX_BYTES
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.naming import NAMESPACE_MAX_LEN
from server.core.sealed_columns import STORED, SealedColumn
from server.core.secrets_at_rest import Root
from server.identity.api.models_credentials import CredentialEntry, CredentialsListInput
from server.identity.app import credentials as handler
from server.identity.domain.credentials import Cursor, encode_cursor
from server.identity.store import credentials as store
from server.knowledge.app.source_credentials import Connection, Profile, SourceReferences, SourceUse
from server.settings import settings

NOW = datetime(2026, 3, 1, tzinfo=UTC)
HEADS = {"old": NOW - timedelta(days=40), "new": NOW - timedelta(days=2)}


def _sealed(age: str) -> str:
    raw = b"\x80" + int(HEADS[age].timestamp()).to_bytes(8, "big") + b"\x01" * 40
    return base64.urlsafe_b64encode(raw).decode()


def _entry(table: str, column: str) -> SealedColumn:
    return next(e for e in STORED if (e.table, e.column) == (table, column))


SOURCE = _entry("loom.knowledge_sources", "credential_enc")
ACCOUNT = _entry("loom.connected_accounts", "credential_enc")
TRACKER = _entry("loom.qa_sources", "password_enc")
SIGNING = _entry("loom.signing_keys", "sealed_key")
REPOSITORY = _entry("loom.code_repos", "github_token_enc")
LIVE = _entry("loom.live_sources", "credential_enc")
# The entries of the store authority in force, which the `world` fixture replaces.
SOURCES = store.sources


def _raw(key: tuple[str, ...], **over: Any) -> dict[str, Any]:
    base = {
        "key": key,
        "org": key[0],
        "namespace": "",
        "name": "",
        "owner": "",
        "age_from": None,
        "verified_from": None,
        "scope": "",
        "uses_from": "",
        "serving": True,
        "head": _sealed("old")[:12],
        "sealed": _sealed("old"),
    }
    return base | over


ROWS: dict[SealedColumn, list[dict[str, Any]]] = {
    SOURCE: [
        _raw(("acme", "n", "drive"), namespace="n", name="drive", owner="ana", scope="gdrive"),
        _raw(
            ("acme", "r", "secret-docs"),
            namespace="r",
            name="secret-docs",
            owner="ro",
            scope="notion",
        ),
    ],
    ACCOUNT: [
        _raw(
            ("acme", "quinn", "notion"),
            owner="quinn",
            uses_from="conn-q",
            age_from=NOW - timedelta(days=40),
            scope=["read"],
            head=_sealed("new")[:12],
            sealed=_sealed("new"),
        ),
        _raw(("acme", "unused", "notion"), owner="unused", uses_from="conn-u"),
    ],
    TRACKER: [_raw(("acme", "issues"), name="issues", owner="ana", scope="tracker_db")],
    SIGNING: [_raw(("k1",), org="")],
}


def _consent(person: str, consent_id: str, *namespaces: str) -> Consent:
    roles = tuple((ns, "viewer") for ns in namespaces)
    granted = NOW - timedelta(days=1)
    return Consent("acme", "b", person, consent_id, roles, granted, NOW + timedelta(days=9), False)


# Bot b's consents: one on n, one on r alone and one on both.
CONSENTS = [_consent("ana", "c9", "n"), _consent("bo", "c10", "r"), _consent("cy", "c11", "n", "r")]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"auth": None, "admin_of": set(), "org_wide": False}
    state["hidden"] = {"r"}

    async def entry_page(
        source: store.Source, *, org: str | None, after: Any, limit: int, **kw: Any
    ) -> list[dict[str, Any]]:
        state["named"][source.entry] = list(kw.get("named", ()))
        state["limits"].append(limit)
        rows = [dict(r) for r in ROWS.get(source.entry, []) if org is None or r["org"] in (org, "")]
        if source.entry.owner_scope != "deployment" and org is not None:
            rows = [r for r in rows if r["org"] == org]
        rows = [r for r in rows if after is None or r["key"] > tuple(after)]
        return rows[:limit]

    async def references(
        org: str | None, *, named: frozenset[tuple[str, str]] | None = None
    ) -> SourceReferences:
        state["refs_named"].append(named)
        n_use = SourceUse("acme", "n", "notes", "notion", "connected", NOW - timedelta(hours=1))
        r_use = SourceUse("acme", "r", "plans", "notion", "connected", NOW - timedelta(minutes=5))
        p_use = SourceUse("acme", "r", "wiki", "mcp", "worker", None)
        return SourceReferences(
            profiles={("acme", "r", "wiki"): Profile("sync@example.com", "ab" * 32)},
            connections=[
                Connection("acme", "n", "c-1", "w-1", 2, "quinn", (n_use,)),
                # An operator's record, named only by r's source.
                Connection("acme", "r", "c-2", "w-2", 1, "", (p_use,)),
            ],
            uses_by_connection={("acme", "conn-q"): (n_use, r_use)},
            uses_by_source={
                ("acme", "n", "drive"): SourceUse("acme", "n", "drive", "gdrive", "shared", NOW),
                ("acme", "r", "wiki"): p_use,
            },
        )

    async def bots() -> list[dict[str, Any]]:
        state["bots_read"] = True
        return [
            {
                "name": "b",
                "org": "acme",
                "active": 1,
                "ns_roles": [("r", "writer"), ("n", "viewer")],
            }
        ]

    async def listing(
        org: str, *, persons: Any, view: Any, after: tuple[str, str, str], limit: int, **_: Any
    ) -> tuple[list[Consent], bool]:
        """The consent store's read: a view keeps the consents on a namespace it admits."""
        state["consent_views"].append(view)
        found = [
            c
            for c in CONSENTS
            if c.org == org
            and (view is None or any(ns not in view.hidden for ns in c.namespaces))
            and (c.bot, c.person, c.consent_id) > after
        ]
        return found[:limit], len(found) > limit

    async def live_orgs() -> list[str]:
        return ["acme"]

    async def facts(org: str | None, names: Any = None) -> list[Any]:
        return [
            handler.tracker_sources.CredentialFacts(
                org="acme",
                name="issues",
                origin="registry",
                namespaces=("tracker-n", "tracker-r"),
                mode="views",
                feed=None,
                feed_read=True,
            )
        ]

    async def org_wide_view(auth: Any, org: str, **_: Any) -> Any:
        if state["untold"] == "none":
            return None
        if state["untold"] == "cut":
            fail_closed.note_unreadable()  # `sharing.readable` failed: no shared collection
        return SimpleNamespace(hidden=frozenset(state["hidden"]), readable=frozenset())

    async def row_in_scope(org: str, ns: str, role: Any, **_: Any) -> bool:
        state["asked"].append(ns)
        return ns in state["admin_of"]

    def sealed_root(purpose: str, enc: str, keys: Any = None) -> str:
        state["roots"].append(enc)
        return "sealing"

    def root_keys(purpose: str) -> tuple[()]:
        state["keys"].append(purpose)
        return ()

    state.update(
        untold="",
        unverified=0,
        asked=[],
        named={},
        limits=[],
        refs_named=[],
        bots_read=False,
        consent_views=[],
        roots=[],
        keys=[],
        monkeypatch=monkeypatch,
    )
    sources = [store.Source(e, False) for e in STORED if e in ROWS]
    monkeypatch.setattr(handler.store, "sources", lambda: sources)
    monkeypatch.setattr(handler.store, "entry_page", entry_page)
    monkeypatch.setattr(handler.consent, "listing", listing)
    monkeypatch.setattr(handler.consent, "live_orgs", live_orgs)
    monkeypatch.setattr(handler.source_credentials, "references", references)
    monkeypatch.setattr(handler.machines, "listed", bots)
    monkeypatch.setattr(handler.tracker_sources, "credential_facts", facts)
    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(
        fail_closed,
        "note_answered_unverified",
        lambda: state.update(unverified=state["unverified"] + 1),
    )
    monkeypatch.setattr(handler.org_view, "org_wide_view", org_wide_view)
    monkeypatch.setattr(handler.org_view, "admits_org_wide", lambda ns, v: ns not in v.hidden)
    monkeypatch.setattr(handler.authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(handler.authz, "org_reach", lambda auth, org: state["org_wide"])
    monkeypatch.setattr(handler, "current_auth", lambda: state["auth"])
    monkeypatch.setattr(handler, "caller_org", lambda auth: "acme")
    monkeypatch.setattr(handler, "utc_now", lambda: NOW)
    monkeypatch.setattr(handler, "sealed_root", sealed_root)
    monkeypatch.setattr(handler, "root_keys", root_keys)
    monkeypatch.setattr(settings, "credential_max_age_days", 30)
    return state


def _as(world: dict[str, Any], who: str) -> None:
    world["auth"] = SimpleNamespace(org="acme", subject=f"{who}@example.com")
    # platform_admin is an operations role: no org-wide view of any org.
    world["org_wide"] = who == "org_admin"


async def _list(*, platform: bool = False, **kw: Any) -> Any:
    """The op's answer; with `platform`, as `/v1/admin/credentials.list` asks it."""
    return await handler.handle_credentials_list(CredentialsListInput(**kw), platform=platform)


def _kinds(out: Any) -> list[tuple[str, str]]:
    return [(c.kind, c.owner or (c.holder.name if c.holder else "")) for c in out.credentials]


def _links(out: Any) -> list[tuple[str, str]]:
    """Each read-service connection listed: its collection and connection."""
    rows = [c for c in out.credentials if c.kind == "read_service_connection"]
    assert all(c.owner_scope == "namespace" and c.reference for c in rows)
    return [(c.namespace, c.reference.connection_id) for c in rows]


def _delegations(out: Any) -> dict[str, list[str]]:
    """Each delegation listed: its person and the namespaces of its uses."""
    return {
        c.owner: [u.namespace for u in c.uses] for c in out.credentials if c.kind == "delegation"
    }


async def test_an_org_admin_sees_the_orgs_rows_cut_to_its_view(world: dict[str, Any]) -> None:
    _as(world, "org_admin")
    out = await _list()
    kinds = _kinds(out)
    assert ("source", "ana") in kinds and ("source", "ro") not in kinds  # r is hidden from it
    assert ("signing_key", "") not in kinds  # the deployment's, for scope=deployment alone
    quinn = next(c for c in out.credentials if c.owner == "quinn")
    assert [(u.namespace, u.name) for u in quinn.uses] == [("n", "notes")]
    assert quinn.uses_total == 1 and quinn.overdue and quinn.age_days == 40  # by connected_at
    bot = next(c for c in out.credentials if c.kind == "bot_key")
    assert [(u.namespace, u.role) for u in bot.uses] == [("n", "viewer")]
    tracker = next(c for c in out.credentials if c.kind == "tracker_source")
    assert [u.namespace for u in tracker.uses] == ["tracker-n", "tracker-r"]
    assert tracker.feed is not None and tracker.feed.last_run == "no feed run recorded"
    # The sync-worker profile serves only r's source.
    assert not any(c.reference and c.reference.worker_subject for c in out.credentials)
    # A read-service connection belongs to its collection: r's is hidden from it.
    assert _links(out) == [("n", "c-1")]
    # A consent reaches it through the namespaces its view holds: bo's names r alone.
    assert _delegations(out) == {"ana": ["n"], "cy": ["n"]}
    assert out.uses_note == handler.USES_NOTE and out.max_age_days == 30
    text = out.model_dump_json()
    for raw in (r for rows in ROWS.values() for r in rows):
        assert raw["sealed"] not in text and raw["head"] not in text


async def test_a_namespace_admin_sees_its_namespaces_rows_and_no_bot_key(
    world: dict[str, Any],
) -> None:
    _as(world, "writer")
    world["admin_of"] = {"r"}
    out = await _list()
    kinds = _kinds(out)
    assert ("source", "ro") in kinds and ("source", "ana") not in kinds
    assert all(c.kind != "bot_key" for c in out.credentials)
    assert not world["bots_read"]  # never shown one, so the bot registry is not read
    assert all(c.owner != "unused" for c in out.credentials)
    quinn = next(c for c in out.credentials if c.owner == "quinn")
    assert [(u.namespace, u.name) for u in quinn.uses] == [("r", "plans")]
    assert quinn.scope == []  # the account's scopes are the org's
    assert _links(out) == [("r", "c-2")]
    assert _delegations(out) == {"bo": ["r"], "cy": ["r"]}
    assert world["consent_views"] == [None]  # every consent, cut to its namespaces
    profile = next(c for c in out.credentials if c.reference and c.reference.worker_subject)
    assert profile.held_by == "operator_secret_store" and profile.age_days is None
    assert len(world["asked"]) == len(set(world["asked"]))  # each namespace asked once


async def test_the_deployment_list_reads_the_deployments_own_rows_alone(
    world: dict[str, Any],
) -> None:
    """Fails when the platform admin's route reads an org's rows, which it is shown none of:
    every org's sources, bots and consents, and a view asked of each namespace they name."""
    _as(world, "platform")
    deployment = await _list(scope="deployment", platform=True)
    assert _kinds(deployment) == [("signing_key", "")]
    assert list(world["named"]) == [SIGNING]
    assert not world["bots_read"] and world["refs_named"] == []
    assert world["consent_views"] == [] and world["asked"] == []


def test_the_root_field_lists_the_roots_a_stored_value_is_told_under() -> None:
    """Fails when the wire model lists a root `sealed_root` never tells, or lacks one it
    tells, or when either changes a value a client matches on."""
    listed, _ = get_args(CredentialEntry.model_fields["root"].annotation)
    told = {"sealing", "sealing_previous", "none"}
    assert set(get_args(listed)) == set(get_args(Root)) == told


@pytest.mark.parametrize(
    ("opens", "state", "root"),
    [
        ("none", "unavailable", None),
        ("none", "ready", "none"),
        ("sealing_previous", "unavailable", "sealing_previous"),
    ],
)
async def test_a_value_no_held_root_opens_while_the_key_manager_is_down_has_no_root(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    opens: str,
    state: str,
    root: str | None,
) -> None:
    """While the key manager has not unwrapped the sealing root, a value no other root opens
    may be under it: it is listed with no root, never as one that does not open, which would
    ask an admin to enter it again during an outage."""
    _as(world, "org_admin")
    monkeypatch.setattr(handler, "sealed_root", lambda purpose, enc, keys=None: opens)
    monkeypatch.setattr(handler, "sealing_state", lambda: state)
    out = await _list()
    sealed = [
        c for c in out.credentials if c.kind in ("source", "tracker_source") and c.held_by == "loom"
    ]
    assert {c.kind for c in sealed} == {"source", "tracker_source"}
    assert {c.root for c in sealed} == {root}
    deployment = await _list(scope="deployment", platform=True)
    (signing,) = [c for c in deployment.credentials if c.kind == "signing_key"]
    assert signing.root == root


@pytest.mark.parametrize("who", ["org_admin", "platform"])
async def test_the_op_lists_neither_the_deployment_nor_another_org(
    world: dict[str, Any], who: str
) -> None:
    """The deployment's rows are listed by the admin route alone, so a platform admin's op
    call is refused as an org admin's is."""
    _as(world, who)
    with pytest.raises(AuthInsufficientError, match="/v1/admin/credentials.list"):
        await _list(scope="deployment")
    with pytest.raises(AuthInsufficientError):
        await _list(org="globex")


@pytest.mark.parametrize("untold", ["none", "cut"])
async def test_an_untold_view_lists_no_namespace_row_and_no_use(
    world: dict[str, Any], untold: str
) -> None:
    """Fails when a view a failed read cut (`cut`) is listed as whole rather than as one
    that cannot be told (`none`): a namespace it leaves out was not read as out of view.
    The cut answer counts as the server's; a view of None is marked where its read failed,
    which this fake skips."""
    _as(world, "org_admin")
    world["untold"] = untold
    out = await _list()
    assert all(c.owner_scope != "namespace" for c in out.credentials)
    assert all(c.uses == [] and c.scope == [] for c in out.credentials)
    # No delegation: none is read while the view cannot be told.
    assert all(c.kind != "delegation" for c in out.credentials)
    assert world["consent_views"] == []
    assert world["unverified"] == (1 if untold == "cut" else 0)


async def test_a_failure_noted_earlier_in_the_request_does_not_cut_the_view(
    world: dict[str, Any],
) -> None:
    """Fails when a failure another check noted before the view was read is taken as the
    view's own: the org admin would be listed as if its view could not be told."""
    _as(world, "org_admin")
    whole = [c.credential_id for c in (await _list()).credentials]
    fail_closed.note_unreadable()  # another check's read, earlier in the request
    noted = await _list()
    assert [c.credential_id for c in noted.credentials] == whole
    assert any(c.owner_scope == "namespace" for c in noted.credentials)
    assert fail_closed.unreadable() and world["unverified"] == 0


async def test_a_page_walk_visits_the_rows_one_listing_returns(world: dict[str, Any]) -> None:
    _as(world, "writer")
    world["admin_of"] = {"n"}
    whole = [c.credential_id for c in (await _list()).credentials]
    walked: list[str] = []
    cursor = None
    while True:
        page = await _list(limit=1, cursor=cursor)
        walked += [c.credential_id for c in page.credentials]
        cursor = page.next_cursor
        if cursor is None:
            break
    assert walked == whole and len(whole) >= 3


async def test_overdue_only_keeps_the_rows_past_the_limit(world: dict[str, Any]) -> None:
    _as(world, "org_admin")
    out = await _list(overdue_only=True)
    assert out.credentials and all(c.overdue for c in out.credentials)


async def test_a_registry_statement_reads_a_registry_page_however_small_the_page(
    world: dict[str, Any],
) -> None:
    """Fails when an entry is read `limit + 1` rows a statement: a call that keeps few of the
    rows it reads would issue a statement for each page's worth it passes over."""
    _as(world, "org_admin")
    out = await _list(limit=1, overdue_only=True)
    assert out.next_cursor is not None
    assert world["limits"] and set(world["limits"]) == {handler._REGISTRY_PAGE}


SOURCE_NAME = "loom.knowledge_sources.credential_enc"


async def test_a_cursor_of_another_list_is_refused(world: dict[str, Any]) -> None:
    _as(world, "org_admin")
    key = ("acme", "n", "x")
    with pytest.raises(ValidationError, match="another list"):
        await _list(cursor=encode_cursor(Cursor(SOURCE_NAME, key, "org", "globex")))
    with pytest.raises(ValidationError, match="another list"):
        await _list(cursor=encode_cursor(Cursor(SOURCE_NAME, key, "deployment", "acme")))
    # A row source this build does not read, as a newer build's entry.
    with pytest.raises(ValidationError, match="another list"):
        await _list(cursor=encode_cursor(Cursor("loom.t.c", key, "org", "acme")))
    with pytest.raises(ValidationError):
        await _list(cursor="garbage")


@pytest.mark.parametrize(
    ("source", "key"),
    [
        (SOURCE_NAME, ("acme",)),
        (SOURCE_NAME, ("acme", "n", "x", "y")),
        (SOURCE_NAME, ()),
        ("delegation", ("acme", "b", "ana")),
    ],
)
async def test_a_cursor_whose_key_is_not_its_row_sources_is_refused(
    world: dict[str, Any], source: str, key: tuple[str, ...]
) -> None:
    """A key of another length would leave a bound of the next statement unset: 422."""
    _as(world, "org_admin")
    with pytest.raises(ValidationError, match="not a credentials.list cursor"):
        await _list(cursor=encode_cursor(Cursor(source, key, "org", "acme")))


async def test_a_cursor_names_its_row_source_and_resumes_there(world: dict[str, Any]) -> None:
    """The next page resumes by the row source's name, so a registry with another entry
    ahead of it resumes at the same rows."""
    _as(world, "org_admin")
    first = await _list(limit=1)
    assert first.next_cursor is not None
    cursor = handler.rules.decode_cursor(handler.rules.cursor_json(first.next_cursor))
    assert cursor.source == SOURCE_NAME and cursor.key == ("acme", "n", "drive")
    ahead = store.Source(next(e for e in STORED if e.kind == "repository"), False)
    sources = [ahead, *handler.store.sources()]
    world["monkeypatch"].setattr(handler.store, "sources", lambda: sources)
    nxt = await _list(limit=1, cursor=first.next_cursor)
    assert [c.owner for c in nxt.credentials] == ["quinn"]


async def test_a_cursor_nested_past_the_parsers_limit_is_no_cursor(
    world: dict[str, Any],
) -> None:
    """JSON nested past the recursion limit is refused as no cursor, never a server fault."""
    _as(world, "org_admin")
    nested = base64.urlsafe_b64encode(b"[" * 100_000).decode()
    with pytest.raises(ValidationError, match="cursor is not a credentials.list cursor"):
        await _list(cursor=nested)


async def test_a_cursors_json_is_reserved_beside_the_body_before_it_is_parsed(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body's reservation counts no value inside the cursor's base64, so the cursor's
    JSON is reserved on top of it first: a pool that cannot hold both refuses with 413, and
    nothing parses the cursor."""
    _as(world, "org_admin")
    body = b"[" + b"[]," * 10_000 + b"[]]"
    held = SimpleNamespace(nested=False, reserved=1_000, asked=[])

    def reserve(total: int) -> None:
        held.asked.append(total)
        raise PayloadTooLargeError(total, 0)

    held.reserve = reserve
    parsed: list[bytes] = []
    monkeypatch.setattr(admission, "current", lambda: held)
    monkeypatch.setattr(handler.rules, "decode_cursor", parsed.append)
    with pytest.raises(PayloadTooLargeError):
        await _list(cursor=base64.urlsafe_b64encode(body).decode())
    assert held.asked == [1_000 + admission.json_reservation(body)] and parsed == []


@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("element", ["a\x00b", "a\ud800b"], ids=["nul", "lone-surrogate"])
def test_a_key_postgres_cannot_hold_is_no_cursor(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, element: str
) -> None:
    """Postgres refuses an argument holding a NUL or a lone surrogate, and no stored key
    holds one: a cursor of a registry entry read there is refused with 422. On ClickHouse
    the cursor is taken; its statement refuses a lone surrogate with 422 itself
    (`ch.driver_params`)."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    sources = handler._row_sources()
    repository = "loom.code_repos.github_token_enc"
    at = next(i for i, s in enumerate(sources) if s.name == repository)
    sent_key = Cursor(repository, ("acme", element), "org", "acme")
    sent = CredentialsListInput.model_validate({"cursor": encode_cursor(sent_key)})
    if postgres:
        with pytest.raises(ValidationError, match="cursor is not a credentials.list cursor"):
            handler._cursor(sent, "acme", sources)
    else:
        assert handler._cursor(sent, "acme", sources) == (at, sent_key)


# An org and a namespace at their longest and a name no rule bounds, longer than one
# ClickHouse parameter carries, each in the characters `json.dumps` escapes most: an org of
# ORG_MAX_BYTES control characters (one UTF-8 byte, six JSON bytes each) and namespaces and
# names of characters past the BMP (four UTF-8 bytes, twelve JSON bytes each).
_LONGEST_ORG = "\x01" * ORG_MAX_BYTES
_LONGEST_NAMESPACE = "\U0001f5dd" * NAMESPACE_MAX_LEN
_LONG_NAME = "\U0001f5dd" * (ch_params.FIELD_BYTES // 4 + 1)
# The key columns of the row sources read whole, as a registry entry names its own.
_KEY_COLUMNS = {
    handler.PROFILES.name: ("org", "namespace", "name"),
    handler.CONNECTIONS.name: ("org", "namespace", "connection_id"),
    handler.BOTS.name: ("org", "name"),
    handler.DELEGATIONS.name: ("org", "bot", "person", "consent_id"),
    handler.TRACKERS.name: ("org", "name"),
}


@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("scope", ["org", "deployment"])
def test_a_cursor_past_every_bounded_name_is_taken_back(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, scope: str
) -> None:
    """A cursor holds its row's key whole: with an org and a namespace at their longest and
    a subject or name longer than both, the input takes each row source's cursor and it
    resumes at that row source."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    sources = handler._row_sources()
    for at, source in enumerate(sources):
        columns = source.registry.entry.key if source.registry else _KEY_COLUMNS[source.name]
        key = tuple(
            {"org": _LONGEST_ORG, "namespace": _LONGEST_NAMESPACE}.get(c, _LONG_NAME)
            for c in columns
        )
        written = Cursor(source.name, key, scope, _LONGEST_ORG)
        sent = CredentialsListInput.model_validate(
            {"scope": scope, "cursor": encode_cursor(written)}
        )
        assert handler._cursor(sent, _LONGEST_ORG, sources) == (at, written), source.name


async def test_holders_keep_the_rows_that_name_them_in_view(world: dict[str, Any]) -> None:
    _as(world, "writer")
    world["admin_of"] = {"n"}
    out = await _list(holders=[{"kind": "source", "namespace": "n", "name": "drive"}])
    assert [c.holder.name for c in out.credentials if c.holder] == ["drive"]
    # A row that names none of the holders is passed over before its view is asked.
    assert world["asked"] == ["n"]
    # A holder named only by a use outside the view finds nothing.
    hidden = await _list(holders=[{"kind": "source", "namespace": "r", "name": "plans"}])
    assert hidden.credentials == []


async def test_a_holders_call_reads_the_named_holders_rows_alone(world: dict[str, Any]) -> None:
    """Fails when a section's call reads every row of an entry, or a row source that names
    no holder, or every source's uses when no row it reads lists them."""
    _as(world, "writer")
    world["admin_of"] = {"n"}
    drive = {"kind": "source", "namespace": "n", "name": "drive"}
    out = await _list(holders=[drive], kinds=["source", "push_source"])
    assert [c.holder.name for c in out.credentials if c.holder] == ["drive"]
    assert world["named"] == {SOURCE: [("n", "drive")]}
    assert world["refs_named"] == [frozenset({("n", "drive")})]
    assert not world["bots_read"]
    # Every kind: the connected accounts, which list each source that uses them, need
    # every source's uses; no deployment value, bot key or delegation is read.
    world["named"], world["refs_named"] = {}, []
    await _list(holders=[drive])
    assert world["named"] == {SOURCE: [("n", "drive")], ACCOUNT: []}
    assert world["refs_named"] == [None]
    # A tracker source by its name alone.
    world["named"] = {}
    await _list(holders=[{"kind": "tracker_source", "name": "issues"}])
    assert world["named"] == {TRACKER: [("", "issues")]}


async def test_a_holder_postgres_cannot_hold_is_refused_by_its_field(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a holder's name holding a NUL reaches a Postgres statement, which refuses
    it with a 500, or is left out of its names, which then reads every row: under the
    Postgres authority a holder whose rows Postgres holds is refused with 422 by its field,
    before any statement."""
    _as(world, "org_admin")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(handler.store, "sources", SOURCES)
    with pytest.raises(ValidationError) as bad:
        await _list(holders=[{"kind": "repository", "name": "a\x00b"}])
    assert bad.value.extra["field"] == "holders[0].name" and world["named"] == {}
    with pytest.raises(ValidationError) as bad:
        await _list(
            holders=[
                {"kind": "repository", "name": "loom"},
                {"kind": "source", "namespace": "a\x00b", "name": "drive"},
            ]
        )
    assert bad.value.extra["field"] == "holders[1].namespace" and world["named"] == {}


@pytest.mark.parametrize("scope", ["org", "deployment"])
async def test_an_org_postgres_cannot_hold_is_refused_by_its_field(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """Under the Postgres authority a platform admin's call naming an org that holds a NUL,
    which no Postgres row can hold, is refused with 422 by its field before any statement,
    in either scope."""
    _as(world, "platform")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(handler.store, "sources", SOURCES)
    with pytest.raises(ValidationError) as bad:
        await _list(org="a\x00b", scope=scope, platform=True)
    assert bad.value.extra["field"] == "org" and world["limits"] == []


@pytest.mark.parametrize("field", ["namespace", "name"])
def test_a_holder_utf8_cannot_encode_is_refused_by_the_model(field: str) -> None:
    """A lone surrogate never reaches a statement: the holder's bounded fields refuse it."""
    holder = {"kind": "source", "namespace": "n", "name": "drive", field: "a\ud800b"}
    with pytest.raises(PydanticValidationError) as bad:
        CredentialsListInput.model_validate({"holders": [holder]})
    [error] = bad.value.errors()
    assert error["loc"] == ("holders", 0, field) and error["type"] == "string_unicode"


async def test_a_name_read_on_clickhouse_reaches_its_statement(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A NUL is a string ClickHouse compares: an org, under the ClickHouse authority, and a
    holder read there, under either, are not refused."""
    _as(world, "platform")
    monkeypatch.setattr(handler.store, "sources", SOURCES)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    await _list(org="a\x00b", platform=True)
    assert world["limits"] != []
    _as(world, "org_admin")
    world["named"] = {}
    await _list(holders=[{"kind": "repository", "name": "a\x00b"}])
    assert world["named"] == {REPOSITORY: [("", "a\x00b")]}
    # Under the Postgres authority, a live registration is still read on ClickHouse.
    monkeypatch.setattr(pg, "enabled", lambda: True)
    world["named"] = {}
    await _list(holders=[{"kind": "registration", "namespace": "n", "name": "a\x00b"}])
    assert world["named"] == {LIVE: [("n", "a\x00b")]}


async def test_an_org_admins_consents_are_read_with_its_view(world: dict[str, Any]) -> None:
    """Fails when the consent store is read without the org admin's view, as
    `delegation.list` reads it."""
    _as(world, "org_admin")
    await _list(kinds=["delegation"])
    [view] = world["consent_views"]
    assert view is not None and view.hidden == frozenset({"r"})


async def test_a_values_root_is_told_for_a_row_shown_alone(world: dict[str, Any]) -> None:
    """Fails when a root is told for a row the view, a holders filter or overdue_only leaves
    out, or for the row past a full page, or when a purpose's keys are derived more than
    once in a call."""
    _as(world, "writer")
    world["admin_of"] = {"n"}
    out = await _list()
    shown = [c for c in out.credentials if c.root is not None]
    assert shown and len(world["roots"]) == len(shown)
    assert len(world["keys"]) == len(set(world["keys"]))
    world["roots"].clear()
    await _list(holders=[{"kind": "source", "namespace": "n", "name": "drive"}])
    assert len(world["roots"]) == 1
    _as(world, "org_admin")
    world["roots"].clear()
    overdue = await _list(overdue_only=True)
    assert len(world["roots"]) == sum(c.root is not None for c in overdue.credentials)
    # A full page: the next sealed row decides the cursor alone.
    world["roots"].clear()
    full = await _list(limit=1)
    assert full.next_cursor is not None and full.credentials[0].root is not None
    assert len(world["roots"]) == 1
