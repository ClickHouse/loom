"""The admission arm of the documents load test (`documents_scale_load --arms admission`).

A bot enrolled on the observed source (`bench/documents_scale_observed.py`) and bound to a
group audience of the source's reading presenters reads the source's items under that
audience, and the arm measures what audience admission adds to each read. Under the load
mix at the design rate it sends `PAIRS` paired `search.query` calls over the source's
collection, `PAIR_RATE` calls a second: the bot's under the audience (a) and the
accountable person's own from their sign-in session (b), the same query in each pair. A
query is the title of an item every reader lists, the items the bot may read under the
audience; the accountable person is a reader too. Without an audience a bot reads no item
of the source, so the person's read of the same item is the baseline. The arm misses when
admission adds more than `ADMISSION_ADDED_P95_MS` to the p95, when a hit of the bot's is
an item a reader's listing lacks, when a call of the bot's answers no hit at all, which
is admission not applied, and, as the load mix judges an entry, when either side has no
call answered or too many failing.

Setup, before the window, on the source and people of the observed setup (`OBSERVED`),
which the arm shares with the observed and recheck arms:

- each reader presents on the source with a complete listing, as admission counts a
  member only then: one the source holds as stopped presents again, and the arm waits for
  the listing the source's pass gives them;
- the group `GROUP_ID`. A request names a group audience only when the org holds the
  group live with a member, and a group audience reads the shared collections its grants
  name, so the group holds the readers' accounts, written in the bench process through
  the server's own group row builder and writer, and holds `viewer` on the collection.
  Admission resolves its members from the source's group evidence: a membership row
  naming the readers' verified addresses, written through the source's membership row
  builder, and written again right before the window, so it is fresh for the window;
- the bot `BOT`, registered with a new key, reading on the token its key's assertion is
  exchanged for, and holding `viewer` on the collection: a collection opens to its grants
  alone, and the bot's `namespace_roles` only cap its token;
- its enrolment, by the collection admin's session over HTTP: `knowledge.source.update`
  with `audience_admission` binding the bot to the group, host-enforced, the first reader
  accountable, sent as a dry run and then with the dry run's `preview_sha256`. A dry run
  that does not count every member and the accountable person presenting with a fresh
  listing, or a confirm whose answer does not hold the binding, withholds the arm;
- one search of the bot's under the audience after the group evidence is written again:
  a refusal is a gap in the setup and withholds the arm rather than failing it in the
  window. An answer with no hit is left to the window, which judges it.

The bot writes nothing in the window. The enrolment is an option of the source, so the
observed setup's teardown, which removes the source, removes it too; the bot and the
group stay in the bench org, as every bench person does.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import httpx
import jwt

from bench import documents_scale_observed as dso
from bench.documents_scale_arms import (
    RENEW_S,
    Arm,
    ArmResult,
    ArmRun,
    Paired,
    PeopleRefused,
    Session,
    call_misses,
    client,
    grants_call,
    paired_delta,
    probe_built,
    withheld_row,
)
from bench.scale_load import answer_of, call_outcome, unbuilt

if TYPE_CHECKING:
    from server.knowledge.store.presenters import PresenterRow

ADMISSION_ADDED_P95_MS: Final = 200  # what admission may add to a read's p95 for 50 members
NAME: Final = "admission"
GROUP_ID: Final = "obs-readers"
AUDIENCE: Final = f"group:{GROUP_ID}"
BOT: Final = "obs-admission-bot"
MEMBERS: Final = dso.SAMPLED // 2  # the group: the reading presenters
MIN_MEMBERS: Final = "knowledge_audience_admission_min_members"
MAX_MEMBERS: Final = "knowledge_audience_admission_max_members"
UPDATE: Final = "knowledge.source.update"
ASSERTION_TYPE: Final = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
ASSERTION_S: Final = 120  # how long the bot's key assertion is good for
GROUP_ACTOR: Final = "bench"  # who the audit names as the group's writer
# How long a reader presenting again is waited for until the source's pass lists them.
LISTED_MAX_S: Final = dso.PRESENTING_READABLE_P95_S
# The group evidence says it was read this long ago: a replica whose clock trails the
# bench host's by less reads it as fresh, and the window ends well within its bound.
EVIDENCE_LEAD_S: Final = 60
# What the arm keeps of the dry run's preview of its binding.
COUNTS: Final = (
    "members",
    "members_within_bounds",
    "members_presenting",
    "accountable_presenting",
    "items",
    "items_admitted",
    "items_members",
    "items_accountable",
    "warnings",
)

Row = dict[str, Any]


def members_refusal(members: int, least: int, most: int) -> str | None:
    """Why a group of `members` admits nothing on the deployment, whose bindings admit a
    group of `least` to `most` members; None within them."""
    if least <= members <= most:
        return None
    return f"a group of {members} lies outside {MIN_MEMBERS} {least} and {MAX_MEMBERS} {most}"


async def _preflight(run: ArmRun, args: argparse.Namespace) -> str | None:
    """Writing nothing: the deployment binds a group of the readers' number, as
    `settings.list` answers its bounds, and the build takes `audience_admission`, asked
    as a dry run that enrols nobody."""
    bounds: list[int] = []
    for name in (MIN_MEMBERS, MAX_MEMBERS):
        try:
            bounds.append(int(await dso.setting_of(run, name)))
        except (httpx.HTTPError, LookupError, TypeError, ValueError) as e:
            return f"{name} unread: {e}"
    if why := members_refusal(MEMBERS, *bounds):
        return why
    body = {
        "org": run.org,
        "namespace": dso.OBS_NS,
        "name": dso.SOURCE_NAME,
        "audience_admission": [],
        "dry_run": True,
    }
    async with client(run, run.admin) as http:
        return await probe_built(http, UPDATE, body, ("audience_admission",))


def shared_items(w: dso.ObservedWorkload, readers: Sequence[int]) -> list[int]:
    """The items every reader lists, ascending: what the bot reads under the group."""
    first, *rest = readers
    return [i for i in w.listing(first) if all(w.lists(p, i) for p in rest)]


def enrolment(accountable: str) -> list[dict[str, Any]]:
    """The bot bound to the group, host-enforced, with `accountable` answering for it."""
    binding = {"group": AUDIENCE, "host_enforced": True, "accountable": accountable}
    return [{"bot": BOT, "bindings": [binding]}]


def _bound(binding: Mapping[str, Any]) -> bool:
    return binding.get("group") == AUDIENCE and binding.get("host_enforced") is True


def granted(answer: Mapping[str, Any]) -> bool:
    """Whether a confirm's answer stores the bot bound to the group, host-enforced."""
    stored = (answer.get("audience_admission") or {}).get("enrolments") or []
    return any(
        e.get("bot") == BOT and any(_bound(b) for b in e.get("bindings") or [])
        for e in stored
        if isinstance(e, dict)
    )


