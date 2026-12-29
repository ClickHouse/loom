"""The admission arm of the documents load test (`bench/documents_scale_admission.py`): its
checks before the base schedule, its setup (the group, its evidence, the bot and its
enrolment), its judging, and the observed setup's teardown after it. No server, no store,
no spend: requests go to a fake transport, and the in-process writes are recorded."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import time
import urllib.parse
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import jwt
import pytest

from bench import documents_scale as ds
from bench import documents_scale_admission as dsa
from bench import documents_scale_arms as arms
from bench import documents_scale_load as dsl
from bench import documents_scale_observed as dso
from bench import notion_upstream as nu

BASE = "http://bench"
TOKEN_ENDPOINT = f"{BASE}/oauth/token"
SMALL: dict[str, Any] = {"presenters": 400, "items": 20_000, "access_sets": 40, "team_size": 20}
Answer = Callable[[httpx.Request, dict[str, Any]], httpx.Response]


def _w() -> dso.ObservedWorkload:
    return dso.ObservedWorkload(**SMALL)


@dataclass
class _Sent:
    path: str
    body: dict[str, Any]
    headers: dict[str, str]


@dataclass
class _Run:
    """An `ArmRun` over a fake transport, with what the load test's arm loop reads."""

    transport: httpx.AsyncBaseTransport | None = None
    held: dict[str, Any] = field(default_factory=dict)
    idp: Any = None
    ch: Any = None
    org: str = ds.ORG
    base_url: str = BASE
    admin: dict[str, str] = field(default_factory=lambda: {"Authorization": "Bearer admin"})
    windows: list[str] = field(default_factory=list)
    plan: Any = field(default_factory=lambda: SimpleNamespace(spend_cap_usd=100.0))
    spent_usd: float = 0.0

    def entry_rate(self, entry: str) -> float:
        return 0.0

    async def mix_window(self, name: str, seconds: float, extra: Any) -> Any:
        self.windows.append(name)
        return arms.MixWindow(name, {"verdict": {"verdict": "pass"}}), await extra()


