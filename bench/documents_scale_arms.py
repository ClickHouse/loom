"""Arms of the documents load test: measurements beside the load mix that need what the base
schedule does not set up, such as signed-in people, a source of their own or a stand-in
upstream. `documents_scale_load.ARMS` maps each arm's name to its `Arm`, and `--arms` names
the ones a run measures.

An arm is a `preflight`, which writes nothing and says why the arm cannot run, and a
`measure`, which returns the arm's row: `verdict` (withheld, then unresolved, then fail,
then pass), `reason`, `misses`, `withheld`, `unresolved` and `measured`. Arms that share a
setup name one `Shared`: what it serves for the run's length, its checks, which run once
before the base schedule, and its setup, which runs once, with no mix running, before the
first of them measures.

People. The bench deployment signs in through its identity provider, and that provider is
the fake of `tests/integration/_fake_idp.py`, served by the bench process (`serving_idp`)
on the fixed `--idp-host` and `--idp-port` that the deployment's boot-time `oidc_issuer`
names. `people_preflight` proves the deployment signs in through it before anything is
written, and `bench_people` grants each person's email its roles, signs in the people
whose sessions an arm uses through the dashboard's sign-in route, and makes every other
person's account in the bench process with the builders the sign-in callback calls. A
deployment admits 300 sign-in starts per client address per 15 minutes, so only the people
an arm acts as sign in.
"""

from __future__ import annotations

import argparse
import asyncio
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Protocol

import httpx
import jwt

from bench.scale_load import (
    ERROR_SHARE,
    _pct,
    answer_of,
    call_outcome,
    is_error,
    open_loop_at,
    unbuilt,
)

if TYPE_CHECKING:
    from bench.documents_scale_corpus import CorpusSpec
    from tests.integration._fake_idp import FakeIdP

IDP_HOST: Final = "127.0.0.1"
IDP_PORT: Final = 7787
IDP_EMAIL: Final = "bench-idp@example.com"  # who signs in when no sign-in names a person
PEOPLE_CONCURRENCY: Final = 16  # grants, accounts and sign-ins in flight at once
RENEW_S: Final = 300  # a session this close to its expiry signs in again
GRANT_ATTEMPTS: Final = 5  # a grants op refused with a 429 is sent again after its Retry-After
REQUEST_TIMEOUT_S: Final = 130.0
PAIRED_IN_FLIGHT: Final = 64
RUN_HEADER: Final = "X-Loom-Run-Id"  # the one way a read joins a run
RUN_READ_ADDED_P95_MS: Final = 20.0  # what recording a run's reads may add to a read's p95
KNOWLEDGE_P95_MS: Final = 1_500  # the knowledge read bars, on every read kind
KNOWLEDGE_P99_MS: Final = 3_000

Row = dict[str, Any]


class ArmRun(Protocol):
    """What an arm reads of the run that measures it."""

    idp: FakeIdP | str | None  # what `serving_idp` yielded
    # What the arms keep between their preflight, setup and measure, by `Shared.name`.
    held: dict[str, Any]
    transport: httpx.AsyncBaseTransport | None  # the network, or a test's stand-in

    @property
    def org(self) -> str: ...

    @property
    def base_url(self) -> str: ...

    @property
    def ch(self) -> Any:
        """A ClickHouse client of the arms' own: no load mix statement shares its session."""
        ...

    @property
    def env(self) -> Mapping[str, str]: ...

    @property
    def admin(self) -> dict[str, str]: ...

    @property
    def corpus(self) -> CorpusSpec | None:
        """The staged corpus the run's mirror holds, None before it is staged."""
        ...

    def entry_rate(self, entry: str) -> float:
        """The mix's arrivals a second of its entry `entry` at the design rate."""
        ...

    async def mix_window[T](
        self, name: str, seconds: float, extra: Callable[[], Awaitable[T]]
    ) -> tuple[MixWindow, T]:
        """`extra` beside the load mix at the design rate for `seconds`."""
        ...


@dataclass(frozen=True)
class MixWindow:
    """The load mix's report over one arm's window."""

    name: str
    report: dict[str, Any]

    @property
    def invalid(self) -> str:
        """Why the mix is no evidence, '' when it is: a withheld mix names a missed rate,
        the spend cap, an unread spend or an entry that is not built."""
        verdict = self.report.get("verdict") or {}
        if verdict.get("verdict") != "withheld":
            return ""
        reasons = verdict.get("reasons") or ["no reason given"]
        return f"{self.name}: the load mix was withheld ({'; '.join(reasons)})"