def dry_run_counts(answer: Mapping[str, Any]) -> dict[str, Any]:
    """The dry run's counts of the binding (`COUNTS`), {} when it previews none."""
    for b in (answer.get("audience_admission") or {}).get("bindings") or []:
        if isinstance(b, dict) and b.get("bot") == BOT and _bound(b):
            return {k: b.get(k) for k in COUNTS}
    return {}


def presenting_refusal(counts: Mapping[str, Any]) -> str | None:
    """Why the dry run's counts of the binding (`dry_run_counts`) show reads the bot would
    not be served: admission serves a copy only while every member and the accountable
    person present with a fresh listing. None when they all do."""
    if not counts:
        return f"the enrolment's dry run previews no binding of {BOT} to {AUDIENCE}"
    members, accountable = counts["members_presenting"], counts["accountable_presenting"]
    if members == MEMBERS and accountable is True:
        return None
    why = (
        f"the enrolment's dry run counts members_presenting {members} of {MEMBERS} and "
        f"accountable_presenting {accountable}"
    )
    # A group whose evidence does not resolve counts no member presenting, which the
    # warnings name (`group_unresolved`), so the reason points at the group.
    if warnings := counts["warnings"]:
        why += f", warning {', '.join(warnings)}"
    return why


def _refused(r: httpx.Response) -> str:
    """Why an enrolment call did not serve: a build that does not take the field, or its
    refusal; '' when it served."""
    if why := unbuilt(UPDATE, call_outcome(r), answer_of(r), ("audience_admission",)):
        return why
    return "" if r.is_success else f"{UPDATE} answered {dso.refusal(r)}"


