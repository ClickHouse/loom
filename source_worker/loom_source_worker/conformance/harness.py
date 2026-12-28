"""The conformance harness: each word a spec claims runs its criterion on the spec's
recorded fixtures (`criteria`), and with stage `live` a word proven there runs its live
check against the upstream itself. The report names each word once, never upstream
text: a reason is a code.

A word the spec does not claim is `not_claimed`. Without fixtures every claimed word
fails `no_fixtures`; fixtures that cannot be read fail it `fixtures_<rule>`. A word with
no criterion fails `no_criterion`, a criterion that raises fails its own word alone
(`harness_error`), and a word whose time ran out fails `deadline`.

A spec that declares a link pattern also has it checked on the fixtures
(`criteria.link_pattern`): a check beside the words, `link_pattern`, whose failure names
its rule (`link_pattern:<rule>`) and the fixture file it broke on, never a link or an id.
A commit carries it as `link_pattern_check`, apart from the report's `checks`.

A server reads `person_listing` only once it lists the word among its `server_features`
(`served`): an older one refuses a report that names it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol

from ..sync_types import IdentityReader, ReaderError, SourceReader, StepSpent
from . import criteria
from .fake_upstream import Faults, FixtureMiss, Recorded
from .fixtures import FixtureRefused, FixtureSet, load_fixtures
from .spec import WORDS, Conformance, Word

log = logging.getLogger(__name__)

# The checks a word's criterion is followed by once it holds, which read through the sync
# engine: the harness, which the readers reach, imports no engine, so the engine's side
# passes them (`watermark.STEPS`). Without them those checks are skipped.
Steps = Mapping[Word, criteria.Check]
NO_STEPS: Final[Steps] = MappingProxyType({})

QUALIFY_BUDGET_S: Final = 300  # not a setting: one qualification's bound inside a turn
REASON_MAX: Final = 64  # not a setting: the commit op's bound on a reason
FIXTURE_NAME_MAX: Final = 128  # not a setting: the commit op's bound on a fixture name
VERSION_MAX: Final = 64  # not a setting: the commit op's bound on an API version
# The word, and the claim answer's server feature that says the server reads it.
PERSON_LISTING: Final = "person_listing"
Stage = Literal["offline", "live"]
Outcome = Literal["proven", "failed", "not_claimed"]
_NOT_REASON = re.compile(r"[^a-z0-9_:.-]")
_NOT_FIXTURE = re.compile(r"[^A-Za-z0-9_./-]")
_NOT_VERSION = re.compile(r"[^A-Za-z0-9._:-]")


class ReaderFactory(Protocol):
    async def __call__(self, upstream: Recorded | None, faults: Faults) -> SourceReader:
        """A fresh reader of the spec over `upstream`; None: the live upstream."""
        ...


class LiveOperation(Protocol):
    """A named read the spec runs live; its golden run's parameters are recorded."""

    @property
    def name(self) -> str: ...

    @property
    def deadline_s(self) -> float: ...

    @property
    def golden(self) -> Mapping[str, Any]: ...

    @property
    def result_schema(self) -> Mapping[str, Any] | None: ...

    def binding_read_only(self) -> bool: ...

    async def run(
        self, params: Mapping[str, Any], *, upstream: Recorded | None, deadline: float
    ) -> Any: ...


async def _holds_nothing() -> None:
    """`Subject.aclose` for a subject whose readers hold nothing to close."""


@dataclass(frozen=True, slots=True)
class Subject:
    """What is qualified: a spec, by its digest, and how to read through it. `aclose`
    closes what the readers `make_reader` built hold, once `qualify` is done with them."""

    spec_digest: str
    conformance: Conformance
    make_reader: ReaderFactory
    credential_mode: Literal["service", "connected", "none"]
    live_ops: tuple[LiveOperation, ...] = ()
    identities: IdentityReader | None = None
    api_version: str = ""
    aclose: Callable[[], Awaitable[None]] = _holds_nothing
    link_pattern: str = ""  # the link pattern the spec declares; '' for none


@dataclass(frozen=True, slots=True)
class WordResult:
    word: Word
    outcome: Outcome
    reason: str = ""  # a code, never upstream text
    fixture: str = ""  # the fixture directory's name
    # On a proven `person_listing` alone: whether every person's listing enumerates all
    # that person may open.
    enumeration_complete: bool | None = None


@dataclass(frozen=True, slots=True)
class CheckResult:
    """A check the report carries beside the words, which proves no word."""

    name: Literal["mcp_conformance", "link_pattern"]
    outcome: Literal["passed", "failed", "not_run"]
    reason: str = ""
    fixture: str = ""  # the fixture file a failed check names; '' for none