@dataclass
class ArmResult:
    """An arm's row as it is measured."""

    withheld: str = ""
    misses: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    measured: dict[str, Any] = field(default_factory=dict)

    def miss(self, what: str) -> None:
        self.misses.append(what)
        print(f"MISS {what}", flush=True)

    def row(self) -> Row:
        if self.withheld:
            verdict, reason = "withheld", self.withheld
        elif self.unresolved:
            verdict, reason = "unresolved", "; ".join(self.unresolved)
        else:
            verdict = "fail" if self.misses else "pass"
            reason = "; ".join(self.misses) or "every check holds"
        return {
            "verdict": verdict,
            "reason": reason,
            "misses": list(self.misses),
            "withheld": self.withheld or None,
            "unresolved": list(self.unresolved),
            "measured": self.measured,
        }


def withheld_row(reason: str) -> Row:
    return ArmResult(withheld=reason).row()


Check = Callable[[ArmRun, argparse.Namespace], Awaitable[str | None]]


@dataclass(frozen=True)
class Shared:
    """What several arms share, run once per run: `serve` holds what they serve for the
    run's length and yields why it cannot ('' when it can), `preflight` checks it before
    the base schedule, writing nothing, `setup` seeds what they read before the first of
    them measures, and `teardown` runs after the last when `teardown_wanted` says the
    run's arguments ask for it. `describe` is what its checks are, as the dry run prints
    them."""

    name: str
    serve: Callable[[ArmRun, argparse.Namespace], AbstractContextManager[str]]
    preflight: Check
    setup: Check
    teardown: Callable[[ArmRun, argparse.Namespace], Awaitable[Row]]
    teardown_wanted: Callable[[argparse.Namespace], bool]
    describe: Callable[[argparse.Namespace], str]


@dataclass(frozen=True)
class Arm:
    """`preflight` says why the arm cannot run, writing nothing; `measure` returns its row.
    `wall_s` is its expected wall time for the run's arguments."""

    preflight: Check
    measure: Callable[[ArmRun, argparse.Namespace], Awaitable[Row]]
    wall_s: Callable[[argparse.Namespace], float]
    shared: Shared | None = None


async def run_arm(arm: Arm, run: ArmRun, args: argparse.Namespace) -> Row:
    """`people_preflight`, then the arm's preflight, then its measure: a reason gives the
    withheld row before anything is written. An entry point that measures one arm with no
    shared setup in a run of its own calls it; the load test calls the parts apart, and
    runs the shared setups between them (`documents_scale_load`)."""
    why = await people_preflight(run) or await arm.preflight(run, args)
    return withheld_row(why) if why else await arm.measure(run, args)


def add_idp_args(parser: argparse.ArgumentParser) -> None:
    """`--idp-host` and `--idp-port`: where the bench serves the fake identity provider,
    the address the deployment's `oidc_issuer` names."""
    parser.add_argument(
        "--idp-host",
        default=IDP_HOST,
        help="the address the bench serves its identity provider on and the deployment "
        "reaches it at: the oidc_issuer the deployment was started with names it",
    )
    parser.add_argument(
        "--idp-port", type=int, default=IDP_PORT, help="the identity provider's port"
    )


@contextmanager
def serving_idp(args: argparse.Namespace, *, wanted: bool) -> Iterator[FakeIdP | str | None]:
    """The fake identity provider on `--idp-host:--idp-port` for the block, when `wanted`:
    the served fake, or why it cannot serve. None when not `wanted`."""
    if not wanted:
        yield None
        return
    from tests.integration._fake_idp import FakeIdP

    idp = FakeIdP(IDP_EMAIL, host=args.idp_host, port=args.idp_port)
    with ExitStack() as stack:
        try:
            stack.enter_context(idp.running())
        except Exception as e:  # noqa: BLE001 — a fake that cannot serve withholds the arms, named
            yield f"cannot serve the bench identity provider on {idp.host}:{idp.port}: {e}"
            return
        yield idp


def client(run: ArmRun, headers: Mapping[str, str] | None = None) -> httpx.AsyncClient:
    """A client of the server under test, with `headers` on every request."""
    return httpx.AsyncClient(
        base_url=run.base_url,
        headers=dict(headers or {}),
        timeout=REQUEST_TIMEOUT_S,
        transport=run.transport,
    )