async def enrol(run: ArmRun, held: dso.Held, accountable: str) -> dict[str, Any] | str:
    """The bot enrolled by the collection admin's session over HTTP: the dry run, then the
    same call with its `preview_sha256`. The dry run's counts of the binding, or why the
    arm cannot run: a build without the field, a refusal, a dry run that counts a member
    or the accountable person not presenting (`presenting_refusal`), sent no confirm, or a
    confirm whose answer does not store the binding."""
    assert held.admin is not None
    body = {
        "org": run.org,
        "namespace": dso.OBS_NS,
        "name": dso.SOURCE_NAME,
        "audience_admission": enrolment(accountable),
    }
    async with client(run, await held.admin.headers(dso.ADMIN_EMAIL)) as http:

        async def send(sent: dict[str, Any]) -> httpx.Response:
            headers = dso.request_headers(held, NAME, "enrol")
            return await http.post(f"/v1/{UPDATE}", json=sent, headers=headers)

        dry = await send({**body, "dry_run": True})
        if why := _refused(dry):
            return why
        preview = answer_of(dry)
        counts = dry_run_counts(preview)
        if absent := presenting_refusal(counts):
            return absent
        sha = (preview.get("audience_admission") or {}).get("preview_sha256") or ""
        confirm = await send({**body, "preview_sha256": sha})
    if why := _refused(confirm):
        return why
    if not granted(answer_of(confirm)):
        return f"the enrolment's confirm stores no binding of {BOT} to {AUDIENCE}"
    return counts


@dataclass
class Bot:
    """The bot's key and its token, exchanged again within `RENEW_S` of its expiry. Not
    the SDK's `loom.machine.MachineLogin`, which sends with module-level `httpx` and so
    not through the bench's client and its transport (`client`)."""

    run: ArmRun
    key_pem: str
    subject: str
    session: Session | None = None

    async def headers(self) -> dict[str, str]:
        if self.session is None or self.session.expires_at - time.time() <= RENEW_S:
            self.session = await bot_session(self.run, self.key_pem, self.subject)
        return {"Authorization": f"Bearer {self.session.token}"}


async def register_bot(run: ArmRun) -> Bot:
    """The bot, its token capped at `viewer` on the collection, registered with a new key
    on every run: a replace ends the tokens of the key an earlier run held."""
    body = {
        "org": run.org,
        "name": BOT,
        "namespace_roles": [f"{dso.OBS_NS}=viewer"],
        "generate_key": True,
        "replace": True,
    }
    async with client(run, run.admin) as http:
        r = await http.post("/v1/admin/bots.create", json=body)
    made = answer_of(r)
    key = made.get("private_key_pem")
    if not r.is_success or not isinstance(key, str) or not key:
        raise PeopleRefused(f"/v1/admin/bots.create answered {dso.refusal(r)}")
    return Bot(run, key, made["subject"])


async def bot_session(run: ArmRun, key_pem: str, subject: str) -> Session:
    """The bot's token, as a bot signs in: an assertion of its key, signed for the token
    endpoint the deployment's metadata names, exchanged at /oauth/token. The key is the
    P-256 one `bots.create` generates."""
    async with client(run) as http:
        meta = await http.get("/.well-known/oauth-authorization-server")
        endpoint = str(answer_of(meta).get("token_endpoint") or "")
        if not endpoint:
            raise PeopleRefused(f"the deployment names no token endpoint: {call_outcome(meta)}")
        now = int(time.time())
        claims = {
            "iss": BOT,
            "sub": BOT,
            "aud": endpoint,
            "iat": now,
            "exp": now + ASSERTION_S,
            "jti": uuid.uuid4().hex,
        }
        form = {
            "grant_type": "client_credentials",
            "client_id": BOT,
            "client_assertion_type": ASSERTION_TYPE,
            "client_assertion": jwt.encode(claims, key_pem, algorithm="ES256"),
        }
        r = await http.post("/oauth/token", data=form)
    body = answer_of(r)
    token = body.get("access_token")
    if not r.is_success or not isinstance(token, str) or not token:
        said = body.get("error_description") or body.get("error") or r.text[:300]
        raise PeopleRefused(f"the bot's token exchange answered {r.status_code}: {said}")
    return Session(token, now + float(body.get("expires_in") or 0), subject)


async def grant_viewer(run: ArmRun, subjects: Sequence[str]) -> str | None:
    """`viewer` on the collection for each of `subjects`, sent by the admin token: a
    collection opens to its grants alone. Why one was refused, else None."""
    async with client(run, run.admin) as http:
        for subject in subjects:
            grant = {"org": run.org, "namespace": dso.OBS_NS, "subject": subject, "role": "viewer"}
            r = await grants_call(http, "grants.create", grant)
            if not r.is_success:
                return f"grants.create of viewer for {subject} answered {dso.refusal(r)}"
    return None


