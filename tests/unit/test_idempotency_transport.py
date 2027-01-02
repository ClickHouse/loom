"""One idempotency decision for both transports (`gates.idempotency_check`):
the key is scoped to the verified caller, the end user its token is pinned to
included, or for an anonymous call to the authorized org; the validated input is
hashed; a read-only op, one that keeps no replay (`replays`), a call its op keeps no
answer of (`keeps_answer`: a dry run, a call that names a disclosure) or a call without
a key never reads the cache, and a keyed write of any other op does."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

import server.core.idempotency as idempotency
from server.auth import reach
from server.auth.jwt import AuthInfo
from server.core.errors import BackendUnavailableError
from server.core.read_envelope import AudienceInput
from server.knowledge.app import source_publication
from server.operations.base import Operation, Role, no_dry_run
from server.transport import gates
from tests.unit.nesting_transports import IDENT, probe, wire


class _In(BaseModel):
    text: str = ""
    run_id: str = ""


class _Out(BaseModel):
    ok: bool = True


async def _handler(inp: Any) -> _Out:
    return _Out()


def _op(
    idempotent: bool = True,
    replays: bool = True,
    role: Role = Role.WRITER,
    name: str = "memory.test_idem_probe",
) -> Operation:
    return Operation(
        name=name,
        input_model=_In,
        output_model=_Out,
        handler=_handler,
        idempotent=idempotent,
        required_role=role,
        replays=replays,
    )


TARGET = gates.Target(org="acme", namespace="n", named_namespace="n", register_namespace="n")


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        seen.append((key, body_hash))
        return idempotency.CacheResult(hit=None, conflict=False)

    monkeypatch.setattr(idempotency, "check", _check)
    return seen


def _decide(op: Operation, auth: AuthInfo | None, key: str, inp: _In, **kw: Any) -> gates.Replay:
    return asyncio.run(gates.idempotency_check(op, auth, TARGET, key, inp, transport="http", **kw))


def test_no_key_a_read_or_a_no_replay_op_reads_nothing(reads: list[Any]) -> None:
    read = _op(role=Role.VIEWER)
    assert read.read_only
    assert _decide(_op(), None, "", _In()) == gates.Replay()
    assert _decide(read, None, "k", _In()) == gates.Replay()
    assert _decide(_op(replays=False), None, "k", _In()) == gates.Replay()
    assert _decide(_op(idempotent=False, replays=False), None, "k", _In()) == gates.Replay()
    assert reads == []


def test_a_keyed_write_that_is_not_idempotent_is_checked(reads: list[Any]) -> None:
    decided = _decide(_op(idempotent=False), None, "k", _In(text="x"))
    assert decided.scope is not None and reads == [(decided.scope.key, decided.body_hash)]


@pytest.mark.parametrize(
    ("name", "bound"),
    [
        ("memory.update", True),
        ("memory.update_by_id", True),
        # It revises rows through the update path, under its own op: no key recorded.
        ("memory.apply_everywhere", False),
        ("x.y", False),
    ],
)
def test_a_miss_binds_the_revision_key_of_a_row_replayed_op_only(
    reads: list[Any], name: str, bound: bool
) -> None:
    async def _go() -> tuple[gates.Replay, tuple[str, str] | None, str]:
        decided = await gates.idempotency_check(
            _op(idempotent=False, name=name), None, TARGET, "k", _In(), transport="http"
        )
        return decided, idempotency.row_key(), idempotency.client_op_id()

    decided, row_key, client_op_id = asyncio.run(_go())
    assert decided.scope is not None and decided.body_hash is not None
    expected = (decided.scope.key, decided.body_hash)
    assert row_key == (expected if bound else None)
    assert client_op_id == (f"{expected[0]}.{expected[1]}" if bound else "")


def test_a_call_after_a_keyed_update_binds_no_revision_key(reads: list[Any]) -> None:
    async def _go() -> str:
        update = _op(idempotent=False, name="memory.update")
        await gates.idempotency_check(update, None, TARGET, "k", _In(), transport="http")
        await gates.idempotency_check(update, None, TARGET, "", _In(), transport="http")
        return idempotency.client_op_id()

    assert asyncio.run(_go()) == ""


def test_a_store_that_cannot_answer_refuses_the_keyed_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import request_work

    async def _down(key: str, body_hash: str) -> idempotency.CacheResult:
        raise idempotency.unanswered()

    async def _go() -> str:
        bag = request_work.begin()
        with pytest.raises(BackendUnavailableError) as refused:
            await gates.idempotency_check(
                _op(idempotent=False), None, TARGET, "k", _In(), transport="http"
            )
        assert refused.value.status_code == 503 and refused.value.extra.get("retryable")
        return bag.idempotent_replay

    monkeypatch.setattr(idempotency, "check", _down)
    before = idempotency.outcomes().get(("memory.test_idem_probe", "refused"), 0)
    assert asyncio.run(_go()) == "refused"
    assert idempotency.outcomes()[("memory.test_idem_probe", "refused")] == before + 1


@pytest.mark.parametrize(("committed", "counted"), [(True, "committed"), (False, "replayed")])
def test_a_hit_is_counted_by_what_answered_it(
    monkeypatch: pytest.MonkeyPatch, committed: bool, counted: str
) -> None:
    """A hit rebuilt from what an earlier send committed counts as `committed`, a stored
    answer as `replayed`, whatever headers either carries."""
    from server.core import request_work

    hit = idempotency.CacheHit(
        status_code=200,
        body={"ok": True},
        headers={"X-Loom-Idempotent-Replay": "committed"},
        committed=committed,
    )

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        return idempotency.CacheResult(hit=hit, conflict=False)

    async def _admitted(*_a: Any, **_k: Any) -> bool:
        return True

    async def _go() -> str:
        bag = request_work.begin()
        decided = await gates.idempotency_check(
            _op(idempotent=False), None, TARGET, "k", _In(), transport="http"
        )
        assert decided.hit is hit
        return bag.idempotent_replay

    monkeypatch.setattr(idempotency, "check", _check)
    monkeypatch.setattr(gates, "_stored_answer_admitted", _admitted)
    before = idempotency.outcomes().get(("memory.test_idem_probe", counted), 0)
    assert asyncio.run(_go()) == counted
    assert idempotency.outcomes()[("memory.test_idem_probe", counted)] == before + 1


@pytest.mark.parametrize(
    ("body", "marked"),
    [({"mirrored": True, "ok": True}, True), ({"ok": True}, False)],
    ids=["marked", "ordinary"],
)
def test_the_replay_of_a_marked_call_s_answer_is_marked(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any], marked: bool
) -> None:
    """Fails when the resend of a call whose answer carried the mark's flag
    (`request_work.flag_response`), such as a source worker's batch upload into a mirror,
    is replayed unmarked: no handler runs to mark it, and its ledger row, with its timing
    and its answer's size, would go to every reader of the namespace's spend. A stored
    answer without the flag replays unmarked."""
    from server.core import request_work

    hit = idempotency.CacheHit(status_code=200, body=body, headers={})

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        return idempotency.CacheResult(hit=hit, conflict=False)

    async def _admitted(*_a: Any, **_k: Any) -> bool:
        return True

    async def _go() -> bool:
        request_work.begin()
        decided = await gates.idempotency_check(
            _op(idempotent=False), None, TARGET, "k", _In(), transport="http"
        )
        assert decided.hit is hit
        return request_work.mirror_marked()

    monkeypatch.setattr(idempotency, "check", _check)
    monkeypatch.setattr(gates, "_stored_answer_admitted", _admitted)
    assert asyncio.run(_go()) is marked


@pytest.mark.parametrize("stored", ["team", "team~derived"], ids=["target", "shadow"])
@pytest.mark.parametrize("held", [True, False])
def test_a_committed_update_by_id_is_served_on_the_namespace_that_holds_its_row(
    monkeypatch: pytest.MonkeyPatch, held: bool, stored: str
) -> None:
    """Under Postgres a resend of a keyed memory.update_by_id whose answer was lost is
    answered from the revision it committed once the caller holds the op's role on the
    namespace that holds the row, as its stored answer is: for a revision stored in a
    derived shadow, its target, which the handler checks (`id_namespace.namespace_for_id`).
    Fails when the committed answer records no namespace, or the shadow's reserved name,
    which no caller holds a role on: the gate would not serve it, and the resend, sent on
    as a call with no key, would write a second revision."""
    from unittest.mock import AsyncMock, Mock

    from server.auth import authz
    from server.core import pg, request_work
    from server.operations.registry import OPERATIONS_BY_NAME

    revision = {
        "namespace": stored,
        "seq": 1,
        "memory_key": "deploy_day",
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "version": 120,
        "content_sha256": "a" * 64,
        # the label columns of the journal's row: no label set or removal
        "has_row": True,
        "label_set_id": None,
        "reach_removed": None,
    }
    conn = Mock(fetch=AsyncMock(return_value=[revision]))
    asked: list[tuple[str, str, Role, bool]] = []

    async def _check_owned(owner: Any, operation: str, body_hash: str) -> idempotency.CacheResult:
        row = {"operation": operation, "revisions": [["acme", stored, 1]]}
        return idempotency.CacheResult(
            hit=await idempotency._committed_hit(conn, row), conflict=False
        )

    async def _row_in_scope(
        org: str, namespace: str, role: Role, *, files_row: bool = False, **_: Any
    ) -> bool:
        asked.append((org, namespace, role, files_row))
        return held

    async def _go() -> gates.Replay:
        request_work.begin()
        op = OPERATIONS_BY_NAME["memory.update_by_id"]
        return await gates.idempotency_check(op, None, TARGET, "k", _In(), transport="http")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(idempotency, "check_owned", _check_owned)
    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)
    decided = asyncio.run(_go())
    assert asked == [("acme", "team", Role.WRITER, True)]
    if held:
        assert decided.hit is not None and decided.hit.committed
        assert decided.hit.body == {
            "updated": True,
            "new_version": 120,
            "content_sha256": "a" * 64,
            "idempotent_replay": "committed",
        }
    else:  # runs as a call with no key: its handler hides a row the caller does not reach
        assert decided == gates.Replay()


def test_the_key_is_scoped_to_the_caller_and_an_anonymous_call_to_the_target_org(
    reads: list[Any],
) -> None:
    alice = AuthInfo(
        subject="alice",
        org="acme",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    anon = _decide(_op(), None, "k", _In(text="x"))
    mine = _decide(_op(), alice, "k", _In(text="x"))
    assert anon.scope is not None and mine.scope is not None
    assert anon.scope.key == idempotency.scoped_key(
        "k", org="acme", subject="", operation="memory.test_idem_probe"
    )
    assert anon.scope.key != mine.scope.key
    assert anon.body_hash == mine.body_hash == idempotency.request_hash(_In(text="x"))


def _alice(**claims: str) -> AuthInfo:
    return AuthInfo(
        subject="alice",
        org="acme",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=True,
        **claims,
    )


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
def test_an_operators_replay_row_names_it_in_the_org_it_acted_in(
    monkeypatch: pytest.MonkeyPatch, reads: list[Any], postgres: bool
) -> None:
    """Fails when the replay row of an operator's call in acme names acme's member who
    shares its handle, under either authority. The key stays hashed over the operator's
    own org and subject, and the member's row names the member."""
    from server.core import pg

    owned: list[idempotency.Scope] = []

    async def _check_owned(
        owner: idempotency.Scope, operation: str, body_hash: str
    ) -> idempotency.CacheResult:
        owned.append(owner)
        return idempotency.CacheResult(hit=None, conflict=False)

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(idempotency, "check_owned", _check_owned)
    operator = AuthInfo(
        subject="alice",
        org="ops",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    away = _decide(_op(), operator, "k", _In(text="x")).scope
    member = _decide(_op(), _alice(), "k", _In(text="x")).scope
    assert away is not None and member is not None
    assert (away.org, away.subject) == ("acme", "platform:alice")
    assert away.key == idempotency.scoped_key(
        "k", org="ops", subject="alice", operation="memory.test_idem_probe"
    )
    assert (member.org, member.subject) == ("acme", "alice")
    # Postgres claims the row under the decided scope; ClickHouse reads by its key alone.
    assert owned == ([away, member] if postgres else [])
    assert [key for key, _ in reads] == ([] if postgres else [away.key, member.key])


# What org `acme`, subject `alice`, the probe op and the client key `k` alone hash to, and
# what they hash to with the pin `u1` after them: fixed values, not computed here.
_ALICE_KEY = "3670ba31d9a203cde882404f20e025e451e17765c795217fc777a51768aa6f12"
_ALICE_U1_KEY = "3200188decde728c6084c4ccb1b0d97f4d5a627e4d3128996fc1de238b6cf6c7"


def _keys_of_alice(decided: list[str]) -> None:
    """`decided` holds the keys read for `alice` with no pin, pinned to `u1`, pinned to
    `u2`, with a blank pin and with a padded `u1`: the first is the key of a token with no
    pin, the pinned ones are two others, a blank pin is no pin and a padded one its
    stripped value."""
    no_pin, u1, u2, blank, padded = decided
    assert no_pin == _ALICE_KEY
    assert no_pin == idempotency.scoped_key(
        "k", org="acme", subject="alice", operation="memory.test_idem_probe"
    )
    assert len({no_pin, u1, u2}) == 3
    assert u1 == _ALICE_U1_KEY
    assert (blank, padded) == (no_pin, u1)


# The claims of `alice`'s five tokens: no pin, `u1`, `u2`, a blank pin and a padded `u1`.
_PINS: tuple[dict[str, str], ...] = (
    {},
    {"read_user_id": "u1"},
    {"read_user_id": "u2"},
    {"read_user_id": " "},
    {"read_user_id": " u1 "},
)


def test_the_key_holds_the_end_user_a_token_is_pinned_to(reads: list[Any]) -> None:
    """The key the decision reads holds the end user the caller's token is pinned to, as
    the read scope gate resolves it, and a token with no pin and through no party reads the
    key the org, the subject, the op and the client key alone hash to. The body's hash is
    one for all, and each decision makes one read. A key that holds no pin fails this at
    the count of keys."""
    decided = [_decide(_op(), _alice(**pin), "k", _In(text="x")) for pin in _PINS]
    assert all(replay.scope is not None for replay in decided)
    _keys_of_alice([replay.scope.key for replay in decided if replay.scope is not None])
    assert [key for key, _ in reads] == [r.scope.key for r in decided if r.scope is not None]
    assert {body for _, body in reads} == {idempotency.request_hash(_In(text="x"))}
    assert {(r.scope.org, r.scope.subject) for r in decided if r.scope} == {("acme", "alice")}


# The claims of `alice`'s seven tokens: through no party, through a caller acting for her,
# through a delegation's bot, through an end user's agent (two agents), pinned to `u1`, and
# pinned to `u1` through a caller acting for her.
_PARTIES: tuple[dict[str, str], ...] = (
    {},
    {"impersonated_by": "sa:ci"},
    {"act": "sa:ci"},
    {"agent_principal": "agent:a"},
    {"agent_principal": "agent:b"},
    {"read_user_id": "u1"},
    {"read_user_id": "u1", "impersonated_by": "sa:ci"},
)


def _keys_by_party(decided: list[str]) -> None:
    """`decided` holds the keys read for `alice` under each of `_PARTIES`, in order: seven
    values, the first the key of a token through no party and the sixth the key of the pin
    `u1` through none."""
    assert len(decided) == len(_PARTIES)
    assert len(set(decided)) == 7
    assert (decided[0], decided[5]) == (_ALICE_KEY, _ALICE_U1_KEY)


def test_the_key_holds_each_party_a_call_runs_through(reads: list[Any]) -> None:
    """The key the decision reads holds each party the call runs through, under its claim:
    the caller acting for the subject, the bot of a delegation token and the agent of an end
    user's token, beside the pin. A token through no party reads the key its other parts
    alone hash to, pinned or not, and a second token through the same party, under another
    consent, reads the first one's key. The body's hash is one for all. A key that holds no
    party fails this at the count of keys."""
    decided = [_decide(_op(), _alice(**claims), "k", _In(text="x")) for claims in _PARTIES]
    keys = [replay.scope.key for replay in decided if replay.scope is not None]
    _keys_by_party(keys)
    second_consent = _alice(act="sa:ci", token_id="t2", delegation_id="d2")
    again = _decide(_op(), second_consent, "k", _In(text="x"))
    assert again.scope is not None and again.scope.key == keys[2]
    assert [key for key, _ in reads] == [*keys, keys[2]]
    assert {body for _, body in reads} == {idempotency.request_hash(_In(text="x"))}
    assert {(r.scope.org, r.scope.subject) for r in decided if r.scope} == {("acme", "alice")}


def test_under_postgres_the_claim_and_the_row_hold_each_party(
    monkeypatch: pytest.MonkeyPatch, reads: list[Any]
) -> None:
    """Under the Postgres authority the decision hands the same key to the one transaction
    that claims it and reads its row, so the row's `key_hash` and the claim hold the parties
    too. A key that holds no party fails this at the count of keys."""
    from server.core import pg

    owned: list[str] = []

    async def _check_owned(owner: Any, operation: str, body_hash: str) -> idempotency.CacheResult:
        owned.append(owner.key)
        return idempotency.CacheResult(hit=None, conflict=False)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(idempotency, "check_owned", _check_owned)
    for claims in _PARTIES:
        _decide(_op(), _alice(**claims), "k", _In(text="x"))
    _keys_by_party(owned)
    assert reads == []


def test_under_postgres_the_claim_and_the_row_hold_the_pinned_end_user(
    monkeypatch: pytest.MonkeyPatch, reads: list[Any]
) -> None:
    """Under the Postgres authority the decision hands the same key to the one transaction
    that claims it and reads its row, so the row's `key_hash` and the claim hold the pin
    too. A key that holds no pin fails this at the count of keys."""
    from server.core import pg

    owned: list[str] = []

    async def _check_owned(owner: Any, operation: str, body_hash: str) -> idempotency.CacheResult:
        owned.append(owner.key)
        return idempotency.CacheResult(hit=None, conflict=False)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(idempotency, "check_owned", _check_owned)
    for pin in _PINS:
        _decide(_op(), _alice(**pin), "k", _In(text="x"))
    _keys_of_alice(owned)
    assert reads == []


def test_a_field_the_transport_filled_is_not_part_of_the_hash(reads: list[Any]) -> None:
    stamped = _decide(_op(), None, "k", _In(text="x", run_id="r1"), unset=("run_id",))
    asked = _decide(_op(), None, "k", _In(text="x"))
    assert stamped.body_hash == asked.body_hash


class _Read(_In, AudienceInput):
    pass


class _OwnAudience(_In):
    audience: str | None = None


def _hashed_under(bound: reach.Reach, inp: _In) -> str | None:
    """The body hash of the keyed call `inp`, decided under the reach `bound`."""
    with reach.bound(bound):
        return _decide(_op(), None, "k", inp).body_hash


def test_the_audience_a_call_reads_for_is_part_of_the_hash(reads: list[Any]) -> None:
    """An audience the header or the token's claim names is outside the input, so the
    one the call was resolved for stands in the `audience` field: a retry of the key for
    another audience is another request, and one sent by field or by header the same. A
    group, `everyone` or `public` is hashed as it is sent. A call for none hashes as the
    same body on a model without the field, so a key sent to a build before the field
    replays on this one and back."""

    def _for(audience: str, inp: _In) -> str | None:
        resolved = reach.Reach(org="acme", audience=reach.parse_audience(audience))
        return _hashed_under(resolved, inp)

    alone = _decide(_op(), None, "k", _Read(text="x")).body_hash
    assert alone == _decide(_op(), None, "k", _In(text="x")).body_hash
    by_header = _for("group:g", _Read(text="x"))
    assert by_header not in (alone, _for("group:h", _Read(text="x")))
    assert by_header == _for("group:g", _Read(text="x", audience="Group:G"))
    assert by_header == idempotency.request_hash(_Read(text="x"), audience="group:g")
    everyone = idempotency.request_hash(_Read(text="x"), audience="everyone")
    assert _for("everyone", _Read(text="x")) == everyone
    assert _for("public", _Read(text="x")) == idempotency.request_hash(
        _Read(text="x"), audience="public"
    )
    # An op's own `audience` field is its input, never the audience it reads for.
    own = _OwnAudience(text="x", audience="containers")
    assert _for("group:g", own) == idempotency.request_hash(own)


# A person audience by address, as a request sends it.
_ADDRESS = "user:one@made-up.example"


def _for_person(sent: str, resolved: str, mode: reach.Mode = "own") -> reach.Reach:
    """The reach of a call read as or for the person `u1` under the person audience
    `sent`, which resolved to the login handle `resolved`."""
    audience = reach.Audience("user", resolved, sent)
    return reach.Reach(org="acme", mode=mode, person="u1", audience=audience)


def test_a_person_audience_is_hashed_as_sent_with_the_person_it_resolved_to_and_whether_it_narrows(
    reads: list[Any],
) -> None:
    """A person audience stands in the `audience` field as the spelling sent, the person
    it resolved to and whether the reach narrows: two calls of one key and body that
    differ in one of the three are two requests, and two that agree in all three are one."""
    reaches = {
        "own, by address": _for_person(_ADDRESS, "u1"),
        "own, the address of another person": _for_person(_ADDRESS, "u2"),
        "strict": _for_person("user:u1", "u1", "strict"),
        "attribution": _for_person("user:u1", "u1", "attribution"),
        "own, by handle": _for_person("user:u1", "u1"),
        "attribution, by address": _for_person(_ADDRESS, "u1", "attribution"),
        "own, as no person, by handle": reach.Reach(
            org="acme", audience=reach.Audience("user", "u1", "user:u1")
        ),
    }
    assert [r.narrowed for r in reaches.values()] == [False, True, False, True, False, True, True]
    own, other, strict, attribution, by_handle, attributed, no_person = (
        _hashed_under(bound, _Read(text="x")) for bound in reaches.values()
    )
    assert own != other  # another person, and the reach narrows
    assert other != attributed  # both narrow: the person alone differs
    assert own != attributed  # one person: the narrowing alone differs
    assert strict != attribution  # one person and spelling: the narrowing alone differs
    assert own != by_handle  # one person, not narrowed: the spelling alone differs
    assert attributed != attribution  # one person, both narrow: the spelling alone differs
    assert strict == by_handle  # the three agree, whatever the mode
    assert no_person != by_handle  # one person, spelling and mode: the narrowing alone differs
    assert no_person == attribution  # the three agree, whatever the mode
    alone = _decide(_op(), None, "k", _Read(text="x")).body_hash
    assert alone not in (own, other, strict, attribution, by_handle, attributed, no_person)


@pytest.mark.parametrize("audience", ["group:g", "everyone", "public"])
@pytest.mark.parametrize("mode", ["own", "delegated", "strict", "attribution"])
def test_a_group_everyone_and_public_resolve_to_themselves_and_narrow_in_every_mode(
    audience: str, mode: reach.Mode
) -> None:
    """A group, `everyone` and `public` name the principal they are sent as and narrow the
    read whatever the caller's mode, so the spelling alone decides what such a call is
    answered for."""
    parsed = reach.parse_audience(audience)
    assert parsed.wire() == parsed.sent == audience
    assert reach.Reach(org="acme", mode=mode, person="u1", audience=parsed).narrowed


@pytest.mark.parametrize(
    ("way", "narrows"),
    [
        # The address is tied to `u1`, then to `u2`, under `u1`'s own token.
        ("the person the address names", (False, True)),
        # The trusted caller acts for `u1` under `user:u1`: strict, then by attribution.
        ("the mode of the caller", (False, True)),
        # The trusted caller acts for `u1` by attribution under the address, tied to `u1`,
        # then to `u2`: the reach narrows at both sends.
        ("the person alone", (True, True)),
        # `user:u1` under `u1`'s own token, then under a service account's token of the
        # subject `u1`, which reads as no person.
        ("the person the token reads as", (False, True)),
        # `user:u1` under a token whose subject is the address, tied to `u1`, then to
        # `u2`.
        ("the person the subject of the token names", (False, True)),
        # The address under a token whose subject is that address, tied to `u1`, then to
        # `u2`: the reach narrows at neither send.
        ("the person alone, not narrowed", (False, False)),
    ],
)
def test_a_keyed_call_sent_again_for_a_person_audience_that_resolves_or_narrows_otherwise_is_a_conflict(
    monkeypatch: pytest.MonkeyPatch, way: str, narrows: tuple[bool, bool]
) -> None:
    """A keyed call under a person audience, sent again with the same key, body and
    audience once the audience resolves to another person or narrows the read otherwise:
    the decision is a conflict, with no hit and no claim in progress, and it is counted as
    one. The call sent again as it was first answered gets the stored answer."""
    from server.auth import aliases, gateway
    from server.auth.bot_flags import BotFlags
    from server.settings import settings

    monkeypatch.setattr(settings, "trusted_callers", "sa:ci")
    u1 = AuthInfo(
        subject="u1", org="acme", namespaces=("n",), roles=(Role.WRITER,), is_service_account=False
    )
    ci = dataclasses.replace(_alice(), subject="sa:ci")
    strict = gateway.effective_auth(
        dataclasses.replace(ci, bot_flags=BotFlags(acting_for="strict")), "u1"
    )
    attributed = gateway.effective_auth(ci, "u1")
    service = dataclasses.replace(u1, is_service_account=True)
    by_address = dataclasses.replace(u1, subject=_ADDRESS.removeprefix("user:"))
    # Each send: the token, the audience and the login handle the address is tied to.
    first, second = {
        "the person the address names": ((u1, _ADDRESS, "u1"), (u1, _ADDRESS, "u2")),
        "the mode of the caller": ((strict, "user:u1", "u1"), (attributed, "user:u1", "u1")),
        "the person alone": ((attributed, _ADDRESS, "u1"), (attributed, _ADDRESS, "u2")),
        "the person the token reads as": ((u1, "user:u1", "u1"), (service, "user:u1", "u1")),
        "the person the subject of the token names": (
            (by_address, "user:u1", "u1"),
            (by_address, "user:u1", "u2"),
        ),
        "the person alone, not narrowed": (
            (by_address, _ADDRESS, "u1"),
            (by_address, _ADDRESS, "u2"),
        ),
    }[way]
    tied_to = {"handle": ""}
    stored: dict[str, tuple[str | None, Any]] = {}

    async def _owner(org: str, subject: str, **_: Any) -> str | None:
        return tied_to["handle"] if "@" in subject else subject

    async def _enforced() -> str:
        return "enforced"

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        row = stored.get(key)
        if row is None:
            return idempotency.CacheResult(hit=None, conflict=False)
        if row[0] != body_hash:
            return idempotency.CacheResult(hit=None, conflict=True)
        hit = idempotency.CacheHit(status_code=200, body=row[1], headers={})
        return idempotency.CacheResult(hit=hit, conflict=False)

    async def _send(auth: AuthInfo, audience: str, handle: str) -> tuple[gates.Replay, bool]:
        tied_to["handle"] = handle
        resolved = await reach.resolve(
            auth, "acme", field=audience, header=None, content=True, pinned=False
        )
        with reach.bound(resolved):
            decided = await gates.idempotency_check(
                _op(), auth, TARGET, "k", _Read(text="x", audience=audience), transport="http"
            )
        return decided, resolved.narrowed

    monkeypatch.setattr(aliases, "verified_owner", _owner)
    monkeypatch.setattr(aliases, "canonical_subject", _owner)
    monkeypatch.setattr(reach, "state", _enforced)
    monkeypatch.setattr(idempotency, "check", _check)
    counted = ("memory.test_idem_probe", "conflict")
    before = idempotency.outcomes().get(counted, 0)

    answered, narrowed_first = asyncio.run(_send(*first))
    assert answered.scope is not None and answered.hit is None and not answered.conflict
    stored[answered.scope.key] = (answered.body_hash, {"ok": True})

    again, narrowed_again = asyncio.run(_send(*second))
    assert (narrowed_first, narrowed_again) == narrows
    assert again.scope is not None and again.scope.key == answered.scope.key
    assert (again.conflict, again.hit, again.in_progress) == (True, None, False)
    assert idempotency.outcomes()[counted] == before + 1

    as_first, _ = asyncio.run(_send(*first))
    assert as_first.hit is not None and as_first.hit.body == {"ok": True}


def test_under_postgres_the_claim_holds_the_person_a_call_was_answered_for(
    monkeypatch: pytest.MonkeyPatch, reads: list[Any]
) -> None:
    """Under the Postgres authority the decision hands the same hash to the one
    transaction that claims the key and reads its row, so the claim's digest holds the
    person an audience resolved to: one spelling that resolves to two people is two
    digests."""
    from server.core import pg

    digests: list[str] = []

    async def _check_owned(owner: Any, operation: str, body_hash: str) -> idempotency.CacheResult:
        digests.append(body_hash)
        return idempotency.CacheResult(hit=None, conflict=False)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(idempotency, "check_owned", _check_owned)
    for resolved in ("u1", "u2"):
        _hashed_under(_for_person(_ADDRESS, resolved, "attribution"), _Read(text="x"))
    assert len(digests) == 2 and digests[0] != digests[1]
    assert reads == []


def test_the_speaker_preview_never_replays(reads: list[Any]) -> None:
    """Its answer names the person (emails, sample turns, titles): a stored replay would
    keep that in `loom.idempotency`, which no erasure reaches."""
    from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["erasure.speaker_preview"]
    assert op.replays is False
    inp = ErasureSpeakerPreviewInput(
        org="acme", namespaces=["n"], identifiers={"emails": ["ana@acme.com"]}
    )
    replay = asyncio.run(gates.idempotency_check(op, None, TARGET, "k", inp, transport="http"))
    assert replay == gates.Replay()
    assert reads == []


def test_an_erasure_export_page_never_replays(reads: list[Any]) -> None:
    """A page holds the subject's rows, a person's passages and identifiers among them: a
    stored replay would keep them in `loom.idempotency` after their erasure."""
    from server.erasure.api.erasure import ErasureExportInput
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["erasure.export"]
    assert op.replays is False
    inp = ErasureExportInput(
        org="acme", scope_type="user_id", scope_value="u1", requester="ops@acme.com"
    )
    replay = asyncio.run(gates.idempotency_check(op, None, TARGET, "k", inp, transport="http"))
    assert replay == gates.Replay()
    assert reads == []


def test_a_dry_run_of_a_source_update_never_replays(reads: list[Any]) -> None:
    """Fails when `knowledge.source.update` sent with `dry_run` and a key reads the stored
    answer. A dry run changes nothing and answers what the caller may read now, so a stored
    answer would outlive that access: the repeat runs. The same change sent without
    `dry_run` is a write, checked like any other."""
    from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    assert op.replays and op.keeps_answer is no_dry_run

    def decide(**sent: Any) -> gates.Replay:
        inp = KnowledgeSourceUpdateInput(org="acme", namespace="n", name="docs", **sent)
        return asyncio.run(gates.idempotency_check(op, None, TARGET, "k", inp, transport="http"))

    profile = {"trust": [{"id": "own", "rule": "text"}]}
    assert decide(profile=profile, dry_run=True) == gates.Replay()
    assert decide(reads_as={"team": ["group:eng"]}, dry_run=True) == gates.Replay()
    assert reads == []
    applied = decide(profile=profile)
    assert applied.scope is not None and reads == [(applied.scope.key, applied.body_hash)]


def test_lapse_preview_dry_runs_and_unconfirmed_public_previews_never_replay(
    reads: list[Any],
) -> None:
    """Dry runs of `grants.revoke`, `grants.create` and `code.repo.set_access` — plus
    unconfirmed `public` previews of `grants.create` and `code.repo.set_access` — list the
    places the caller reads now and write nothing, so a keyed resend must run again rather
    than serve a stored preview after the caller loses read on one of those places."""
    from server.code.api.models_repos import CodeRepoSetAccessInput
    from server.identity.api.models_grants import GrantsCreateInput, GrantsRevokeInput
    from server.operations.registry import OPERATIONS_BY_NAME

    revoke_op = OPERATIONS_BY_NAME["grants.revoke"]
    assert revoke_op.replays and revoke_op.keeps_answer is no_dry_run
    revoke_dry = GrantsRevokeInput(org="acme", namespace="n", subject="everyone", dry_run=True)
    assert (
        asyncio.run(
            gates.idempotency_check(revoke_op, None, TARGET, "k", revoke_dry, transport="http")
        )
        == gates.Replay()
    )

    create_op = OPERATIONS_BY_NAME["grants.create"]
    assert create_op.replays and create_op.keeps_answer is not None
    create_dry = GrantsCreateInput(
        org="acme", namespace="n", subject="public", role="viewer", dry_run=True
    )
    create_preview = GrantsCreateInput(org="acme", namespace="n", subject="public", role="viewer")
    for inp in (create_dry, create_preview):
        assert (
            asyncio.run(
                gates.idempotency_check(create_op, None, TARGET, "k", inp, transport="http")
            )
            == gates.Replay()
        )

    access_op = OPERATIONS_BY_NAME["code.repo.set_access"]
    assert access_op.replays and access_op.keeps_answer is no_dry_run
    access_dry = CodeRepoSetAccessInput(
        org="acme", namespace="n", audience_grants=["public"], dry_run=True
    )
    assert (
        asyncio.run(
            gates.idempotency_check(access_op, None, TARGET, "k", access_dry, transport="http")
        )
        == gates.Replay()
    )
    assert reads == []

    # Confirmed writes and non-dry-run audience updates (including retained-public writes,
    # whose handler skips storing only on an actual first-public preview) still use the
    # replay cache at the gate.
    revoke_real = GrantsRevokeInput(org="acme", namespace="n", subject="everyone")
    create_real = GrantsCreateInput(org="acme", namespace="n", subject="alice", role="viewer")
    create_confirmed = GrantsCreateInput(
        org="acme",
        namespace="n",
        subject="public",
        role="viewer",
        preview_sha256="0" * 64,
    )
    access_retained_or_preview = CodeRepoSetAccessInput(
        org="acme", namespace="n", audience_grants=["public", "group:two"]
    )
    access_confirmed = CodeRepoSetAccessInput(
        org="acme", namespace="n", audience_grants=["public"], preview_sha256="0" * 64
    )
    for op, inp in (
        (revoke_op, revoke_real),
        (create_op, create_real),
        (create_op, create_confirmed),
        (access_op, access_retained_or_preview),
        (access_op, access_confirmed),
    ):
        kept = asyncio.run(gates.idempotency_check(op, None, TARGET, "k", inp, transport="http"))
        assert kept.scope is not None
    assert len(reads) == 5


class _Dry(_In):
    dry_run: bool = False


def test_a_dry_run_of_any_other_op_is_checked(reads: list[Any]) -> None:
    """The switch is the op's: a dry run that stores what its apply names, or that costs a
    model call, keeps its replay."""
    kept = _decide(_op(idempotent=False), None, "k", _Dry(dry_run=True))
    assert kept.scope is not None and reads == [(kept.scope.key, kept.body_hash)]


# The fields a disclosure's confirm sends beside the write.
_CONFIRMED = {
    "disclosure": {"target": "n", "disclose_items": ["doc:1"]},
    "preview_sha256": "0" * 64,
}
# The fields its preview sends.
_PREVIEWED = {"disclosure": {"target": "n"}, "dry_run": True}
_ROW = "8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a10"
# What each op below takes, sent as a person sends it over HTTP.
_SENT = {
    "memory.update_by_id": {"org": "o", "memory_id": _ROW, "value": "Ship Friday."},
    "memory.set": {**IDENT, "memory_key": "deploy", "value": "Ship Friday."},
    "skill.decide": {
        "org": "o",
        "namespace": "n",
        "name": "deploy",
        "decision": "publish",
        "revision": 2,
        "approved_sha256": "0" * 64,
    },
    "skill.review": {
        "org": "o",
        "namespace": "n",
        "name": "deploy",
        "revision": 2,
        "approved_sha256": "0" * 64,
        "action": "approve",
    },
    "memory.change_request_decide": {
        "org": "o",
        "namespace": "n",
        "memory_id": _ROW,
        "fingerprint": "f" * 64,
        "decision": "accept",
        "if_version": 3,
    },
}


@pytest.mark.parametrize("name", ["memory.set", "memory.update_by_id"])
def test_a_call_that_names_a_disclosure_never_replays(reads: list[Any], name: str) -> None:
    """Fails when `memory.set` or `memory.update_by_id` sent with `disclosure` and a key
    reads the stored answer. Its handler alone decides a disclosure, the preview and the
    confirm, so the repeat runs. The same op sent without `disclosure` is a write, checked
    like any other."""
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME[name]
    assert op.replays and op.keeps_answer is not no_dry_run and not op.read_only

    def decide(**sent: Any) -> gates.Replay:
        inp = op.input_model.model_validate({**_SENT[name], **sent})
        return asyncio.run(gates.idempotency_check(op, None, TARGET, "k", inp, transport="http"))

    assert decide(**_PREVIEWED) == gates.Replay()
    assert decide(**_CONFIRMED) == gates.Replay()
    assert reads == []
    written = decide()
    assert written.scope is not None and reads == [(written.scope.key, written.body_hash)]
    rehearsed = decide(dry_run=True)
    assert rehearsed.scope is not None and len(reads) == 2


def test_the_vector_search_report_never_replays(reads: list[Any]) -> None:
    """Its answer is the threshold watch's list as it stands, ranked for the caller's reach:
    a stored replay would answer a page of an earlier pass, or of a namespace no longer
    in reach."""
    from server.knowledge.api.models_vector_search import VectorSearchReportInput
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["knowledge.vector_search_report"]
    assert op.replays is False
    inp = VectorSearchReportInput(org="acme")
    replay = asyncio.run(gates.idempotency_check(op, None, TARGET, "k", inp, transport="http"))
    assert replay == gates.Replay()
    assert reads == []


def test_an_instructions_sync_never_replays(reads: list[Any]) -> None:
    """Fails when `memory.instructions_sync` sent with a key reads the stored answer. Its
    handler admits the caller on each namespace the call lists and notes no single one, so
    a stored answer would record none to check its repeat on: the repeat runs."""
    from server.memory.api.models_instructions import InstructionsSyncInput
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["memory.instructions_sync"]
    assert op.replays is False
    inp = InstructionsSyncInput(org="acme", repo="repo:0123456789")
    replay = asyncio.run(gates.idempotency_check(op, None, TARGET, "k", inp, transport="http"))
    assert replay == gates.Replay()
    assert reads == []


def test_a_synthesis_never_replays(reads: list[Any]) -> None:
    """Fails when `knowledge.synthesize` sent with a key reads the stored answer. It answers
    from the documents its caller may read at the time of the call, so the repeat runs."""
    from server.knowledge.api.models_knowledge import KnowledgeSynthesizeInput
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["knowledge.synthesize"]
    assert op.replays is False
    inp = KnowledgeSynthesizeInput(
        org="org-a", namespace="a", task="t", source_uris=["doc://made-up/one"]
    )
    target = gates.Target(org="org-a", namespace="a", named_namespace="a", register_namespace="a")
    replay = asyncio.run(gates.idempotency_check(op, None, target, "k", inp, transport="http"))
    assert replay == gates.Replay()
    assert reads == []


class _Scoped(BaseModel):
    org: str
    namespace: str
    agent: str = "-"


class _Ran(BaseModel):
    runs: int


def _copy_proof() -> SimpleNamespace:
    """A stand-in proof of one mirrored copy, whose check passes."""

    async def check() -> None:
        return None

    return SimpleNamespace(mirrored=True, check=check, fresh=lambda: True)


@pytest.mark.parametrize("keeps_proof", [True, False])
def test_a_call_that_kept_a_proof_runs_again_when_sent_again_on_both_transports(
    monkeypatch: pytest.MonkeyPatch, keeps_proof: bool
) -> None:
    """A keyed call whose handler kept the proof of a mirrored copy stores no answer over
    HTTP or MCP, so the same call sent again with its key runs the handler and is answered
    by it. A handler that kept no proof stores its answer, and the repeat is served it."""
    runs: list[int] = []

    async def handler(_inp: Any) -> _Ran:
        runs.append(1)
        if keeps_proof:
            source_publication.retain(_copy_proof())
        return _Ran(runs=len(runs))

    op = probe("test.kept_proof", _Scoped, _Ran, handler)
    assert op.replays and not op.read_only
    wired = wire(monkeypatch, [op], tail=True)

    first, again = wired.post(op, IDENT, "k-http"), wired.post(op, IDENT, "k-http")
    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert first.json() == {"runs": 1} and "X-Idempotent-Replay" not in first.headers
    keyed = {**IDENT, "_idempotency_key": "k-mcp"}
    results = [wired.frames(op, keyed, batch=False).json()["result"] for _ in range(2)]
    over_mcp = [r["structuredContent"] for r in results]
    if keeps_proof:
        assert wired.stored == {} and len(runs) == 4
        assert again.json() == {"runs": 2} and "X-Idempotent-Replay" not in again.headers
        assert over_mcp == [{"runs": 3}, {"runs": 4}]
        assert not results[1].get("_meta", {}).get("idempotentReplay")
    else:
        assert len(wired.stored) == 2 and len(runs) == 2  # one stored row a transport
        assert again.json() == {"runs": 1} and again.headers["X-Idempotent-Replay"] == "true"
        assert over_mcp == [{"runs": 2}, {"runs": 2}]
        assert results[1]["_meta"]["idempotentReplay"] is True


def test_a_batch_entry_that_kept_a_proof_stores_no_answer_and_the_next_entry_stores_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each entry of an MCP batch is judged by the proofs of that entry. Of two keyed tool
    calls sent as one batch, the first, whose handler kept the proof of a mirrored copy,
    stores no answer, and the second, whose handler kept none, stores its own. The same
    batch sent again runs the first handler and serves the second its stored answer."""
    runs = {"kept": 0, "none": 0}

    async def keeping(_inp: Any) -> _Ran:
        runs["kept"] += 1
        source_publication.retain(_copy_proof())
        return _Ran(runs=runs["kept"])

    async def plain(_inp: Any) -> _Ran:
        runs["none"] += 1
        return _Ran(runs=runs["none"])

    kept = probe("test.kept_proof", _Scoped, _Ran, keeping)
    none = probe("test.kept_none", _Scoped, _Ran, plain)
    wired = wire(monkeypatch, [kept, none], tail=True)
    first = {**IDENT, "_idempotency_key": "k-proof"}
    second = (none, {**IDENT, "_idempotency_key": "k-none"})

    sent = [wired.frames(kept, first, batch=True, beside=second).json() for _ in range(2)]
    answers = [
        [entry["result"] for entry in sorted(batch, key=lambda e: e["id"])] for batch in sent
    ]

    assert [[r["structuredContent"] for r in batch] for batch in answers] == [
        [{"runs": 1}, {"runs": 1}],
        [{"runs": 2}, {"runs": 1}],
    ]
    assert list(wired.stored.values()) == [{"runs": 1}] and runs == {"kept": 2, "none": 1}
    assert not answers[1][0].get("_meta", {}).get("idempotentReplay")
    assert answers[1][1]["_meta"]["idempotentReplay"] is True


def _declared(name: str, runs: list[str]) -> Operation:
    """The op `name` as the registry declares it, what it says of a stored answer and its
    input model included, behind a handler that counts its runs and the gates a probe
    passes: a viewer's write that leaves no audit row and asks no session protection."""
    from server.operations.registry import OPERATIONS_BY_NAME

    async def handler(_inp: Any) -> _Ran:
        runs.append(name)
        return _Ran(runs=len(runs))

    return dataclasses.replace(
        OPERATIONS_BY_NAME[name],
        handler=handler,
        output_model=_Ran,
        required_role=Role.VIEWER,
        writes=True,
        audit=False,
        session_content=False,
    )


@pytest.mark.parametrize(
    ("name", "more", "handled"),
    [
        pytest.param("memory.update_by_id", _PREVIEWED, 2, id="memory.update_by_id-preview"),
        pytest.param("memory.update_by_id", _CONFIRMED, 2, id="memory.update_by_id-confirm"),
        pytest.param("memory.update_by_id", {}, 1, id="memory.update_by_id"),
        pytest.param("memory.set", _PREVIEWED, 2, id="memory.set-preview"),
        pytest.param("memory.set", _CONFIRMED, 2, id="memory.set-confirm"),
        pytest.param("memory.set", {}, 1, id="memory.set"),
        pytest.param("skill.decide", {"dry_run": True}, 2, id="skill.decide-dry-run"),
        pytest.param("skill.decide", {}, 1, id="skill.decide"),
        pytest.param("skill.review", {}, 2, id="skill.review"),
        pytest.param("memory.change_request_decide", {}, 2, id="memory.change_request_decide"),
    ],
)
def test_a_keyed_call_sent_again_reaches_the_handler_of_an_op_that_keeps_no_answer_of_it(
    monkeypatch: pytest.MonkeyPatch, name: str, more: dict[str, Any], handled: int
) -> None:
    """One key and one body sent twice over HTTP to an op as the registry declares it. A
    call the op keeps no stored answer of reaches the handler both times and stores
    nothing. A call it keeps one of stores its answer, and the second send is served it."""
    runs: list[str] = []
    op = _declared(name, runs)
    wired = wire(monkeypatch, [op])
    body = {**_SENT[name], **more}

    first, again = wired.post(op, body, "k"), wired.post(op, body, "k")

    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert "X-Idempotent-Replay" not in first.headers
    assert len(runs) == handled
    if handled == 2:
        assert wired.stored == {} and again.json() == {"runs": 2}
        assert "X-Idempotent-Replay" not in again.headers
    else:
        assert list(wired.stored.values()) == [{"runs": 1}] and again.json() == {"runs": 1}
        assert again.headers["X-Idempotent-Replay"] == "true"


@pytest.mark.parametrize("name", ["memory.set", "memory.update_by_id"])
@pytest.mark.parametrize("more", [_PREVIEWED, _CONFIRMED], ids=["preview", "confirm"])
def test_an_answer_stored_for_a_call_that_names_a_disclosure_is_not_served(
    monkeypatch: pytest.MonkeyPatch, name: str, more: dict[str, Any]
) -> None:
    """Fails when a call that names `disclosure` is served the answer its key holds. A build
    that keeps an answer of every call of the op stores one (`earlier`, the op declared
    without `keeps_answer`); this build, sent the same key and body over the same store,
    reads none: its handler answers, and the stored answer stays as it is."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.transport import http as http_mod

    runs: list[str] = []
    op = _declared(name, runs)
    earlier = dataclasses.replace(op, keeps_answer=None)
    wired = wire(monkeypatch, [earlier])
    body = {**_SENT[name], **more}
    first = wired.post(earlier, body, "k")
    assert first.status_code == 200, first.text
    assert list(wired.stored.values()) == [{"runs": 1}]

    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    app = FastAPI()
    app.include_router(http_mod.build_router())
    again = dataclasses.replace(wired, http=TestClient(app), app=app).post(op, body, "k")

    assert again.status_code == 200, again.text
    assert again.json() == {"runs": 2} and "X-Idempotent-Replay" not in again.headers
    assert list(wired.stored.values()) == [{"runs": 1}]


def test_a_revocation_in_an_org_a_move_fences_keeps_no_record(
    reads: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store's fence refuses an idempotency row filed under a `moving` org: a
    revocation, which the fence lets write there, runs without one, whichever org the
    caller's token is of, and a write still claims its key."""
    from server.auth import tenancy
    from server.core import org_registry

    states = {"acme": "moving", "other": "draining"}
    monkeypatch.setattr(
        org_registry,
        "listing",
        lambda org: SimpleNamespace(state=states[org]) if org in states else None,
    )
    platform_admin = AuthInfo(
        subject="ops",
        org="platform",
        namespaces=("n",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )

    async def _go(
        call: str, target: gates.Target = TARGET, auth: AuthInfo | None = None
    ) -> gates.Replay:
        tenancy.serving(call)
        return await gates.idempotency_check(
            _op(idempotent=False), auth, target, "k", _In(), transport="http"
        )

    assert asyncio.run(_go("narrows")) == gates.Replay() and reads == []
    # Filed under the org the call acts in, not the token's.
    assert asyncio.run(_go("narrows", auth=platform_admin)) == gates.Replay() and reads == []
    assert asyncio.run(_go("write")).scope is not None and len(reads) == 1
    draining = gates.Target(org="other", namespace="n", named_namespace="n", register_namespace="n")
    assert asyncio.run(_go("narrows", draining)).scope is not None and len(reads) == 2
