"""A target a `reads_as` mapping adds names no person, and a mapping that adds one is a
confirmed widening: its dry run answers, per label and target, the copies whose list names
the target and the hash that confirms the mapping, writing nothing; the change refuses
without that hash or with a stale one, and a change that only removes targets needs none
and reads no directory. The registry, the lease, the directory and the copies are
fakes."""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import reader_identity
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.core.errors import (
    BadConfigError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceUpdateInput,
    ReadsAsLabel,
    ReadsAsTarget,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.settings import settings

SID = "11111111-2222-4333-8444-555555555555"
PERSON = "ann@example.com"
SERVICE = "svc-desk@example.com"
UNREAD = "desk@example.com"


def _source(**changes: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {"access": MIRRORED_ACCESS, "credential_mode": "shared"}
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="drive",
        kind="gdrive",
        source_id=SID,
        **{**fields, **changes},
    )


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.held = _source(reads_as={"desk": ("group:support",)})
        self.written: list[KnowledgeSource] = []
        self.counted: list[Mapping[tuple[str, str], Any]] = []
        self.resolved: list[str] = []
        self.directory_down = False
        # Whether the copies are counted, or the mirror is past what one count reads.
        self.counts = True

        async def admin(org: str, namespace: str, **_: Any) -> None:
            return None

        @contextlib.asynccontextmanager
        async def lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
            yield

        async def fresh(src: KnowledgeSource, op: str) -> KnowledgeSource:
            return self.held

        async def insert(src: KnowledgeSource, **_: Any) -> None:
            self.written.append(src)

        async def resolve(org: str, subject: str, **_: Any) -> ReaderIdentity | None:
            self.resolved.append(subject)
            if self.directory_down:
                raise ConnectionError("directory down")
            if subject == PERSON:
                return ReaderIdentity("ann", frozenset({PERSON}), frozenset())
            return ReaderIdentity(subject, frozenset(), frozenset())

        async def items_named(
            org: str, targets_of: Mapping[tuple[str, str], Sequence[str]]
        ) -> dict[tuple[str, str], dict[str, int | None]]:
            self.counted.append(targets_of)
            n = 7 if self.counts else None
            return {key: {t: n for t in named} for key, named in targets_of.items()}

        async def without_bot(org: str, mapping: Mapping[str, Sequence[str]]) -> list[str]:
            return []

        monkeypatch.setattr(source_ops, "_require_source_admin", admin)
        monkeypatch.setattr(source_ops, "sources_lease", lease)
        monkeypatch.setattr(source_ops, "_fresh_under_lease", fresh)
        monkeypatch.setattr(source_ops.store, "insert_source", insert)
        monkeypatch.setattr(reader_identity, "resolve_reader", resolve)
        monkeypatch.setattr(source_ops, "items_named", items_named)
        monkeypatch.setattr(source_ops, "_labels_without_bot", without_bot)

    async def update(self, mapping: dict[str, list[str]], **sent: Any) -> Any:
        input = KnowledgeSourceUpdateInput(
            org="acme", namespace="docs", name="drive", reads_as=mapping, **sent
        )
        request_work.begin()
        return await source_ops._set_reads_as(self.held, input, mapping)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


async def test_a_mapping_that_adds_a_person_is_refused_and_writes_nothing(
    world: _World,
) -> None:
    with pytest.raises(ValidationError) as refused:
        await world.update({"desk": ["group:support", f"user:{PERSON}", f"user:{SERVICE}"]})
    assert refused.value.code == "VALIDATION_FAILED" and refused.value.status_code == 422
    assert refused.value.extra["reason"] == "reads_as_person"
    assert refused.value.extra["targets"] == [f"user:{PERSON}"]
    assert "consented delegation" in str(refused.value)
    # Each user target added is read; a group is never a person.
    assert sorted(world.resolved) == [PERSON, SERVICE]
    assert world.written == [] and world.counted == []
    # The dry run refuses it the same way, before anything is counted.
    with pytest.raises(ValidationError):
        await world.update({"desk": [f"user:{PERSON}"]}, dry_run=True)
    assert world.counted == []


async def test_a_directory_that_cannot_be_read_refuses_a_mapping_that_adds_a_user(
    world: _World,
) -> None:
    world.directory_down = True
    with pytest.raises(ConnectionError):
        await world.update({"desk": [f"user:{SERVICE}"]}, preview_sha256="0" * 64)
    assert world.written == []


async def test_only_the_targets_a_mapping_adds_are_read(world: _World) -> None:
    """Fails when a change's person check reads the directory for a target the source
    already maps: a narrowing would then fail while the directory is down, and one keeping
    a target that has since become a person would be refused rather than stored."""
    world.held = _source(reads_as={"desk": (f"user:{PERSON}", f"user:{SERVICE}")})
    world.directory_down = True
    await world.update({"desk": [f"user:{PERSON}"]})
    assert world.resolved == [] and [w.reads_as for w in world.written] == [
        {"desk": (f"user:{PERSON}",)}
    ]
    # A widening reads the target it adds alone, under the lease against the fresh row.
    world.directory_down = False
    world.held = world.written[-1]
    previewed = await world.update({"desk": [f"user:{PERSON}", f"user:{SERVICE}"]}, dry_run=True)
    # The dry run reads the kept target too, through the cache, to mark what it admits.
    assert world.resolved == [SERVICE, PERSON]
    await world.update(
        {"desk": [f"user:{PERSON}", f"user:{SERVICE}"]}, preview_sha256=previewed.preview_sha256
    )
    assert world.resolved == [SERVICE, PERSON, SERVICE]


async def test_the_dry_run_counts_no_copy_for_a_kept_target_that_admits_nothing(
    world: _World,
) -> None:
    """Fails when the dry run counts copies for a target the source maps that Loom now
    knows as a person, or could not read: a bot reads nothing through it, so the count
    would claim copies no bot reads. Fails too when a target it could not read is called
    a person."""
    world.held = _source(reads_as={"desk": (f"user:{PERSON}",)})
    out = await world.update({"desk": ["group:eng", f"user:{PERSON}"]}, dry_run=True)
    assert out.reads_as_preview == [
        ReadsAsLabel(
            label="desk",
            targets=[
                ReadsAsTarget(target="group:eng", items=7),
                ReadsAsTarget(target=f"user:{PERSON}", items=0, refused="reads_as_person"),
            ],
        )
    ]
    assert world.counted == [{("docs", SID): {"group:eng"}}]
    # A kept target whose read fails admits nothing either, and is marked as unchecked;
    # the dry run still answers.
    world.held = _source(reads_as={"desk": (f"user:{SERVICE}",)})
    world.directory_down = True
    out = await world.update({"desk": ["group:eng", f"user:{SERVICE}"]}, dry_run=True)
    assert out.reads_as_preview is not None
    assert out.reads_as_preview[0].targets[1] == ReadsAsTarget(
        target=f"user:{SERVICE}", items=0, refused="unchecked"
    )
    assert world.written == []


def test_the_served_dry_run_leaves_refused_out_where_a_target_admits(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer served over HTTP carries `"refused": null` for a target that
    admits its copies: the bot dry run leaves the key out, so one model would go out in
    two shapes."""
    import server.transport.http as http

    async def held(org: str, namespace: str, name: str) -> KnowledgeSource:
        return world.held

    world.held = _source(reads_as={"desk": (f"user:{PERSON}",)})
    monkeypatch.setattr(source_ops, "_source_or_404", held)
    # The counts are fakes, so the request reads no mirror and owes no marked ledger row.
    monkeypatch.setattr(source_ops.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(http, "emit_agent_event", lambda **kw: None)
    served = FastAPI()
    http.attach(served)
    body = {
        "org": "acme",
        "namespace": "docs",
        "name": "drive",
        "reads_as": {"desk": ["group:eng", f"user:{PERSON}"]},
        "dry_run": True,
    }
    answer = TestClient(served).post("/v1/knowledge.source.update", json=body)
    assert answer.status_code == 200, answer.text[:400]
    assert answer.json()["reads_as_preview"] == [
        {
            "label": "desk",
            "targets": [
                {"target": "group:eng", "items": 7},
                {"target": f"user:{PERSON}", "items": 0, "refused": "reads_as_person"},
            ],
        }
    ]
    assert world.written == []


async def test_a_mirror_past_the_count_bound_answers_no_count_and_still_confirms(
    world: _World,
) -> None:
    """Fails when a source whose mirror is too large to count gets no hash, so no mapping
    that adds a target could ever be stored on it, or when its counts read as 0."""
    mapping = {"desk": ["group:eng", "group:support"]}
    world.counts = False
    out = await world.update(mapping, dry_run=True)
    assert out.reads_as_preview == [
        ReadsAsLabel(
            label="desk",
            targets=[
                ReadsAsTarget(target="group:eng", items=None),
                ReadsAsTarget(target="group:support", items=None),
            ],
        )
    ]
    await world.update(mapping, preview_sha256=out.preview_sha256)
    [written] = world.written
    assert written.reads_as == {"desk": ("group:eng", "group:support")}


async def test_the_dry_run_counts_each_target_and_answers_the_hash_writing_nothing(
    world: _World,
) -> None:
    mapping = {"desk": ["group:support", f"user:{SERVICE}"], "ops": ["group:oncall"]}
    out = await world.update(mapping, dry_run=True)
    assert world.written == []
    assert world.counted == [{("docs", SID): {"group:support", f"user:{SERVICE}", "group:oncall"}}]
    assert out.reads_as_preview == [
        ReadsAsLabel(
            label="desk",
            targets=[
                ReadsAsTarget(target="group:support", items=7),
                ReadsAsTarget(target=f"user:{SERVICE}", items=7),
            ],
        ),
        ReadsAsLabel(label="ops", targets=[ReadsAsTarget(target="group:oncall", items=7)]),
    ]
    assert out.reads_as == {"desk": ["group:support", f"user:{SERVICE}"], "ops": ["group:oncall"]}
    assert len(out.preview_sha256) == 64
    # The hash names the mapping: the same mapping sent in another order hashes the same.
    again = await world.update(
        {"ops": ["group:oncall"], "desk": [f"user:{SERVICE}", "group:support"]}, dry_run=True
    )
    assert again.preview_sha256 == out.preview_sha256
    # The confirm with it writes the mapping.
    confirmed = await world.update(mapping, preview_sha256=out.preview_sha256)
    [written] = world.written
    assert written.reads_as == {
        "desk": ("group:support", f"user:{SERVICE}"),
        "ops": ("group:oncall",),
    }
    assert confirmed.reads_as_preview is None and confirmed.preview_sha256 == ""


async def test_a_dry_run_on_a_request_that_cannot_be_marked_counts_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(source_ops.request_work, "mark_mirrored", lambda: False)
    with pytest.raises(source_ops.BackendUnavailableError):
        await world.update({"desk": ["group:support"]}, dry_run=True)
    assert world.counted == []


async def test_a_widening_without_its_dry_run_is_refused(world: _World) -> None:
    with pytest.raises(PreconditionFailedError) as refused:
        await world.update({"desk": ["group:support", "group:eng"]})
    assert refused.value.code == "PRECONDITION_FAILED" and refused.value.status_code == 409
    assert refused.value.extra["reason"] == "preview_required"
    assert world.written == []


async def test_a_stale_hash_is_refused(world: _World) -> None:
    previewed = await world.update({"desk": ["group:support", "group:eng"]}, dry_run=True)
    # Another mapping than the one previewed.
    with pytest.raises(PreconditionFailedError) as refused:
        await world.update(
            {"desk": ["group:support", "group:all"]}, preview_sha256=previewed.preview_sha256
        )
    assert refused.value.extra["reason"] == "preview_changed"
    # The same mapping on a source added again under the name since the dry run.
    world.held = dataclasses.replace(world.held, source_id="99999999-2222-4333-8444-555555555555")
    with pytest.raises(PreconditionFailedError) as replaced:
        await world.update(
            {"desk": ["group:support", "group:eng"]}, preview_sha256=previewed.preview_sha256
        )
    assert replaced.value.extra["reason"] == "preview_changed"
    assert world.written == []


async def test_a_change_that_only_removes_targets_needs_no_dry_run(world: _World) -> None:
    world.held = _source(reads_as={"desk": ("group:support", "group:eng")})
    await world.update({"desk": ["group:support"]})
    await world.update({})
    assert [w.reads_as for w in world.written] == [{"desk": ("group:support",)}, {}]
    # A hash sent with a narrowing must still be this mapping's.
    with pytest.raises(PreconditionFailedError):
        await world.update({}, preview_sha256="0" * 64)


async def test_a_dry_run_sent_without_a_mapping_is_refused(world: _World) -> None:
    for sent in ({"dry_run": True}, {"preview_sha256": "0" * 64}):
        input = KnowledgeSourceUpdateInput(org="acme", namespace="docs", name="drive", **sent)
        with pytest.raises(BadConfigError) as refused:
            await source_ops._update(world.held, input)
        assert refused.value.extra["reason"] == "nothing_to_preview"


async def test_a_mapping_is_still_changed_alone(world: _World) -> None:
    with pytest.raises(BadConfigError) as refused:
        await world.update({"desk": ["group:support"]}, dry_run=True, paused=True)
    assert refused.value.extra["reason"] == "reads_as_alone"
    assert "paused" in str(refused.value) and "dry_run" not in str(refused.value)


def test_the_audit_row_says_whether_the_mapping_was_a_dry_run() -> None:
    sent = KnowledgeSourceUpdateInput(
        org="acme", namespace="docs", name="drive", reads_as={"desk": ["group:eng"]}, dry_run=True
    )
    subject = source_ops.source_update_audit_subject(
        sent, {"name": "drive", "reads_as": {"desk": ["group:eng"]}}
    )
    assert subject["dry_run"] is True and subject["reads_as"] == {"desk": 1}


async def test_inspect_lists_a_target_whose_lookup_failed_apart_from_a_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when inspect calls a mapped user whose lookup failed a person, so a source's
    admins read a service mailbox as a person's address during a directory outage, or
    leaves it unmarked, so nothing says it admits no bot."""

    async def resolve(org: str, subject: str, **_: Any) -> ReaderIdentity:
        if subject == UNREAD:
            raise ConnectionError("directory down")
        return ReaderIdentity(subject, frozenset(), frozenset())

    class _Admin:
        async def admin(self, src: KnowledgeSource) -> bool:
            return True

    monkeypatch.setattr(reader_identity, "resolve_reader", resolve)
    monkeypatch.setattr(type(source_ops.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(source_ops, "current_auth", lambda: object())
    mapping = {"desk": ("group:support", f"user:{SERVICE}", f"user:{UNREAD}")}
    shown = await source_ops._reads_as_shown(_source(reads_as=mapping), _Admin())  # type: ignore[arg-type]
    assert shown == source_ops._ReadsAsShown(
        mapping={"desk": ["group:support", f"user:{SERVICE}", f"user:{UNREAD}"]},
        persons=[],
        unchecked=[f"user:{UNREAD}"],
    )