async def probe_built(
    http: httpx.AsyncClient, op: str, body: dict[str, Any], needs: tuple[str, ...]
) -> str | None:
    """Why the build has not built what one call of `op` needs (`unbuilt`), else None: any
    other answer, a refusal of the caller included, shows the build serves it."""
    r = await http.post(f"/v1/{op}", json=body)
    return unbuilt(op, call_outcome(r), answer_of(r), needs) or None


def call_misses(what: str, calls: int, answered: int, errors: int) -> list[str]:
    """A stream's misses, as the load mix judges an entry: no call of `calls` answered, or
    more than `ERROR_SHARE` of them failing other than by a 429 (`errors`, `is_error`)."""
    if not answered:
        return [f"{what}: none of {calls} calls was answered"]
    if errors > ERROR_SHARE * calls:
        return [f"{what}: errors {errors / calls:.1%}"]
    return []


# --- paired calls -------------------------------------------------------------------------


@dataclass(frozen=True)
class Sent:
    """One call of a pair: its milliseconds and its answer (None: no answer came)."""

    ms: float
    response: httpx.Response | None

    @property
    def ok(self) -> bool:
        return self.response is not None and self.response.is_success

    @property
    def error(self) -> bool:
        """Whether it failed other than by a 429 (`is_error`); a call with no answer did."""
        return self.response is None or is_error(call_outcome(self.response))


@dataclass(frozen=True)
class Paired:
    """The p95 of each side over the answered calls of the judged pairs, their difference,
    the calls sent of each side, the errors of each (`Sent.error`), and every pair as
    sent, with the pair number its calls were sent with."""

    p95_a_ms: float
    p95_b_ms: float
    delta_ms: float
    calls: int
    errors_a: int
    errors_b: int
    judged: int
    sent: tuple[tuple[int, Sent, Sent], ...] = field(repr=False)

    @classmethod
    def of(
        cls,
        sent: Sequence[tuple[int, Sent, Sent]],
        judged: Callable[[int, Sent, Sent], bool] = lambda i, a, b: True,
    ) -> Paired:
        """The figures of the pairs `sent`, each with its pair number: the p95 of each side
        over the pairs whose two calls were answered and that `judged` keeps, which it
        reads by their pair number, and the errors of each side (`Sent.error`)."""
        kept = [(a, b) for i, a, b in sent if a.ok and b.ok and judged(i, a, b)]
        p95_a = _pct([a.ms for a, _b in kept], 0.95)
        p95_b = _pct([b.ms for _a, b in kept], 0.95)
        return cls(
            p95_a_ms=round(p95_a, 1),
            p95_b_ms=round(p95_b, 1),
            delta_ms=round(p95_a - p95_b, 1),
            calls=len(sent),
            errors_a=sum(a.error for _i, a, _b in sent),
            errors_b=sum(b.error for _i, _a, b in sent),
            judged=len(kept),
            sent=tuple(sent),
        )


Send = Callable[[int], Awaitable[httpx.Response]]


async def paired_delta(
    send_a: Send,
    send_b: Send,
    *,
    pairs: int,
    rate: float,
    judged: Callable[[int, Sent, Sent], bool] = lambda i, a, b: True,
) -> Paired:
    """`pairs` calls of each side, interleaved a, b, a, b, open loop at `rate` calls a
    second; the p95 of each side over the answered calls of the pairs `judged` keeps,
    which it reads by their pair number. A failed call judges no p95, and one that failed
    other than by a 429, a session that could not be renewed among them, counts as an
    error (`Sent.error`); a pair one of whose calls the loop did not start is left out."""
    got: list[list[Sent | None]] = [[None, None] for _ in range(pairs)]

    async def one(n: int) -> None:
        i, side = divmod(n, 2)
        t = time.perf_counter()
        try:
            r: httpx.Response | None = await (send_b if side else send_a)(i)
        except (httpx.HTTPError, PeopleRefused):
            r = None
        got[i][side] = Sent((time.perf_counter() - t) * 1000, r)

    total = 2 * pairs
    await open_loop_at([n / rate for n in range(total)], PAIRED_IN_FLIGHT, one, span_s=total / rate)
    return Paired.of(
        [(i, a, b) for i, (a, b) in enumerate(got) if a is not None and b is not None], judged
    )