async def write_group(org: str, members: Sequence[str]) -> None:
    """The group `GROUP_ID` holding `members`, nothing when it holds them already. Written
    through the group route's row builder and writer, under the group's claim and above
    its stored version, as the route writes it, but with account subjects as members,
    which the route, taking `user:<id>` alone, refuses."""
    from server.auth.grant_claims import group_change
    from server.core import pg
    from server.identity.app import scim_groups

    async with group_change(org, GROUP_ID):
        current = await scim_groups.fetch_group(org, GROUP_ID)
        if current is not None and set(current["members"]) == set(members):
            return
        if current is not None:
            after = int(current["version"])
        else:
            # Above a deleted group of this id; Postgres versions it under the row lock.
            after = 0 if pg.enabled() else await scim_groups._stored_version(org, GROUP_ID)
        row = scim_groups.group_row(
            org,
            GROUP_ID,
            display_name=GROUP_ID,
            external_id="",
            members=list(members),
            created_at=current["created_at"] if current else None,
            after=after,
        )
        event = "scim.group_replaced" if current else "scim.group_created"
        await scim_groups._write(row, event=event, actor=GROUP_ACTOR)


@dataclass(frozen=True)
class _Keyed:
    """The source's key of its membership rows (`group_members.Keyed`)."""

    org: str
    mirror: str
    source_id: str
    name: str


async def write_evidence(run: ArmRun, held: dso.Held, emails: Sequence[str]) -> None:
    """The source's group evidence of the group: its membership row naming `emails`, read
    `EVIDENCE_LEAD_S` ago, one version past every row of the source."""
    from server.knowledge.store import group_members as store

    key = _Keyed(run.org, held.mirror, held.source_id, dso.SOURCE_NAME)
    version = await store.version_for(key.org, key.mirror, key.source_id)
    read_at = datetime.now(UTC) - timedelta(seconds=EVIDENCE_LEAD_S)
    row = store.membership_row(key, GROUP_ID, sorted(emails), read_at, version)
    await store.insert([row])


def _listed(row: PresenterRow | None) -> bool:
    """Whether a presenter row presents with a complete listing."""
    return row is not None and row.state == "presenting" and bool(row.complete_pass)


async def readers_listed(run: ArmRun, held: dso.Held) -> str | None:
    """Each reader presenting with a complete listing: one the source holds as stopped, or
    not at all, presents again, which starts them with none, and the readers' rows are
    read every `dso.POLL_S` until the source's pass lists each, for up to `LISTED_MAX_S`.
    Why one cannot, else None."""
    from server.knowledge.store import presenters as store

    assert held.people is not None
    readers = {held.people.subject(held.workload.email(p)): p for p in held.readers}

    async def rows() -> dict[str, PresenterRow]:
        found = await store.people_rows(run.org, held.source_id, readers.keys())
        return {r.person: r for r in found}

    found = await rows()
    for person, p in readers.items():
        if (row := found.get(person)) is not None and row.state != "stopped":
            continue
        r = await dso.present(run, held, p, True, NAME)
        if not r.is_success:
            email = held.workload.email(p)
            return f"knowledge.source.presenter_set for {email} answered {dso.refusal(r)}"
    deadline = time.monotonic() + LISTED_MAX_S
    while unlisted := [p for person, p in readers.items() if not _listed(found.get(person))]:
        if time.monotonic() > deadline:
            return f"{len(unlisted)} readers have no complete listing after {LISTED_MAX_S:,} s"
        await asyncio.sleep(dso.POLL_S)
        found = await rows()
    return None


async def _set_up(
    run: ArmRun, held: dso.Held, accountable: str
) -> tuple[Bot, dict[str, Any]] | str:
    """The arm's setup (module docstring): the bot and the dry run's counts of its
    binding, or why the arm cannot run. The group evidence is written last again, right
    before the bot's first search."""
    assert held.people is not None
    emails = [held.workload.email(p) for p in held.readers]
    if why := await readers_listed(run, held):
        return why
    await write_group(run.org, [held.people.subject(e) for e in emails])
    bot = await register_bot(run)
    if why := await grant_viewer(run, (AUDIENCE, bot.subject)):
        return why
    await write_evidence(run, held, emails)
    await bot.headers()
    counts = await enrol(run, held, accountable)
    if isinstance(counts, str):
        return counts
    await write_evidence(run, held, emails)
    return bot, counts