@dataclass(frozen=True, slots=True)
class CapabilityResult:
    spec_digest: str
    stage: Stage
    api_version: str
    results: tuple[WordResult, ...]
    checks: tuple[CheckResult, ...]
    ran_at: datetime

    def declared_proven(self) -> bool:
        """Whether every claimed word is proven."""
        return all(r.outcome == "proven" for r in self.results if r.outcome != "not_claimed")

    def proves(self, word: Word) -> bool:
        """Whether the report proves `word`."""
        return any(r.word == word and r.outcome == "proven" for r in self.results)

    def link_pattern(self) -> CheckResult | None:
        """The check of the spec's link pattern; None for a spec that declares none."""
        return next((c for c in self.checks if c.name == "link_pattern"), None)

    def link_pattern_check(self) -> dict[str, str] | None:
        """The commit's `link_pattern_check`, every value within the op's bounds; None for
        a spec that declares no link pattern."""
        check = self.link_pattern()
        if check is None:
            return None
        return {
            "outcome": "passed" if check.outcome == "passed" else "failed",
            "reason": _bounded(_NOT_REASON, check.reason, REASON_MAX),
            "fixture": _bounded(_NOT_FIXTURE, check.fixture, FIXTURE_NAME_MAX),
        }

    def wire(self) -> dict[str, Any]:
        """The commit's `qualification`, every value within the op's bounds. The link
        pattern's check is not among its `checks`: it rides `link_pattern_check`."""
        return {
            "spec_digest": self.spec_digest,
            "stage": self.stage,
            "api_version": _bounded(_NOT_VERSION, self.api_version, VERSION_MAX),
            "results": [
                {
                    "word": r.word,
                    "outcome": r.outcome,
                    "reason": _bounded(_NOT_REASON, r.reason, REASON_MAX),
                    "fixture": _bounded(_NOT_FIXTURE, r.fixture, FIXTURE_NAME_MAX),
                    **_enumeration(r),
                }
                for r in self.results
            ],
            "checks": [
                {
                    "name": c.name,
                    "outcome": c.outcome,
                    "reason": _bounded(_NOT_REASON, c.reason, REASON_MAX),
                }
                for c in self.checks
                if c.name != "link_pattern"
            ],
            "ran_at": self.ran_at.isoformat(),
        }


def _bounded(outside: re.Pattern[str], text: str, most: int) -> str:
    return outside.sub("_", text)[:most]


def _logged(results: Iterable[WordResult]) -> tuple[WordResult, ...]:
    """`results`, a line logged for each claimed word: its outcome and reason, a code,
    never fixture or upstream text."""
    results = tuple(results)
    for result in results:
        if result.outcome != "not_claimed":
            log.info(
                "conformance word=%s outcome=%s reason=%s",
                result.word,
                result.outcome,
                _bounded(_NOT_REASON, result.reason, REASON_MAX),
            )
    return results


def _enumeration(result: WordResult) -> dict[str, bool]:
    """A proven `person_listing` result's flag, the one result that carries it."""
    if result.word != PERSON_LISTING or result.outcome != "proven":
        return {}
    return {"enumeration_complete": result.enumeration_complete is True}


def served(wire: dict[str, Any], person_listing: bool) -> dict[str, Any]:
    """The commit's `qualification` as a server reads it: one that does not read
    `person_listing` (a claim without PERSON_LISTING among its `server_features`) is sent
    no result for the word, since its report parser and commit model refuse a word they
    do not know."""
    if person_listing:
        return wire
    kept = [r for r in wire["results"] if r["word"] != PERSON_LISTING]
    return {**wire, "results": kept}


async def _judged(
    word: Word,
    subject: Subject,
    fixtures: FixtureSet,
    *,
    stage: Stage,
    deadline: float,
    steps: Steps,
) -> WordResult:
    criterion = criteria.CRITERIA.get(word)
    if criterion is None:
        return WordResult(word, "failed", "no_criterion", fixtures.name)
    bench = criteria.Bench(subject, fixtures, deadline)
    held = await _checked(criterion.offline, bench)
    reason = "" if isinstance(held, criteria.Held) else held
    if not reason and (step := steps.get(word)) is not None:
        reason = await _checked(step, bench)
    if not reason and stage == "live" and criterion.live is not None:
        live = await _checked(criterion.live, bench)
        reason = f"live:{live}" if live else ""
    if reason:
        return WordResult(word, "failed", reason, fixtures.name)
    found = held.enumeration_complete if isinstance(held, criteria.Held) else None
    return WordResult(word, "proven", "", fixtures.name, enumeration_complete=found)


async def _checked[T: str | criteria.Held](
    check: Callable[[criteria.Bench], Awaitable[T]], bench: criteria.Bench
) -> T | str:
    """The check's failed rule, '' or what it found when it holds; a request the
    fixtures did not record fails it whatever the reader made of the miss. A request the
    reader's pace would start only past its deadline (`StepSpent`) fails it `deadline` as
    the deadline does: the check ran out of time, and the upstream was not asked."""
    missed = bench.fixtures.misses()
    found: T | str
    try:
        async with asyncio.timeout_at(bench.deadline):
            found = await check(bench)
    except (TimeoutError, StepSpent):
        found = "deadline"
    except FixtureMiss:
        found = "fixture_miss"
    except criteria.NoEvidence:
        found = "no_fixtures"
    except criteria.TooManyPages:
        found = "too_many_pages"
    except ReaderError as e:
        found = f"reader:{e.code}"
    except Exception:  # noqa: BLE001 — a criterion that fails costs only its own word
        found = "harness_error"
    return "fixture_miss" if bench.fixtures.misses() != missed else found


