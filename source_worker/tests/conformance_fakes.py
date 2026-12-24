"""The subjects of the conformance tests: each fixture pair under
`fixtures/conformance/<word>/<meets|breaks>/` holds the recording (`fixtures/`), the spec
under test (`spec.json`) and, for a `breaks` pair, the rule it breaks
(`expected_result.json`, read by the tests only).

A spec is a sitemap profile, qualified through `ServiceBackend.qualification_plan` and
the service's own `READERS` as the worker qualifies it, a read mapping, read by
`MappedReader` over the recorded tools, or a `scripted` reader (`ScriptedReader`). A
sitemap profile sets the longest delay between requests, so a replay that waited for it
would run past the test's deadline. The identity reader and the live operations are
scripted here: no reader of this build lists people or runs an operation, and none
states links or facets or restarts a listing whose cursor expired.

A pair named `<word>-<step>` proves or breaks one cursor step of its word.

`fixtures/conformance_table/<meets|breaks>/` holds a `table` profile's pairs in the same
layout, recorded from the scripted table of `table_fakes`."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, Literal

from loom_source_worker.conformance.fake_upstream import Faults, Recorded
from loom_source_worker.conformance.fixtures import fixtures_digest
from loom_source_worker.conformance.harness import CapabilityResult, Stage, Subject, qualify
from loom_source_worker.conformance.spec import WORDS, Conformance
from loom_source_worker.conformance.watermark import STEPS
from loom_source_worker.mapping import load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync_types import (
    FacetOut,
    IdentityGroup,
    IdentityPage,
    IdentityUser,
    LinkOut,
    Listed,
    Page,
    ReaderError,
    SourceReader,
    SyncDocument,
    ToolCaller,
)
from site_fakes import BINDING

PAIRS = Path(__file__).parent / "fixtures" / "conformance"
TABLE_PAIRS = Path(__file__).parent / "fixtures" / "conformance_table"
RAN_AT = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
# The pairs of the words, and those of each word's cursor steps.
WORD_PAIRS = sorted(path.name for path in PAIRS.iterdir() if path.name in WORDS)
STEP_PAIRS = sorted(path.name for path in PAIRS.iterdir() if "-" in path.name)
SCRIPTED_LAG = timedelta(seconds=60)
EXPIRED = "Cursor expired"


class ScriptedReader:
    """A reader of an upstream of two tools. `list` takes `{"cursor"?, "since"?}` and
    answers `{"items": [{"id", "revision", "modified", "cursor"}], "next"}`: each item's
    cursor resumes after it, `next` is the last item's while more are left, and a
    cursor the upstream no longer serves is answered an error whose text starts
    `Cursor expired`. `fetch` takes `{"id"}` and answers `{"id", "text", "revision",
    "links": [{"relation", "to"}], "facets": [{"field", "value"}]}`.

    Its checkpoint holds the cursor, and once a listing ended the time its next
    changed-since listing starts at: the newest modified time listed, kept at or before
    its clock, less SCRIPTED_LAG. A listing whose cursor expired starts over. The flags
    are the mistakes the cursor steps catch: `replays_last` checkpoints a page at its
    last item but one, `no_clamp` keeps a modified time past the clock, and
    `ends_complete` ends a listing whose cursor expired complete, without its walk."""

    budgeted: ClassVar[bool] = False

    def __init__(
        self,
        caller: ToolCaller,
        now: Callable[[], datetime],
        *,
        replays_last: bool = False,
        no_clamp: bool = False,
        ends_complete: bool = False,
    ) -> None:
        self._caller, self._now = caller, now
        self._replays_last, self._no_clamp = replays_last, no_clamp
        self._ends_complete = ends_complete

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        state = json.loads(checkpoint) if checkpoint else {}
        cursor = state.get("cursor")
        since = None if full else state.get("since")
        newest = state.get("newest")
        resumed = cursor is not None
        while True:
            asked = {key: value for key, value in (("cursor", cursor), ("since", since)) if value}
            result = await self._caller.call_tool("list", asked, deadline=deadline)
            if result.is_error:
                if not (cursor and result.texts and result.texts[0].startswith(EXPIRED)):
                    raise ReaderError("upstream_unavailable")
                if self._ends_complete:
                    yield Page([], [], "", True)
                    return
                cursor, newest, resumed = None, None, False
                continue
            listed = result.structured["items"]
            items = [Listed(one["id"], one["revision"], one["modified"], "", "") for one in listed]
            for item in items:
                if newest is None or _at(item.modified_at) > _at(newest):
                    newest = item.modified_at
            following = result.structured["next"]
            if following:
                kept = listed[-2]["cursor"] if self._replays_last and len(listed) > 1 else following
                held = json.dumps({"cursor": kept, "since": since, "newest": newest})
                yield Page(items, [], held, False, more=True)
                cursor = following
                continue
            window = None
            if newest is not None:
                latest = _at(newest) if self._no_clamp else min(_at(newest), self._now())
                window = (latest - SCRIPTED_LAG).isoformat()
            ended = json.dumps({"cursor": None, "since": window, "newest": None})
            yield Page(items, [], ended, not resumed and since is None)
            return

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        result = await self._caller.call_tool("fetch", {"id": document_id}, deadline=deadline)
        if result.is_error:
            raise ReaderError("protocol")
        found = result.structured
        return SyncDocument(
            id=document_id,
            title=document_id,
            text=found["text"],
            link="",
            revision=found["revision"],
            modified_at="",
            links=tuple(LinkOut(one["relation"], one["to"]) for one in found["links"]),
            facets=tuple(FacetOut(one["field"], one["value"]) for one in found["facets"]),
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        return "unknown"


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text)


class ScriptedIdentities:
    """An identity reader that answers the lists it was given: one page of the users,
    each with its id as its verified email, then one of the groups."""

    def __init__(self, listed: Mapping[str, Any]) -> None:
        self._users = tuple(IdentityUser(u, email=u, email_verified=True) for u in listed["users"])
        members: dict[str, list[str]] = {group: [] for group in listed["groups"]}
        for user, group in listed["memberships"]:
            members.setdefault(group, []).append(user)
        self._groups = tuple(IdentityGroup(g, members=tuple(m)) for g, m in members.items())

    async def identities(self, *, deadline: float) -> AsyncIterator[IdentityPage]:
        yield IdentityPage(users=self._users)
        yield IdentityPage(groups=self._groups)


class ScriptedOperation:
    """A live operation whose golden run calls one recorded tool, after `delay_s`."""

    def __init__(self, spec: Mapping[str, Any]) -> None:
        self._spec = spec

    @property
    def name(self) -> str:
        return str(self._spec["name"])

    @property
    def deadline_s(self) -> float:
        return float(self._spec["deadline_s"])

    @property
    def golden(self) -> Mapping[str, Any]:
        golden: Mapping[str, Any] = self._spec["golden"]
        return golden

    @property
    def result_schema(self) -> Mapping[str, Any] | None:
        schema: Mapping[str, Any] | None = self._spec.get("result_schema")
        return schema

    def binding_read_only(self) -> bool:
        return bool(self._spec.get("read_only", True))

    async def run(
        self, params: Mapping[str, Any], *, upstream: Recorded | None, deadline: float
    ) -> Any:
        assert upstream is not None, "the tests run no operation live"
        await asyncio.sleep(float(self._spec["delay_s"]))
        result = await upstream.caller().call_tool(
            str(self._spec["tool"]), dict(params), deadline=deadline
        )
        return result.structured


def spec_of(pair: Path) -> dict[str, Any]:
    spec: dict[str, Any] = json.loads((pair / "spec.json").read_text())
    return spec


def block(
    pair: Path,
    *,
    fixtures: Path | None = None,
    sha256: str | None = None,
    words: list[str] | None = None,
) -> dict[str, Any]:
    """The `conformance` block of the pair's spec, naming `fixtures` (the pair's own by
    default) pinned at `sha256` (their digest by default)."""
    spec = spec_of(pair)
    directory = (fixtures or pair / "fixtures").resolve()
    return {
        "words": words or spec["words"],
        "fixtures": str(directory),
        "fixtures_sha256": sha256 or fixtures_digest(directory),
        "scopes": spec.get("scopes", []),
    }


def profile_document(
    pair: Path, *, password_file: Path | None = None, **changed: Any
) -> dict[str, Any]:
    """The pair's profile with its `conformance` block; a table profile reads its
    password from `password_file`."""
    profile = dict(spec_of(pair)["profile"])
    if password_file is not None:
        profile["password_file"] = str(password_file)
    return {**profile, "conformance": block(pair, **changed)}


async def _no_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
    raise AssertionError("this word's criterion reads through no reader")


def subject(pair: Path, backend: list[ServiceBackend] | None = None, **changed: Any) -> Subject:
    """The pair's spec as the harness qualifies it. A profile's backend is appended to
    `backend`, for the test to close."""
    spec = spec_of(pair)
    if "profile" in spec:
        profile = parse_profile(json.dumps(profile_document(pair, **changed)).encode())
        service = ServiceBackend([profile])
        if backend is not None:
            backend.append(service)
        plan = service.qualification_plan(
            dataclasses.replace(BINDING, profile_digest=profile.digest)
        )
        assert plan is not None
        return plan
    conformance = Conformance.model_validate_json(json.dumps(block(pair, **changed)))
    make_reader = _no_reader
    if "mapping" in spec:
        mapping = load(json.dumps(spec["mapping"]).encode())

        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            assert upstream is not None, "the tests read no upstream live"
            caller = upstream.caller(faults)
            scope = upstream.scope or spec["scope"]
            return MappedReader(mapping, caller, items=[], scope=scope, now=upstream.now)

    elif "scripted" in spec:
        flags = spec["scripted"]

        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            assert upstream is not None, "the tests read no upstream live"
            return ScriptedReader(upstream.caller(faults), upstream.now, **flags)

    identities = spec.get("identities")
    return Subject(
        spec_digest="a" * 64,
        conformance=conformance,
        make_reader=make_reader,
        credential_mode=spec.get("credential_mode", "none"),
        live_ops=tuple(ScriptedOperation(op) for op in spec.get("live_ops", ())),
        identities=None if identities is None else ScriptedIdentities(identities),
    )


async def qualified(subject: Subject, stage: Stage = "offline") -> CapabilityResult:
    deadline = asyncio.get_running_loop().time() + 60
    return await qualify(subject, stage=stage, deadline=deadline, now=lambda: RAN_AT, steps=STEPS)


def outcome(result: CapabilityResult, word: str) -> tuple[str, str]:
    """The word's outcome and reason."""
    (found,) = (r for r in result.results if r.word == word)
    return found.outcome, found.reason