def _transport(answer: Answer, seen: list[_Sent]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            body = dict(urllib.parse.parse_qsl(request.content.decode()))
        seen.append(_Sent(request.url.path, body, dict(request.headers)))
        return answer(request, body)

    return httpx.MockTransport(handle)


def _settings(least: int, most: int) -> Answer:
    """`settings.list` answering the admission bounds; every other call served."""
    values = {dsa.MIN_MEMBERS: least, dsa.MAX_MEMBERS: most}

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == "/v1/admin/settings.list":
            name = body["prefix"]
            return httpx.Response(200, json={"settings": [{"name": name, "value": values[name]}]})
        return httpx.Response(200, json={})

    return answer


def _hits(items: list[int]) -> dict[str, Any]:
    return {"knowledge": {"results": [{"source_uri": f"{nu.page_url(i)}#s1"} for i in items]}}


def _item_of(query: str) -> int:
    """The item whose title is `query` (`dso.item_title`)."""
    return int(query.rsplit("obs", 1)[1])


# --- the checks before the base schedule --------------------------------------------------


def test_a_group_of_the_readers_number_lies_within_the_deployments_bounds() -> None:
    outside = "a group of {} lies outside {} 2 and {} 500"
    assert dsa.members_refusal(1, 2, 500) == outside.format(1, dsa.MIN_MEMBERS, dsa.MAX_MEMBERS)
    assert dsa.members_refusal(50, 2, 500) is None
    assert dsa.members_refusal(501, 2, 500) == outside.format(501, dsa.MIN_MEMBERS, dsa.MAX_MEMBERS)
    assert dsa.MEMBERS == len(_w().sampled()[0]) == 50


async def test_the_bounds_are_read_from_the_deployment_and_a_group_past_them_withholds() -> None:
    seen: list[_Sent] = []
    run = _Run(transport=_transport(_settings(2, 50), seen))
    assert await dsa._preflight(run, None) is None  # type: ignore[arg-type]
    [probe] = [s for s in seen if s.path == f"/v1/{dsa.UPDATE}"]
    assert probe.body == {
        "org": ds.ORG,
        "namespace": dso.OBS_NS,
        "name": dso.SOURCE_NAME,
        "audience_admission": [],
        "dry_run": True,
    }
    assert probe.headers["authorization"] == "Bearer admin"

    seen.clear()
    run = _Run(transport=_transport(_settings(2, 40), seen))
    why = await dsa._preflight(run, None)  # type: ignore[arg-type]
    assert why == f"a group of 50 lies outside {dsa.MIN_MEMBERS} 2 and {dsa.MAX_MEMBERS} 40"
    assert [s.path for s in seen] == ["/v1/admin/settings.list"] * 2


@pytest.mark.parametrize(
    ("status", "answer", "said"),
    [
        (404, {"detail": {"code": "UNKNOWN_OP"}}, f"the build has no {dsa.UPDATE}"),
        (
            422,
            {"detail": {"code": "VALIDATION_FAILED", "errors": [{"loc": ["body", "audience_admission"]}]}},
            "the build refuses audience_admission",
        ),
        (200, {"ignored_args": ["audience_admission"]}, "the build ignores audience_admission"),
        # No source yet: the build serves the field.
        (404, {"detail": {"code": "NOT_FOUND", "message": "no source"}}, None),
    ],
)  # fmt: skip
async def test_a_build_without_audience_admission_withholds_the_arm_as_not_built(
    status: int, answer: dict[str, Any], said: str | None
) -> None:
    bounds = _settings(2, 50)

    def served(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == f"/v1/{dsa.UPDATE}":
            return httpx.Response(status, json=answer)
        return bounds(request, body)

    assert await dsa._preflight(_Run(transport=_transport(served, [])), None) == said  # type: ignore[arg-type]


# --- the judging --------------------------------------------------------------------------


def _pair(i: int, bot: list[int], person: list[int]) -> tuple[int, arms.Sent, arms.Sent]:
    return (
        i,
        arms.Sent(10.0, httpx.Response(200, json=_hits(bot))),
        arms.Sent(5.0, httpx.Response(200, json=_hits(person))),
    )


def _paired(sent: list[tuple[int, arms.Sent, arms.Sent]], delta: float) -> arms.Paired:
    return arms.Paired(10.0 + delta, 10.0, delta, len(sent), 0, 0, len(sent), tuple(sent))


def test_the_arm_judges_the_p95_admission_adds_what_the_bot_is_served_and_empty_answers() -> None:
    w = _w()
    readers = list(w.sampled()[0])
    shared = dsa.shared_items(w, readers)
    assert shared and all(w.lists(p, i) for i in shared[:50] for p in readers)
    admitted = set(shared).__contains__
    lacking = next(i for i in w.listing(readers[0]) if not admitted(i))
    assert not all(w.lists(p, lacking) for p in readers)

    def misses(sent: list[Any], delta: float) -> list[str]:
        return dsa.judge_admission(_paired(sent, delta), admitted)[1]

    ok = [_pair(0, shared[:2], shared[:2])]
    assert misses(ok, 199.0) == []
    assert misses(ok, 201.0) == ["admission adds 201.0 ms at p95 > 200 ms"]
    assert misses([_pair(0, [shared[0], lacking], shared[:1])], 0.0) == [
        "admission served an item a member's listing lacks: 1"
    ]
    assert misses([_pair(0, [], shared[:1]), *ok], 0.0) == [
        "admission not applied: bot searches with no hit: 1"
    ]
    figures, _ = dsa.judge_admission(_paired([_pair(0, [], shared[:1]), *ok], 0.0), admitted)
    assert (figures["bot_hits"], figures["no_hit"], figures["served_outside"]) == (2, 1, 0)


def test_a_side_with_no_call_answered_fails_the_arm() -> None:
    shed = arms.Sent(10.0, httpx.Response(503, json={"detail": {"code": "OVERLOADED"}}))
    person = arms.Sent(5.0, httpx.Response(200, json=_hits([20])))
    paired = arms.Paired.of([(0, shed, person), (1, shed, person)])
    assert dsa.judge_admission(paired, lambda item: True)[1] == [
        "bot searches: none of 2 calls was answered",
        "no pair was answered on both sides",
    ]

    # Each side answers, under 1% errors as 429s are none, but never in the same pair.
    limited = arms.Sent(1.0, httpx.Response(429, json={"detail": {"code": "RATE_LIMITED"}}))
    bot = arms.Sent(10.0, httpx.Response(200, json=_hits([20])))
    paired = arms.Paired.of([(0, bot, limited), (1, limited, person)])
    assert (paired.errors_a, paired.errors_b, paired.judged) == (0, 0, 0)
    figures, misses = dsa.judge_admission(paired, lambda item: True)
    assert misses == ["no pair was answered on both sides"]
    assert (figures["judged"], figures["delta_ms"]) == (0, 0.0)


# --- the setup and the window -------------------------------------------------------------


@dataclass
class _World:
    """The arm on a fake deployment: every request recorded (`seen`), with the in-process
    writes in `order` beside them."""

    monkeypatch: pytest.MonkeyPatch
    w: dso.ObservedWorkload = field(default_factory=_w)
    seen: list[_Sent] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    evidence: list[list[dict[str, Any]]] = field(default_factory=list)
    built: int = 0  # membership rows the source's row builder made
    groups: list[tuple[dict[str, Any], str]] = field(default_factory=list)
    exchanges: int = 0
    stored: list[dict[str, Any]] | None = None  # what a confirm answers stored; None: as sent
    expires_in: int = 3_600
    # What the dry run counts presenting with a fresh listing: the members, the accountable.
    presenting: tuple[int | None, bool] = (50, True)
    warnings: list[str] = field(default_factory=list)  # what the dry run warns of
    refused: set[str] = field(default_factory=set)  # grant subjects and paths answered 403
    asked: list[list[str]] = field(default_factory=list)  # the persons of each presenter read
    # The rows a reader presenting again reads with no listing before the pass lists them.
    unlisted_reads: int = 1
    stopped: set[int] = field(default_factory=set, init=False)  # the second reader, at first
    unlisted: dict[int, int] = field(default_factory=dict)
    deleted_version: int = field(default_factory=lambda: time.time_ns() + 10**12)
    keys: tuple[bytes, bytes] = field(default_factory=lambda: _key())
    held: dso.Held = field(init=False)

    def __post_init__(self) -> None:
        from server.auth import grant_claims
        from server.core import pg
        from server.identity.app import scim_groups
        from server.knowledge.store import group_members, presenters

        self.held = held = dso.Held(self.w, _upstream(self.w))
        held.source_id, held.mirror, held.notice_version = "s1", "acl-mirror", 3
        held.cadence_s, held.set_up = 1_800, True
        people, admin = arms.People(_Run()), arms.People(_Run())
        for p in range(self.w.presenters):
            email = self.w.email(p)
            people.subjects[email] = f"sub-{p}"
            people.sessions[email] = arms.Session(f"tok-{p}", time.time() + 3_600, f"sub-{p}")
        admin.sessions[dso.ADMIN_EMAIL] = arms.Session("tok-admin", time.time() + 3_600, "s")
        held.people, held.admin = people, admin
        self.stopped = {self.readers[1]}

        def row(org: str, source_id: str, p: int) -> Any:
            stored = presenters.presenter_row(
                org, dso.OBS_NS, source_id, f"sub-{p}", connection_id=f"k{p}",
                consented_at=datetime.now(UTC), notice_version=3, version=1,
                state="stopped" if p in self.stopped else "presenting",
            )  # fmt: skip
            if p in self.stopped:
                return stored
            if self.unlisted.get(p, 0) > 0:
                self.unlisted[p] -= 1
                return stored
            listed = datetime.now(UTC) - timedelta(minutes=5)
            return dataclasses.replace(
                stored, complete_pass="pass-1", last_complete_listing_at=listed
            )

        async def people_rows(org: str, source_id: str, persons: Any, **kw: Any) -> list[Any]:
            self.order.append("presenters")
            self.asked.append(sorted(persons))
            return [row(org, source_id, p) for p in self.readers if f"sub-{p}" in persons]

        @contextlib.asynccontextmanager
        async def held_claim(org: str, group_id: str) -> AsyncIterator[None]:
            self.order.append(f"claim:{group_id}")
            yield

        async def no_group(org: str, group_id: str) -> None:
            return None

        async def stored_version(org: str, group_id: str) -> int:
            return self.deleted_version

        async def write_group(row: dict[str, Any], *, event: str, actor: str) -> None:
            self.groups.append((row, event))

        versions = iter(range(10, 100))

        async def version_for(org: str, mirror: str, source_id: str, **kw: Any) -> int:
            return next(versions)

        built = group_members.membership_row

        def membership_row(*a: Any, **kw: Any) -> dict[str, Any]:
            self.built += 1
            return built(*a, **kw)

        async def insert(rows: list[dict[str, Any]], **kw: Any) -> None:
            self.order.append("evidence")
            self.evidence.append(rows)

        @contextlib.asynccontextmanager
        async def stores() -> AsyncIterator[None]:
            yield

        async def versions_read() -> list[Any]:
            return []

        m = self.monkeypatch
        m.setattr(presenters, "people_rows", people_rows)
        m.setattr(pg, "enabled", lambda: False)
        m.setattr(scim_groups, "_stored_version", stored_version)
        m.setattr(grant_claims, "group_change", held_claim)
        m.setattr(scim_groups, "fetch_group", no_group)
        m.setattr(scim_groups, "_write", write_group)
        m.setattr(group_members, "version_for", version_for)
        m.setattr(group_members, "membership_row", membership_row)
        m.setattr(group_members, "insert", insert)
        m.setattr(dso, "server_stores", stores)
        m.setattr(dso, "server_versions", versions_read)
        m.setattr(dso, "PAIRS", 4)
        m.setattr(dso, "PAIR_RATE", 1_000.0)
        m.setattr(dso, "POLL_S", 0.0)

    @property
    def readers(self) -> list[int]:
        return list(self.w.sampled()[0])

    @property
    def accountable(self) -> str:
        return self.w.email(self.readers[0])

    def run(self) -> _Run:
        return _Run(transport=_transport(self.answer, self.seen), held={dso.NAME: self.held})

    def answer(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        path = request.url.path
        self.order.append(path)
        if path in self.refused or body.get("subject") in self.refused:
            return httpx.Response(403, json={"detail": {"code": "FORBIDDEN", "message": "no"}})
        if path == "/v1/knowledge.source.presenter_set" and body["present"]:
            p = int(request.headers["authorization"].removeprefix("Bearer tok-"))
            self.stopped.discard(p)
            self.unlisted[p] = self.unlisted_reads
        if path == "/v1/admin/bots.create":
            made = {"private_key_pem": self.keys[0].decode(), "subject": f"sa:{dsa.BOT}"}
            return httpx.Response(200, json=made)
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(200, json={"issuer": BASE, "token_endpoint": TOKEN_ENDPOINT})
        if path == "/oauth/token":
            claims = jwt.decode(
                body["client_assertion"],
                self.keys[1],
                algorithms=["ES256"],
                audience=TOKEN_ENDPOINT,
            )
            assert claims["iss"] == claims["sub"] == body["client_id"] == dsa.BOT
            assert body["grant_type"] == "client_credentials"
            self.exchanges += 1
            return httpx.Response(
                200, json={"access_token": "tok-bot", "expires_in": self.expires_in}
            )
        if path == f"/v1/{dsa.UPDATE}":
            sent = body["audience_admission"]
            if body.get("dry_run"):
                preview = {
                    **sent[0]["bindings"][0],
                    "bot": dsa.BOT,
                    "members": 50,
                    "members_within_bounds": True,
                    "members_presenting": self.presenting[0],
                    "accountable_presenting": self.presenting[1],
                    "items": 9,
                    "items_admitted": 7,
                    "warnings": self.warnings,
                }
                admission = {"bindings": [preview], "preview_sha256": "sha-1"}
                return httpx.Response(200, json={"audience_admission": admission})
            stored = sent if self.stored is None else self.stored
            return httpx.Response(200, json={"audience_admission": {"enrolments": stored}})
        if path == "/v1/search.query":
            return httpx.Response(200, json=_hits([_item_of(body["query"])]))
        return httpx.Response(200, json={})  # fmt: skip

    def sent(self, path: str) -> list[_Sent]:
        return [s for s in self.seen if s.path == path]


def _key() -> tuple[bytes, bytes]:
    from server.auth import machines

    return machines.generate_key()


def _upstream(w: dso.ObservedWorkload) -> nu.NotionUpstream:
    return nu.NotionUpstream(
        w, lambda i: dso.item_text(w.seed, i), integration_token=dso.INTEGRATION_TOKEN
    )


async def test_the_arm_binds_the_bot_to_the_readers_and_measures_each_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    run = world.run()
    row = await dsa.measure_admission(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "pass", row
    assert run.windows == [dsa.NAME]
    emails = sorted(world.w.email(p) for p in world.readers)

    # The stopped reader presents again, from their own session, and the group is written
    # once the source's pass lists them: the third read of the readers' rows.
    [present] = world.sent("/v1/knowledge.source.presenter_set")
    assert present.body["present"] is True
    assert present.headers["authorization"] == f"Bearer tok-{world.readers[1]}"
    reads = [i for i, x in enumerate(world.order) if x == "presenters"]
    assert len(reads) == 3
    assert world.asked == [sorted(f"sub-{p}" for p in world.readers)] * 3
    assert reads[0] < world.order.index(present.path) < reads[2]
    assert reads[2] < world.order.index(f"claim:{dsa.GROUP_ID}")

    # The group holds each reader as the end-user principal the group route stores, above
    # a deleted group's version, and the group and the bot each read the collection by a
    # grant the admin token sends.
    [(group, event)] = world.groups
    assert group["group_id"] == dsa.GROUP_ID and event == "scim.group_created"
    assert group["version"] == world.deleted_version + 1
    assert group["members"] == [f"user:{e}" for e in emails]
    grants = world.sent("/v1/grants.create")
    assert [g.body for g in grants] == [
        {"org": ds.ORG, "namespace": dso.OBS_NS, "subject": subject, "role": "viewer"}
        for subject in (dsa.AUDIENCE, f"sa:{dsa.BOT}")
    ]
    assert {g.headers["authorization"] for g in grants} == {"Bearer admin"}
    assert world.order.index("/v1/admin/bots.create") < world.order.index("/v1/grants.create")

    # The evidence names exactly the readers' addresses, through the source's row
    # builder, and is written again after the confirm and before the first search.
    assert world.built == len(world.evidence) == 2
    [first], [again] = world.evidence
    for row_ in (first, again):
        assert (row_["namespace"], row_["source_id"], row_["group"]) == (
            "acl-mirror", "s1", dsa.GROUP_ID
        )  # fmt: skip
        assert row_["members"] == emails and not row_["deleted"]
        assert row_["read_at"] <= datetime.now(UTC) - timedelta(seconds=dsa.EVIDENCE_LEAD_S)
    assert again["version"] > first["version"]
    confirm_at = max(i for i, x in enumerate(world.order) if x == f"/v1/{dsa.UPDATE}")
    evidence_at = [i for i, x in enumerate(world.order) if x == "evidence"]
    assert evidence_at[0] < confirm_at < evidence_at[1] < world.order.index("/v1/search.query")

    # The enrolment: a dry run, then the same call with its hash, by the collection admin.
    dry, confirm = world.sent(f"/v1/{dsa.UPDATE}")
    sent = {
        "org": ds.ORG,
        "namespace": dso.OBS_NS,
        "name": dso.SOURCE_NAME,
        "audience_admission": dsa.enrolment(world.accountable),
    }
    assert dry.body == {**sent, "dry_run": True}
    assert confirm.body == {**sent, "preview_sha256": "sha-1"}
    assert {dry.headers["authorization"], confirm.headers["authorization"]} == {"Bearer tok-admin"}
    assert dsa.enrolment(world.accountable)[0]["bindings"] == [
        {"group": dsa.AUDIENCE, "host_enforced": True, "accountable": world.accountable}
    ]

    # The bot: registered with a new key reading the collection, one token for the window.
    [made] = world.sent("/v1/admin/bots.create")
    assert made.body == {
        "org": ds.ORG,
        "name": dsa.BOT,
        "namespace_roles": [f"{dso.OBS_NS}=viewer"],
        "generate_key": True,
        "replace": True,
    }
    assert world.exchanges == 1

    # One search of the bot's before the window, then each pair: the bot under the
    # audience, the accountable person on their own session, the same query, an item
    # every reader lists.
    probe, *searches = world.sent("/v1/search.query")
    assert probe.headers["authorization"] == "Bearer tok-bot"
    assert probe.headers["x-request-id"] == f"obs-{dsa.NAME}-probe-1"
    assert probe.body["audience"] == dsa.AUDIENCE
    bot = [s for s in searches if s.headers["authorization"] == "Bearer tok-bot"]
    person = [s for s in searches if s not in bot]
    assert len(bot) == len(person) == dso.PAIRS
    assert {s.body["audience"] for s in bot} == {dsa.AUDIENCE}
    assert all("audience" not in s.body for s in person)
    assert {s.headers["authorization"] for s in person} == {f"Bearer tok-{world.readers[0]}"}
    assert sorted(s.body["query"] for s in bot) == sorted(s.body["query"] for s in person)
    shared = set(dsa.shared_items(world.w, world.readers))
    assert all(_item_of(s.body["query"]) in shared for s in bot)

    # No SCIM call, and the bot writes nothing.
    assert not [s for s in world.seen if s.path.startswith("/scim/v2")]
    assert {s.path for s in world.seen if s.headers.get("authorization") == "Bearer tok-bot"} == {
        "/v1/search.query"
    }
    measured = row["measured"]
    assert measured["dry_run"]["members"] == 50 and measured["dry_run"]["items_admitted"] == 7
    assert (measured["members"], measured["pairs"], measured["no_hit"]) == (50, dso.PAIRS, 0)


async def test_a_confirm_that_stores_no_binding_withholds_the_arm_before_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, stored=[])
    run = world.run()
    row = await dsa.measure_admission(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "withheld"
    assert (
        row["reason"] == f"the enrolment's confirm stores no binding of {dsa.BOT} to {dsa.AUDIENCE}"
    )
    assert run.windows == [] and not world.sent("/v1/search.query")
    assert world.order.count("evidence") == 1


@pytest.mark.parametrize(
    ("presenting", "warnings", "said"),
    [
        ((49, True), ["members_not_presenting"], "49 of 50 and accountable_presenting True, warning members_not_presenting"),
        ((50, False), [], "50 of 50 and accountable_presenting False"),
        # Group evidence that does not resolve: the reason names the group, not presenters.
        ((None, True), ["group_unresolved", "items_uncounted"], "None of 50 and accountable_presenting True, warning group_unresolved, items_uncounted"),
    ],
)  # fmt: skip
async def test_a_dry_run_counting_a_reader_not_presenting_withholds_before_the_confirm(
    monkeypatch: pytest.MonkeyPatch,
    presenting: tuple[int | None, bool],
    warnings: list[str],
    said: str,
) -> None:
    world = _World(monkeypatch, presenting=presenting, warnings=warnings)
    run = world.run()
    row = await dsa.measure_admission(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "withheld"
    assert row["reason"] == f"the enrolment's dry run counts members_presenting {said}"
    [dry] = world.sent(f"/v1/{dsa.UPDATE}")
    assert dry.body["dry_run"] is True
    assert run.windows == [] and not world.sent("/v1/search.query")
    assert world.order.count("evidence") == 1


async def test_a_refused_bot_grant_withholds_the_arm_before_the_enrolment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, refused={f"sa:{dsa.BOT}"})
    run = world.run()
    row = await dsa.measure_admission(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "withheld"
    assert row["reason"] == (
        f"grants.create of viewer on {dso.OBS_NS} for sa:{dsa.BOT} answered 403:FORBIDDEN"
    )
    assert not world.sent(f"/v1/{dsa.UPDATE}") and world.evidence == [] and run.windows == []


async def test_a_refused_bot_search_before_the_window_withholds_the_arm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, refused={"/v1/search.query"})
    run = world.run()
    row = await dsa.measure_admission(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "withheld"
    assert row["reason"] == f"the bot's search under {dsa.AUDIENCE} answered 403:FORBIDDEN: no"
    assert len(world.sent("/v1/search.query")) == 1 and run.windows == []
    assert len(world.sent(f"/v1/{dsa.UPDATE}")) == 2 and world.order.count("evidence") == 2


async def test_a_reader_presenting_again_and_never_listed_withholds_before_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, unlisted_reads=1_000)
    monkeypatch.setattr(dsa, "LISTED_MAX_S", -1)
    run = world.run()
    row = await dsa.measure_admission(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "withheld"
    assert row["reason"] == "readers with no complete listing after -1 s: 1"
    assert len(world.sent("/v1/knowledge.source.presenter_set")) == 1
    assert world.groups == [] and world.evidence == [] and run.windows == []


async def test_a_refused_enrolment_withholds_the_arm_naming_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)
    served = world.answer

    def refused(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == f"/v1/{dsa.UPDATE}":
            detail = {"code": "VALIDATION_FAILED", "message": "no active bot in the org"}
            return httpx.Response(422, json={"detail": detail})
        return served(request, body)

    run = _Run(transport=_transport(refused, world.seen), held={dso.NAME: world.held})
    row = await dsa.measure_admission(run, None)  # type: ignore[arg-type]
    assert row["reason"] == (
        f"{dsa.UPDATE} answered 422:VALIDATION_FAILED: no active bot in the org"
    )
    assert run.windows == [] and len(world.sent(f"/v1/{dsa.UPDATE}")) == 1


async def test_the_bots_token_is_exchanged_again_near_its_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, expires_in=60)
    bot = dsa.Bot(world.run(), world.keys[0].decode(), f"sa:{dsa.BOT}")
    assert await bot.headers() == await bot.headers() == {"Authorization": "Bearer tok-bot"}
    assert world.exchanges == 2


async def test_the_teardown_after_the_arm_sends_the_observed_setups_calls_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch)

    async def set_up(run: Any, args: Any) -> str | None:
        return None

    assert dsa.ADMISSION_ARM.shared is dso.OBSERVED
    shared = dataclasses.replace(dso.OBSERVED, setup=set_up)
    arm = dataclasses.replace(dsa.ADMISSION_ARM, shared=shared)
    monkeypatch.setattr(dsl, "ARMS", {"admission": arm})
    argv = ["--size", "fifth", "--tokens", "t", "--spend-cap-usd", "1", "--observed-teardown"]
    args = dsl.parser().parse_args(argv)
    kept: dict[str, Any] = {}
    run = world.run()
    rows = await dsl.measure_arms(run, args, ["admission"], {}, kept.__setitem__)  # type: ignore[arg-type]
    assert rows["admission"]["verdict"] == "pass"
    last_search = max(i for i, s in enumerate(world.seen) if s.path == "/v1/search.query")
    after = world.seen[last_search + 1 :]
    assert {s.path for s in after} == {"/v1/knowledge.source.remove", "/v1/grants.revoke"}
    revoked = sorted(s.body["subject"] for s in after if s.path == "/v1/grants.revoke")
    assert revoked == sorted(world.w.email(p) for p in range(world.w.presenters))
    assert kept["teardown.observed"]["source_removed"] is True