async def _link_checked(
    subject: Subject, fixtures: FixtureSet | None, *, deadline: float
) -> CheckResult:
    """The check of the spec's link pattern on `fixtures` (`criteria.link_pattern`). A
    failure that is not the pattern's own names the fixtures directory."""
    if fixtures is None:
        return CheckResult("link_pattern", "failed", "link_pattern:no_fixtures")
    named: list[str] = []

    async def check(bench: criteria.Bench) -> str:
        rule, fixture = await criteria.link_pattern(bench)
        named.append(fixture)
        return rule

    rule = await _checked(check, criteria.Bench(subject, fixtures, deadline))
    if not rule:
        return CheckResult("link_pattern", "passed")
    fixture = named[0] if named and rule in criteria.LINK_RULES else fixtures.name
    return CheckResult("link_pattern", "failed", f"link_pattern:{rule}", fixture)


async def run(
    subject: Subject,
    fixtures: FixtureSet | None,
    *,
    stage: Stage,
    deadline: float,
    now: Callable[[], datetime],
    steps: Steps = NO_STEPS,
) -> CapabilityResult:
    """Each claimed word runs its criterion on `fixtures`, then its step in `steps`;
    with stage `live`, a word proven there then runs its live check, and a live failure
    fails it `live:<rule>`. A declared link pattern is then checked on `fixtures` in
    either stage. `deadline` is on the running loop's clock."""
    claimed = frozenset(subject.conformance.words)
    results: list[WordResult] = []
    for word in WORDS:
        if word not in claimed:
            results.append(WordResult(word, "not_claimed"))
        elif fixtures is None:
            results.append(WordResult(word, "failed", "no_fixtures"))
        else:
            judged = await _judged(
                word, subject, fixtures, stage=stage, deadline=deadline, steps=steps
            )
            results.append(judged)
    checks: tuple[CheckResult, ...] = ()
    if subject.link_pattern:
        checks = (await _link_checked(subject, fixtures, deadline=deadline),)
    return CapabilityResult(
        subject.spec_digest, stage, subject.api_version, _logged(results), checks, now()
    )


def unclaimed(spec_digest: str, *, stage: Stage, now: Callable[[], datetime]) -> CapabilityResult:
    """The report of a spec with no `conformance` block: it claims no word."""
    results = tuple(WordResult(word, "not_claimed") for word in WORDS)
    return CapabilityResult(spec_digest, stage, "", results, (), now())


def failed(
    subject: Subject, reason: str, *, stage: Stage, now: Callable[[], datetime]
) -> CapabilityResult:
    """Every claimed word failed with `reason`: the report of a qualification that could
    not run."""
    claimed = frozenset(subject.conformance.words)
    results = _logged(
        WordResult(word, "failed", reason) if word in claimed else WordResult(word, "not_claimed")
        for word in WORDS
    )
    return CapabilityResult(subject.spec_digest, stage, subject.api_version, results, (), now())


async def qualified(
    subject: Subject,
    *,
    stage: Stage,
    deadline: float,
    now: Callable[[], datetime],
    steps: Steps = NO_STEPS,
) -> tuple[CapabilityResult, FixtureSet | None]:
    """`run` on the fixtures the subject's block names, read only when their digest is
    the one it pins, and those fixtures; fixtures that cannot be read fail every claimed
    word `fixtures_<rule>` and are None. The caller closes the subject's readers."""
    block = subject.conformance
    if block.fixtures is None or block.fixtures_sha256 is None:
        return await run(subject, None, stage=stage, deadline=deadline, now=now), None
    try:
        fixtures = await asyncio.to_thread(
            load_fixtures, Path(block.fixtures), sha256=block.fixtures_sha256
        )
    except FixtureRefused as e:
        return failed(subject, f"fixtures_{e.rule}", stage=stage, now=now), None
    result = await run(subject, fixtures, stage=stage, deadline=deadline, now=now, steps=steps)
    return result, fixtures


async def qualify(
    subject: Subject,
    *,
    stage: Stage,
    deadline: float,
    now: Callable[[], datetime],
    steps: Steps = NO_STEPS,
) -> CapabilityResult:
    """`qualified`'s report. The subject's readers are closed before it returns."""
    try:
        result, _fixtures = await qualified(
            subject, stage=stage, deadline=deadline, now=now, steps=steps
        )
        return result
    finally:
        await subject.aclose()
