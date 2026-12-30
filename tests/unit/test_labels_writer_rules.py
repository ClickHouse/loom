"""The writer rules of a write's label: each row of `label_cases.WRITER_RULE_CASES` through
the pure rules, and the app around them (`server.memory.app.labels`) with the run records,
label state and bot rows faked: a token's credential kind, who may declare a label
complete, a person's run looked up only where the target labels people's writes, a person
audience's entry and the row it makes that person's, a token run read under another
audience, the refusal bodies, the audit fields and counters, and a working namespace read
in place of itself."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from types import SimpleNamespace
from typing import Any, get_args

import pytest

from server.auth import aliases, authz, machines, namespace_labels
from server.auth.bot_flags import BotFlags
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    BackendUnavailableError,
    DerivationPendingError,
    DerivationRequiredError,
    LabelTooWideError,
    ValidationError,
)
from server.core.label_scope import TargetGrants
from server.core.principals import CREDENTIAL_KINDS
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import labels, run_reads
from server.memory.domain.labels import (
    RULE_OF,
    Claims,
    LabelSet,
    WriterKind,
    compute,
    principal_of,
    writer_of,
)
from server.memory.domain.run_reads import BeginRow, RunReads, ServedEntry, subjects_of
from server.observability import run_context
from tests.unit.label_cases import WRITER_RULE_CASES, Case

ORG = "acme"
BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
DELEGATED = principal_of(Claims("p1@example.com", token_id="jti-d", act="sa:x"))
PERSON = principal_of(Claims("p1@example.com", token_id="jti-p", person="p1@example.com"))
AGENT = principal_of(
    Claims(
        "sa:p1-a1b2c3",
        token_id="jti-a",
        is_service_account=True,
        creator="p1@example.com",
        reads_as_creator=True,
    )
)
PUBLIC_CLIENT = principal_of(
    Claims("p1@example.com", token_id="jti-c", act="sa:app", credential_kind="public_client")
)
STABLE = SimpleNamespace(
    name="memory.set",
    maturity="stable",
    input_model=MemorySetInput,
    stores_content=False,
    per_item_only=False,
)


@pytest.mark.parametrize("case", [pytest.param(c, id=c.id) for c in WRITER_RULE_CASES])
def test_each_writer_rule_case(case: Case) -> None:
    got = compute(
        case.evidence,
        case.target,
        case.rule,
        case.kind,
        max_namespaces=case.max,
        family=case.family,
    )
    assert got == case.expect


# --- Credential kind ------------------------------------------------------------------------


def test_every_credential_kind_is_a_writer_kind_with_one_rule() -> None:
    assert set(get_args(WriterKind)) == CREDENTIAL_KINDS == set(RULE_OF)


@pytest.mark.parametrize("kind", sorted(CREDENTIAL_KINDS))
def test_a_named_kind_decides_the_rule(kind: str) -> None:
    claims = Claims("sa:ci", is_service_account=True, credential_kind=kind)
    assert writer_of(claims) == (RULE_OF[kind], kind)


def test_a_public_client_delegation_follows_the_person_rules_in_the_persons_family() -> None:
    claims = Claims("p1@example.com", act="sa:app", credential_kind="public_client")
    p = principal_of(claims)
    assert p is not None and (p.rule, p.kind, p.family) == (
        "person",
        "public_client",
        claims.subject,
    )


@pytest.mark.parametrize("kind", ["", "person", "registered_bot"])
def test_a_caller_acting_for_a_person_follows_the_bot_rules(kind: str) -> None:
    claims = Claims("p1@example.com", impersonated_by="sa:gateway", credential_kind=kind)
    assert writer_of(claims) == ("bot", "registered_bot")


def test_a_delegation_minted_without_a_kind_reads_as_its_bot() -> None:
    assert writer_of(Claims("p1@example.com", act="sa:x")) == ("bot", "registered_bot")


# --- The app ----------------------------------------------------------------------------------


def _reads(*names: str, audiences: tuple[str, ...] = ("",), incomplete: bool = False) -> RunReads:
    return RunReads(
        run_key="k",
        begin=None,
        entries=frozenset(f"{n}#0" for n in names),
        audiences=frozenset(audiences),
        chain=("k",),
        recorded=bool(names),
        incomplete=incomplete,
        truncated=False,
    )


class World:
    def __init__(self) -> None:
        self.records: dict[str, RunReads] = {}
        self.begins: dict[str, BeginRow] = {}
        self.person_writes: set[str] = set()
        self.working: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
        self.bots: dict[str, dict[str, Any]] = {}
        self.counted: list[tuple[str, str]] = []
        self.begins_read: list[str] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()
    run_reads._families.clear()

    async def label_reads(
        org: str, key: str, *, chain: bool = True, extra_keys: Sequence[str] = ()
    ) -> RunReads:
        return w.records.get(key, _reads())

    async def begin_of(org: str, key: str) -> BeginRow | None:
        w.begins_read.append(key)
        return w.begins.get(key)

    async def incomplete_of(org: str, keys: Any, limit: int, since: Any) -> set[Any]:
        return set()  # each record says whether it lost reads

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        out = {}
        for n in names:
            working_for, default_label = w.working.get(n, ((), ()))
            out[n] = NamespaceLabelFacts(default_label=default_label, working_for=working_for)
        return out

    async def default_label(org: str, namespace: str) -> frozenset[str]:
        return frozenset()

    async def label_person_writes(org: str, namespace: str) -> bool:
        return namespace in w.person_writes

    async def target_grants(org: str, target: str, names: Any) -> TargetGrants:
        return TargetGrants(target=target)

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool:
        return True

    async def get(name: str, **_: Any) -> dict[str, Any] | None:
        return w.bots.get(name)

    async def ready() -> bool:
        return True

    reads = SimpleNamespace(begin_of=begin_of, incomplete_of=incomplete_of)
    monkeypatch.setattr(run_reads, "label_reads", label_reads)
    monkeypatch.setattr(run_reads, "_reads", lambda: reads)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "default_label", default_label)
    monkeypatch.setattr(namespace_labels, "label_person_writes", label_person_writes)
    monkeypatch.setattr(namespace_labels, "target_grants", target_grants)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(machines, "get", get)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    for name in (
        "count_write_token_run_excluded",
        "count_write_derivation_declared_complete",
        "count_write_derivation_missing",
    ):
        monkeypatch.setattr(
            labels.metrics, name, lambda op, name=name: w.counted.append((name, op))
        )
    monkeypatch.setattr(
        labels.metrics,
        "count_write_label_declared_empty",
        lambda op, declaration: w.counted.append(("count_write_label_declared_empty", op)),
    )
    yield w
    run_reads._families.clear()


def _ctx(p: Any = BOT, *, audience: str = "", auth: Any = None) -> labels.WriteContext:
    return labels.WriteContext(ORG, "c", STABLE, auth, p, audience)


async def _label(p: Any = BOT, *, audience: str = "", auth: Any = None, **declared: Any) -> Any:
    return await labels.label_for_write(
        _ctx(p, audience=audience, auth=auth), labels.Declared(**declared)
    )


def _bot_token(**flags: Any) -> Any:
    return SimpleNamespace(bot_flags=BotFlags(**flags), act="", session_id="", token_id="")


async def test_a_bot_registered_to_declare_labels_its_write_from_its_declarations(
    world: World,
) -> None:
    world.records["tok:jti-x::"] = _reads("r1", "k")
    got = await _label(auth=_bot_token(declares_derivation=True), labels=("k",), complete=True)
    assert (got.entries, got.declaration, got.excluded_reads) == (("k#0",), "complete", ("r1",))
    # Counted as declared complete alone, not as content from outside Loom.
    labels.count_stored("memory.set", got)
    assert world.counted == [("count_write_derivation_declared_complete", "memory.set")]


@pytest.mark.parametrize(
    ("p", "auth", "row"),
    [
        pytest.param(BOT, _bot_token(), None, id="own token unflagged"),
        pytest.param(DELEGATED, None, {"org": ORG}, id="delegated bot unflagged"),
        pytest.param(
            DELEGATED, None, {"org": "other", "declares_derivation": True}, id="another org's"
        ),
        pytest.param(PERSON, None, None, id="person"),
    ],
)
async def test_derived_from_complete_is_refused_from_any_other_writer(
    world: World, p: Any, auth: Any, row: dict[str, Any] | None
) -> None:
    if row is not None:
        world.bots["x"] = row
    with pytest.raises(ValidationError) as e:
        await _label(p, auth=auth, labels=("k",), complete=True)
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.DECLARES_DERIVATION_TEXT,
        "reason": "declares_derivation_required",
    }


async def test_a_declared_complete_write_that_declares_nothing_is_refused_uncounted(
    world: World,
) -> None:
    """Fails when a declared-complete write with nothing declared is stored, or counted as
    a bot's undeclared write that read nothing: its runs may have read, and it declared."""
    world.records["tok:jti-x::"] = _reads("r1")
    with pytest.raises(DerivationRequiredError) as e:
        await _label(auth=_bot_token(declares_derivation=True), complete=True)
    assert e.value.to_detail()["reason"] == "derivation_required"
    assert world.counted == []