def judge_admission(
    paired: Paired, admitted: Callable[[int], bool]
) -> tuple[dict[str, Any], list[str]]:
    """The arm's figures and misses from its pairs: each side's calls judged as the load
    mix judges an entry's (`call_misses`), the p95 admission adds, each hit of the bot's
    whose item `admitted` refuses, and each answered call of the bot's with no hit."""
    answered_a = sum(a.ok for _i, a, _b in paired.sent)
    answered_b = sum(b.ok for _i, _a, b in paired.sent)
    misses = [
        *call_misses("bot searches", paired.calls, answered_a, paired.errors_a),
        *call_misses("person searches", paired.calls, answered_b, paired.errors_b),
    ]
    hits = outside = empty = 0
    for _i, a, _b in paired.sent:
        if not a.ok:
            continue
        items = dso.hit_items(answer_of(a.response))
        hits += len(items)
        outside += sum(not admitted(item) for item in items)
        empty += not items
    if paired.judged and paired.delta_ms > ADMISSION_ADDED_P95_MS:
        misses.append(f"admission adds {paired.delta_ms} ms at p95 > {ADMISSION_ADDED_P95_MS} ms")
    if outside:
        misses.append(f"admission served an item a member's listing lacks: {outside}")
    if empty:
        misses.append(f"admission not applied: {empty} bot searches answered no hit")
    figures = {
        "pairs": paired.calls,
        "judged": paired.judged,
        "p95_bot_ms": paired.p95_a_ms,
        "p95_person_ms": paired.p95_b_ms,
        "delta_ms": paired.delta_ms,
        "errors_bot": paired.errors_a,
        "errors_person": paired.errors_b,
        "bot_hits": hits,
        "served_outside": outside,
        "no_hit": empty,
    }
    return figures, misses


async def measure_admission(run: ArmRun, args: argparse.Namespace) -> Row:
    """The admission arm's row (module docstring)."""
    held = dso._ready(run)
    if isinstance(held, str):
        return withheld_row(held)
    w = held.upstream.workload  # what the upstream lists now; no reader's listing changes
    readers = list(held.readers)
    shared = shared_items(w, readers)
    if not shared:
        return withheld_row(f"no item every one of the {len(readers)} readers lists")
    accountable = w.email(readers[0])
    async with dso.server_stores():
        try:
            ready = await _set_up(run, held, accountable)
        except PeopleRefused as e:
            ready = str(e)
    if isinstance(ready, str):
        return withheld_row(ready)
    bot, counts = ready
    rng = random.Random(f"{w.seed}:{NAME}")
    queries = [dso.item_query(w.seed, rng.choice(shared)) for _ in range(dso.PAIRS)]

    async def as_bot(i: int, step: str = "bot") -> httpx.Response:
        headers = {**await bot.headers(), **dso.request_headers(held, NAME, step)}
        async with client(run, headers) as http:
            body = dso.obs_search(run, queries[i], audience=AUDIENCE)
            return await http.post("/v1/search.query", json=body)

    if not (probe := await as_bot(0, "probe")).is_success:
        return withheld_row(f"the bot's search under {AUDIENCE} answered {dso.refusal(probe)}")

    async def as_person(i: int) -> httpx.Response:
        headers = await held.headers(readers[0], NAME, "person")
        async with client(run, headers) as http:
            return await http.post("/v1/search.query", json=dso.obs_search(run, queries[i]))

    async def pairs() -> Paired:
        return await paired_delta(as_bot, as_person, pairs=dso.PAIRS, rate=dso.PAIR_RATE)

    window, paired = await run.mix_window(NAME, 2 * dso.PAIRS / dso.PAIR_RATE, pairs)
    result = ArmResult()
    figures, misses = judge_admission(paired, set(shared).__contains__)
    result.measured.update(
        figures,
        members=len(readers),
        shared_items=len(shared),
        dry_run=counts,
        server_versions=await dso.server_versions(),
    )
    for m in misses:
        result.miss(m)
    if why := window.invalid:
        result.unresolved.append(why)
    return result.row()


ADMISSION_ARM: Final = Arm(
    _preflight, measure_admission, lambda args: 2 * dso.PAIRS / dso.PAIR_RATE, dso.OBSERVED
)

__all__ = [
    "ADMISSION_ADDED_P95_MS",
    "ADMISSION_ARM",
    "AUDIENCE",
    "BOT",
    "GROUP_ID",
    "judge_admission",
    "members_refusal",
    "shared_items",
]