def run_read_miss(paired: Paired) -> str:
    """Why paired reads inside a run (side a) and outside one (side b) miss the run-read
    bound: none answered, or the run adds more than `RUN_READ_ADDED_P95_MS` at p95; ''
    when they hold."""
    if not paired.judged:
        return "the paired reads answered nothing"
    if paired.delta_ms > RUN_READ_ADDED_P95_MS:
        return f"a read inside a run adds {paired.delta_ms} ms at p95, over {RUN_READ_ADDED_P95_MS}"
    return ""


# --- people -------------------------------------------------------------------------------


class PeopleRefused(Exception):
    """A person could not be made, granted or signed in: the arm is withheld with it."""


@dataclass(frozen=True)
class Session:
    """A sign-in session: its token, when it expires (seconds since the epoch) and the
    account's subject it names."""

    token: str
    expires_at: float
    subject: str


@dataclass
class People:
    """Bench people by email: `subject(email)` is the account's subject, for every person;
    `token(email)` is the sign-in session of a person who signed in, signed in again
    through the identity provider within `RENEW_S` of its expiry."""

    run: ArmRun
    subjects: dict[str, str] = field(default_factory=dict)
    sessions: dict[str, Session] = field(default_factory=dict)

    def subject(self, email: str) -> str:
        return self.subjects[email]

    async def token(self, email: str) -> str:
        held = self.sessions[email]
        if held.expires_at - time.time() <= RENEW_S:
            held = self.sessions[email] = await session_for(self.run, email)
        return held.token

    async def headers(self, email: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {await self.token(email)}"}


def _idp(run: ArmRun) -> FakeIdP:
    if not run.idp or isinstance(run.idp, str):
        raise PeopleRefused(run.idp or "the bench identity provider is not served")
    return run.idp


async def people_preflight(run: ArmRun) -> str | None:
    """Why the deployment cannot sign the bench's people in, else None, writing nothing:
    the fake is not served, `<idp.url>/jwks` serves another key, the deployment's
    `oidc_issuer` names another issuer, JIT sign-in does not make accounts in the bench org
    alone, or `/oauth/sso` does not send a sign-in to the fake. The deployment's settings
    are read in this process, which runs with the deployment's environment."""
    from server.settings import settings

    try:
        idp = _idp(run)
    except PeopleRefused as e:
        return str(e)
    cannot = f"cannot serve the bench identity provider on {idp.host}:{idp.port}"
    async with httpx.AsyncClient(timeout=30, transport=run.transport) as http:
        try:
            keys = (await http.get(f"{idp.url}/jwks")).json().get("keys") or []
        except (httpx.HTTPError, ValueError) as e:
            return f"{cannot}: {idp.url}/jwks answered {type(e).__name__}"
    if not any(isinstance(k, dict) and k.get("kid") == idp.kid for k in keys):
        return f"{cannot}: {idp.url}/jwks serves another key"
    configured = settings.oidc_issuer
    if configured.rstrip("/") != idp.url.rstrip("/"):
        return (
            f"the deployment's oidc_issuer is {configured or 'unset'}, the bench serves {idp.url}"
        )
    if not (
        settings.oidc_jit_provision
        and settings.oidc_jit_org == run.org
        and settings.oidc_jit_org_mode == "fixed"
    ):
        return "JIT sign-in not set to the bench org"
    async with client(run) as http:
        r = await http.get("/oauth/sso")
    where = r.headers.get("location", "")
    if r.status_code not in (302, 303, 307) or not where.startswith(f"{idp.url}/authorize"):
        answer = where or f"{r.status_code} {call_outcome(r)}"
        return (
            "sign-in through the bench identity provider not configured: /oauth/sso answers "
            f"{answer}, the bench serves {idp.url}"
        )
    return None


async def session_for(run: ArmRun, email: str) -> Session:
    """`email` signed in through the dashboard's sign-in route: /oauth/sso, the fake's
    /authorize for that sign-in's `state`, which the fake signs `email` in for, then
    /oauth/callback, whose redirect carries the session. The first sign-in makes the
    account; a later one signs the same account in."""
    idp = _idp(run)
    async with httpx.AsyncClient(
        base_url=run.base_url, timeout=REQUEST_TIMEOUT_S, transport=run.transport
    ) as http:
        start = await http.get("/oauth/sso")
        authorize = start.headers.get("location", "")
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(authorize).query).get("state", [""])[0]
        if not authorize.startswith(f"{idp.url}/authorize") or not state:
            raise PeopleRefused(f"/oauth/sso answered {start.status_code} for {email}")
        idp.expect(state, email)
        back = (await http.get(authorize)).headers.get("location", "")
        done = await http.get(back)
        token = done.headers.get("location", "").partition("#token=")[2]
        if not token:
            raise PeopleRefused(f"the sign-in of {email} answered {call_outcome(done)}")
    claims = jwt.decode(token, options={"verify_signature": False})
    if claims.get("org") != run.org:
        raise PeopleRefused(f"{email} signed in to org {claims.get('org')!r}, not {run.org}")
    return Session(token, float(claims.get("exp") or 0), str(claims.get("sub") or ""))