async def test_a_delegated_bot_declares_by_its_row(world: World) -> None:
    world.bots["x"] = {"org": ORG, "declares_derivation": True}
    got = await _label(DELEGATED, labels=("k",), complete=True)
    assert got.declaration == "complete"


async def test_a_persons_run_is_read_only_where_the_target_labels_peoples_writes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "p0")
    world.begins["run:p0"] = BeginRow(PERSON.family, naive_utc_now())
    world.records["run:p0"] = _reads("r1")
    assert (await _label(PERSON)).entries == ()
    assert world.begins_read == []  # nothing of the run is looked up
    world.person_writes.add("c")
    assert (await _label(PERSON)).entries == ("r1#0",)
    assert world.begins_read == ["run:p0"]
    world.records["run:p0"] = _reads("r1", incomplete=True)
    with pytest.raises(DerivationPendingError) as e:
        await _label(PERSON)
    # A resend from the same run never passes: the client shows the remedy at once.
    detail = e.value.to_detail()
    assert (detail["message"], detail["retryable"]) == (labels.RUN_INCOMPLETE_TEXT, False)


async def test_a_personal_agent_that_declares_nothing_is_refused_on_a_stable_op(
    world: World,
) -> None:
    """Fails when the refusal is lost, or counted as a bot's undeclared write that read
    nothing (`loom.write.derivation_missing`): it rests on the target's setting."""
    world.person_writes.add("c")
    with pytest.raises(DerivationRequiredError) as e:
        await _label(AGENT)
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.PERSONAL_AGENT_TEXT.format(fields="derived_from, derived_from_run"),
        "reason": "derivation_required",
        "namespaces": [],
        "setting": "label_person_writes",
    }
    assert world.counted == []
    world.person_writes.clear()
    assert (await _label(AGENT)).checked


async def test_a_write_for_one_person_is_that_persons_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P1 signs in with an SSO-verified address; Lee is a password account with no
    # verified address, which the directory still knows by its handle.
    accounts = {"p1": "P1", "lee": "Lee"}
    read: list[str] = []

    async def canonical_subject(org: str, subject: str, **_: Any) -> str:
        return {"p1@example.com": "P1"}.get(subject.lower(), subject)

    async def account_handle(org: str, name: str) -> str | None:
        read.append(name)
        return accounts.get(name.lower())

    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    monkeypatch.setattr(aliases, "account_handle", account_handle)
    # The audience is the handle the request's reach resolved, as the directory spells it.
    world.records["tok:jti-x::user:P1"] = _reads("c")
    got = await _label(audience="user:P1")
    assert got.entries == ("user:p1/sa:x",) and got.person == "p1"
    # The row is stored under the handle as spelled, so a user erasure under it reaches it.
    for ctx in (_ctx(audience="user:P1"), _ctx()):
        for same in ("-", "", "*", "p1", "P1", "P1@example.com"):
            assert await labels.person_user(ctx, got, same) == "P1", same
        for other in ("p2", "p2@example.com"):
            with pytest.raises(ValidationError) as e:
                await labels.person_user(ctx, got, other)
            assert e.value.extra == {"reason": "person_entry_user"}
    # The audience names the handle: only a write without it reads the directory.
    assert set(read) == {"p1"}
    # An entry declared under the person's address is stored under their handle too.
    spelled = LabelSet(("user:p1@example.com",), (), "bot", "agent")
    assert await labels.person_user(_ctx(), spelled, "P1") == "P1"
    # A handle no verified address ties is still read as the account spells it.
    lee = LabelSet(("user:lee/sa:x",), (), "bot", "agent")
    assert await labels.person_user(_ctx(), lee, "") == "Lee"
    # A person no account is any longer keeps the entry's spelling.
    gone = LabelSet(("user:p3/sa:x",), (), "bot", "agent")
    assert await labels.person_user(_ctx(), gone, "") == "p3"
    assert await labels.person_user(_ctx(), LabelSet(("r1#0",), (), "bot", "agent"), "p2") == ""