async def grants_call(http: httpx.AsyncClient, op: str, body: Mapping[str, Any]) -> httpx.Response:
    """`op` (`grants.create` or `grants.revoke`) sent again after a 429's Retry-After, up
    to `GRANT_ATTEMPTS` times: a refused call changed nothing, and a stream of them for
    every person empties the namespace's rate bucket they share."""
    r = await http.post(f"/v1/{op}", json=body)
    for _ in range(GRANT_ATTEMPTS - 1):
        if r.status_code != 429:
            break
        await asyncio.sleep(float(r.headers.get("retry-after") or 1))
        r = await http.post(f"/v1/{op}", json=body)
    return r


async def grant(http: httpx.AsyncClient, body: dict[str, Any]) -> None:
    """`grants.create` (`grants_call`): a grant of the same role to the same subject
    changes nothing."""
    r = await grants_call(http, "grants.create", body)
    if not r.is_success:
        raise PeopleRefused(
            f"grants.create of {body['role']} on {body['namespace']} for {body['subject']} "
            f"answered {call_outcome(r)}"
        )


async def _account(run: ArmRun, email: str) -> str:
    """The subject of `email`'s account, made in this process as the sign-in callback
    makes it: the unfinished account's owner grant finished, then the JIT account."""
    from server.auth import jit

    await jit.finish_unfinished_account(email)
    identity = await jit.jit_provision_for_email(email)
    if identity is None:
        raise PeopleRefused(f"no account was made for {email}: JIT sign-in refused it")
    if identity[1] != run.org:
        raise PeopleRefused(f"the account of {email} is in org {identity[1]!r}, not {run.org}")
    return identity[0]


async def bench_people(
    run: ArmRun,
    emails: Sequence[str],
    namespaces: Mapping[str, str],
    *,
    sign_in: AbstractSet[str] | None = None,
) -> People:
    """Every email granted its role on each namespace of `namespaces` (namespace -> role)
    by the admin token, since a grant to an email admits the account whose verified email
    it is; then each email of `sign_in` (default: every one) signed in (`session_for`),
    its subject the session's `sub`, and each other given its account in this process
    (`_account`). Each step runs `PEOPLE_CONCURRENCY` at a time and changes nothing when
    repeated."""
    signing = set(emails) if sign_in is None else set(sign_in)
    people = People(run)
    gate = asyncio.Semaphore(PEOPLE_CONCURRENCY)
    async with client(run, run.admin) as http:

        async def granted(email: str) -> None:
            for ns, role in namespaces.items():
                async with gate:
                    await grant(
                        http, {"org": run.org, "namespace": ns, "subject": email, "role": role}
                    )

        await asyncio.gather(*(granted(e) for e in emails))

    async def made(email: str) -> None:
        async with gate:
            if email in signing:
                held = people.sessions[email] = await session_for(run, email)
                people.subjects[email] = held.subject
            else:
                people.subjects[email] = await _account(run, email)

    await asyncio.gather(*(made(e) for e in emails))
    return people


def wall(seconds: float) -> str:
    """`seconds` as the dry run prints a wall time."""
    return f"{seconds / 3600:.1f} h" if seconds >= 3600 else f"{seconds / 60:.0f} min"


__all__ = [
    "IDP_EMAIL",
    "IDP_HOST",
    "IDP_PORT",
    "KNOWLEDGE_P95_MS",
    "KNOWLEDGE_P99_MS",
    "PEOPLE_CONCURRENCY",
    "RUN_HEADER",
    "RUN_READ_ADDED_P95_MS",
    "Arm",
    "ArmResult",
    "ArmRun",
    "MixWindow",
    "Paired",
    "People",
    "PeopleRefused",
    "Sent",
    "Shared",
    "add_idp_args",
    "bench_people",
    "call_misses",
    "client",
    "grant",
    "grants_call",
    "paired_delta",
    "people_preflight",
    "probe_built",
    "run_arm",
    "run_read_miss",
    "serving_idp",
    "session_for",
    "wall",
    "withheld_row",
]