async def test_a_write_for_a_person_whose_handle_read_ends_at_its_bound_stores_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write for a person is filed under a user of its own choosing where the
    directory's read of the person's handle ended at its bound with none that is the name
    (`aliases.TooManySpellings`): the account's handle may be stored past the bound, and it
    is the user id an erasure under that handle matches exactly. The write answers a
    retryable 503, as when the directory cannot be read, before it reads who the person's
    address is tied to, and its body keeps the user it was sent with. A write whose
    audience names the person reads no directory and is stored under that handle."""
    tied: list[str] = []

    async def account_handle(org: str, name: str) -> str | None:
        raise aliases.TooManySpellings

    async def canonical_subject(org: str, subject: str, **_: Any) -> str:
        tied.append(subject)
        return subject

    monkeypatch.setattr(aliases, "account_handle", account_handle)
    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    for entry in ("user:lee/sa:x", "user:lee@example.com"):
        label = LabelSet((entry,), (), "bot", "agent")
        with pytest.raises(BackendUnavailableError) as e:
            await labels.person_user(_ctx(), label, "")
        assert e.value.to_detail() == {
            "code": "BACKEND_UNAVAILABLE",
            "message": labels.HANDLE_UNREAD_TEXT,
            "operation": "",
            "outcome_unknown": False,
            "retry_after_s": 1,
        }
        body = MemorySetInput(org=ORG, namespace="c", agent="a", memory_key="k", value="v")
        with pytest.raises(BackendUnavailableError):
            await labels.file_under_person(_ctx(), label, body)
        assert body.user_id == "-", entry
    assert tied == []
    lee = LabelSet(("user:lee/sa:x",), (), "bot", "agent")
    assert await labels.person_user(_ctx(audience="user:Lee"), lee, "") == "Lee"


async def test_a_person_entry_declared_by_address_names_the_persons_handle(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def canonical_subject(org: str, subject: str, **_: Any) -> str:
        return {"p1@example.com": "P1"}.get(subject.lower(), subject)

    async def account_handle(org: str, name: str) -> str | None:
        return {"p1": "P1"}.get(name.lower())

    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    monkeypatch.setattr(aliases, "account_handle", account_handle)
    # By the handle, lower-cased, as a request that reads as P1 holds it.
    got = await _label(labels=("user:P1@Example.com/sa:x",))
    assert got.entries == ("user:p1/sa:x",)
    assert await labels.person_user(_ctx(), got, "") == "P1"
    plain = await _label(labels=("r1", "user:p1@example.com"))
    assert plain.entries == ("r1#0", "user:p1")
    # An address no account holds keeps its spelling.
    unheld = await _label(labels=("user:p3@example.com",))
    assert unheld.entries == ("user:p3@example.com",)


@pytest.mark.parametrize("person_writes", [False, True])
@pytest.mark.parametrize(
    "p",
    [
        pytest.param(PERSON, id="person"),
        pytest.param(AGENT, id="personal agent"),
        pytest.param(PUBLIC_CLIENT, id="public client"),
    ],
)
async def test_a_person_entry_in_a_persons_labels_is_refused_never_dropped(
    world: World, p: Any, person_writes: bool
) -> None:
    # A person's label carries no person entry: one it declared would leave the row
    # readable by every reader of the target.
    if person_writes:
        world.person_writes.add("c")
    with pytest.raises(ValidationError) as e:
        await _label(p, labels=("r1", "user:p2"))
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.LABEL_PERSON_TEXT,
        "reason": "label_person",
    }


async def test_reads_for_two_people_are_refused_in_their_own_words(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "y0")
    world.begins["run:y0"] = BeginRow("sa:x", naive_utc_now())
    world.records["run:y0"] = _reads("c", audiences=("user:p1", "user:p2"))
    with pytest.raises(LabelTooWideError) as e:
        await _label()
    names = ["user:p1/sa:x", "user:p2/sa:x"]
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.LABEL_PERSONS_TEXT.format(names=", ".join(names)),
        "reason": "label_too_wide",
        "namespaces": names,
        "limit": 1,
        "cause": "persons",
    }


async def test_a_token_run_counts_only_under_the_audience_it_read_for(world: World) -> None:
    world.records["tok:jti-x::group:s"] = _reads("r1")
    assert (await _label(audience="group:s")).entries == ("r1#0",)
    # Under another audience the token read nothing: an undeclared write is refused.
    with pytest.raises(DerivationRequiredError):
        await _label(audience="group:e")


async def test_a_companion_writer_citing_a_person_audience_run_names_the_person_alone(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def companion_of(org: str, parent: str, child: str) -> bool:
        return (parent, child) == ("sa:y", "sa:x")

    monkeypatch.setattr(run_reads, "companion_of", companion_of)
    world.begins["run:x0"] = BeginRow("sa:y", naive_utc_now())
    world.records["run:x0"] = _reads("c", audiences=("user:p1",))
    assert (await _label(derived_from_run="x0")).entries == ("user:p1",)
    world.begins["run:x0"] = BeginRow("sa:x", naive_utc_now())
    run_reads._families.clear()
    assert (await _label(derived_from_run="x0")).entries == ("user:p1/sa:x",)


async def test_a_token_read_the_run_leaves_out_is_audited_and_counted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "y0")
    world.begins["run:y0"] = BeginRow("sa:x", naive_utc_now())
    world.records["run:y0"] = _reads("c")
    world.records["tok:jti-x::"] = _reads("r1")
    got = await _label()
    assert (got.entries, got.token_run_excluded) == ((), ("r1",))
    assert labels.audit_fields(got)["token_run_excluded"] == ["r1"]
    labels.count_stored("memory.set", got)
    assert world.counted == [("count_write_token_run_excluded", "memory.set")]


async def test_audit_fields_name_a_public_clients_bot(world: World) -> None:
    got = await _label(PUBLIC_CLIENT)
    assert (got.writer_kind, got.act) == ("public_client", "sa:app")
    assert labels.audit_fields(got)["act"] == "sa:app"
    delegated = await _label(DELEGATED, labels=())
    assert delegated.act == "" and "act" not in labels.audit_fields(delegated)


async def test_a_working_namespace_passes_on_its_default_label_to_its_bot(world: World) -> None:
    world.working["w"] = (("x",), ("k",))
    assert await run_reads._entries(ORG, {"w"}, bot="x") == [ServedEntry("k", 0)]
    assert await run_reads._entries(ORG, {"w"}, bot="y") == [
        ServedEntry("k", 0),
        ServedEntry("w", 0),
    ]
    world.working["w"] = (("x",), ())
    assert await run_reads._entries(ORG, {"w"}, bot="x") == [ServedEntry("w", 0)]
    assert run_reads.working_bot(BOT) == "x" == run_reads.working_bot(DELEGATED)
    assert run_reads.working_bot(PERSON) == "" == run_reads.working_bot(None)


def test_a_person_entry_row_names_its_person_for_erasure() -> None:
    def subjects(namespace: str) -> list[str]:
        return subjects_of(
            user_id="-", actor="sa:x", family="sa:x", principal_set="sa:x||", namespace=namespace
        )

    assert subjects("user:P1/sa:x") == ["p1", "sa:x"] == subjects("user:p1")
    # With the `#0` an older build's write appends to a person entry.
    assert subjects("user:P1/sa:x#0") == ["p1", "sa:x"] == subjects("user:p1#0")
    assert subjects("r1") == ["sa:x"]
