"""code.scip_ingest: one part of a chunked SCIP delta upload. Size, count and
sequence bounds refuse before any write; a part lands with its sha256; the batch
row is created pending, and written again only for a part that replaces one
stored, once applied or failed too; a part of another upload than the batch's is
refused; completion counts distinct parts received. Where MCP serves the upload
ops, a part is accepted only for a namespace with a repository entry."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import datetime
from typing import Any

import pytest
from pydantic import ValidationError as InputValidationError

from server.code.api.models_ingest import CodeScipIngestInput
from server.code.app import ingest as h
from server.code.app.index.scip_delta import ScipDelta, ScipFile, ScipSymbol
from server.code.store.index.scip_staging import StoredPart
from server.core.errors import BackendUnavailableError, NotFoundError, ValidationError
from server.settings import settings
from tests.unit.claims_fake import memory_claims

BATCH = str(uuid.UUID(int=7))
SHA = "a" * 40


class _Repo:
    def __init__(self, batch: dict[str, Any] | None = None) -> None:
        self.parts: dict[int, tuple[str, str]] = {}
        self.copies: dict[int, frozenset[str]] = {}
        self.batch = batch
        self.upserts: list[dict[str, Any]] = []

    async def insert_scip_part(
        self,
        org: str,
        ns: str,
        batch_id: str,
        seq: int,
        payload: str,
        payload_hash: str,
    ) -> None:
        self.parts[seq] = (payload, payload_hash)
        self.copies[seq] = self.copies.get(seq, frozenset()) | {payload_hash}

    async def stored_scip_part(self, org: str, ns: str, batch_id: str, seq: int) -> StoredPart:
        return StoredPart(self.copies.get(seq, frozenset()), datetime(1970, 1, 1))

    async def get_scip_batch(self, org: str, ns: str, batch_id: str) -> dict[str, Any] | None:
        return self.batch

    async def upsert_scip_batch(self, org: str, ns: str, batch_id: str, **kw: Any) -> None:
        self.upserts.append(kw)
        self.batch = {**kw, "created_at": kw["created_at"] or "t0"}

    async def scip_parts_received(self, org: str, ns: str, batch_id: str, total: int) -> int:
        return len(self.parts)

    async def scip_part_hashes(self, batches: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        return [{"seq": seq, "payload_hash": h} for seq, (_, h) in self.parts.items()]


def _symbol(name: str) -> ScipSymbol:
    return ScipSymbol(qualified_name=name, line_start=1, line_end=2)


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> _Repo:
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    memory_claims(monkeypatch)  # the claim on a new batch's ID
    fake = _Repo()
    monkeypatch.setattr(h, "CodeRepo", lambda: fake)
    return fake


def _ingest(**kw: Any) -> Any:
    args: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "batch_id": BATCH,
        "seq": 0,
        "total_parts": 2,
        "commit_sha": SHA,
        "payload": '{"part": 0}',
        **kw,
    }
    return asyncio.run(h.handle_code_scip_ingest(CodeScipIngestInput(**args)))


def test_parts_land_with_their_hash_and_the_batch_completes_on_the_last(repo: _Repo) -> None:
    first = _ingest(seq=0, payload='{"part": 0}')
    assert (first.parts_received, first.total_parts, first.complete) == (1, 2, False)
    assert repo.parts[0] == ('{"part": 0}', hashlib.sha256(b'{"part": 0}').hexdigest())
    (created,) = repo.upserts
    assert created["status"] == "pending" and created["commit_sha"] == SHA
    assert created["created_at"] is None  # a new batch: the repository stamps it

    last = _ingest(seq=1, payload='{"part": 1}')
    assert (last.parts_received, last.complete) == (2, True)
    # a part that changes nothing of a pending batch writes no record
    assert repo.upserts == [created]


def test_a_re_uploaded_part_counts_once(repo: _Repo) -> None:
    _ingest(seq=0)
    again = _ingest(seq=0)
    assert again.parts_received == 1 and again.complete is False
    assert len(repo.upserts) == 1


@pytest.mark.parametrize("status", ["pending", "applied", "failed"])
@pytest.mark.parametrize(
    "other",
    [{"total_parts": 3}, {"commit_sha": "b" * 40}, {"base_sha": "b" * 40}],
    ids=["count", "commit", "base"],
)
def test_a_part_of_another_upload_is_refused_before_any_write(
    repo: _Repo, other: dict[str, Any], status: str
) -> None:
    """A batch's parts name neither their commit nor their base: a part of another upload
    under its ID would complete with those the first one left."""
    for seq in (0, 1):
        _ingest(seq=seq, payload=f'{{"old": {seq}}}')
    assert repo.batch is not None
    repo.batch["status"] = status
    stored, record = dict(repo.parts), dict(repo.batch)
    repo.upserts.clear()
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        _ingest(seq=0, payload='{"new": 0}', **other)
    assert (repo.parts, repo.batch, repo.upserts) == (stored, record, [])


def test_a_fresh_commit_inherits_no_part_of_an_applied_batch(repo: _Repo) -> None:
    """A delta of two files in two parts, cut before the second path, was applied. The first
    part of another commit's, under the same ID, would read as a whole delta beside the
    second part of the one applied."""

    def parts(commit: str, tag: str) -> list[str]:
        files = [ScipFile(path=p, symbols=[_symbol(f"{p}.{tag}")]) for p in ("a.ts", "b.ts")]
        whole = ScipDelta(commit=commit, files=files).model_dump_json()
        at = whole.index('"b.ts"')
        return [whole[:at], whole[at:]]

    for seq, payload in enumerate(old := parts(SHA, "old")):
        _ingest(seq=seq, payload=payload)
    assert repo.batch is not None
    repo.batch["status"] = "applied"
    newer = "b" * 40
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        _ingest(seq=0, payload=parts(newer, "new")[0], commit_sha=newer)
    assert [repo.parts[seq][0] for seq in (0, 1)] == old
    assert repo.batch["status"] == "applied" and repo.batch["commit_sha"] == SHA


@pytest.mark.parametrize("seq", [0, 1], ids=["the-other-part", "the-part-left"])
def test_an_id_whose_record_expired_before_a_part_of_it_takes_no_new_upload(
    repo: _Repo, seq: int
) -> None:
    """A batch's record is kept 30 days from its first part, and each part 7 days from its
    own insert, so a part sent again late in the record's life outlives it. A new upload
    under the ID, of another commit or the same, would complete with that part."""
    for n in (0, 1):
        _ingest(seq=n, payload=f'{{"old": {n}}}')
    repo.batch = None
    del repo.parts[0], repo.copies[0]
    repo.upserts.clear()
    for commit in ("b" * 40, SHA):
        with pytest.raises(ValidationError, match="takes a batch_id of its own"):
            _ingest(seq=seq, payload='{"new": 0}', commit_sha=commit)
    assert (repo.batch, repo.upserts, set(repo.parts)) == (None, [], {1})


def test_a_part_whose_batch_another_upload_took_as_it_landed_is_refused(repo: _Repo) -> None:
    """An ingest pod of the release before gives the batch's record to another commit's
    upload between this part's read of the record and its landing: the part does not take
    the record back, which would leave its batch the other upload's parts."""
    _ingest(seq=0)
    repo.upserts.clear()
    insert = repo.insert_scip_part

    async def lands(*args: Any, **kw: Any) -> None:
        await insert(*args, **kw)
        assert repo.batch is not None
        repo.batch["commit_sha"] = "b" * 40

    repo.insert_scip_part = lands  # type: ignore[method-assign]
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        _ingest(seq=1)
    assert repo.upserts == []


def test_a_pending_batch_is_recorded_again_for_a_part_of_other_bytes(repo: _Repo) -> None:
    """The batch keeps the time it was created at, and its record is the newest again, so an
    apply that read it before settles nothing."""
    _ingest(seq=0)
    _ingest(seq=0, payload="{}")
    created, again = repo.upserts
    assert again == {**created, "created_at": "t0"}


@pytest.mark.parametrize("status", ["applied", "failed"])
def test_a_late_part_never_resets_a_settled_batch_to_pending(repo: _Repo, status: str) -> None:
    repo.batch = {"status": status, "created_at": "t0", "total_parts": 2, "commit_sha": SHA}
    _ingest(seq=1)
    assert repo.upserts == []
    assert repo.batch["status"] == status


@pytest.mark.parametrize("status", ["applied", "failed"])
@pytest.mark.parametrize("settled", ["before", "while-it-lands"])
@pytest.mark.parametrize("sent", ["other-bytes", "the-same"])
def test_a_settled_batch_is_pending_again_only_for_a_part_that_replaces_its_own(
    repo: _Repo, sent: str, settled: str, status: str
) -> None:
    """The apply settles the batch before the upload reads its record, or between that read
    and the part's landing. A part of other bytes than the one stored is not what the apply
    read: the batch is pending again. A part that repeats the one stored, as a request sent
    again does, leaves it settled."""
    _ingest(seq=1, payload="{}")
    repo.upserts.clear()
    done = {"status": status, "created_at": "t0", "total_parts": 2, "commit_sha": SHA}
    repo.batch = done if settled == "before" else {**done, "status": "pending"}
    insert = repo.insert_scip_part

    async def lands(*args: Any, **kw: Any) -> None:
        await insert(*args, **kw)
        if settled == "while-it-lands":
            repo.batch = done

    repo.insert_scip_part = lands  # type: ignore[method-assign]
    _ingest(seq=1, payload='{"new": 1}' if sent == "other-bytes" else "{}")
    if sent == "the-same":
        assert repo.batch == done and repo.upserts == []
        return
    assert repo.batch is not None and repo.batch["status"] == "pending"
    assert {u["created_at"] for u in repo.upserts} == {"t0"}


@pytest.mark.parametrize("status", ["applied", "failed"])
@pytest.mark.parametrize("held", ["pending", "settled"])
@pytest.mark.parametrize("replaces", [True, False])
def test_a_part_sent_again_after_its_insert_got_no_answer_counts_as_the_one_it_was(
    repo: _Repo, replaces: bool, held: str, status: str
) -> None:
    """A part lands, but its insert gets no answer, so the upload records nothing, and the
    apply settles the batch on the parts it read before. Sent again, the part repeats the
    newest copy stored: where that copy replaced another, the batch is pending again, and
    where it was the first, as the apply read it or no apply did, the batch stays settled."""
    if replaces:
        _ingest(seq=1, payload="{}")
    done = {"status": status, "created_at": "t0", "total_parts": 2, "commit_sha": SHA}
    repo.batch = done if held == "settled" else {**done, "status": "pending"}
    repo.upserts.clear()
    insert = repo.insert_scip_part

    async def unanswered(*args: Any, **kw: Any) -> None:
        await insert(*args, **kw)
        raise BackendUnavailableError("no answer")

    repo.insert_scip_part = unanswered  # type: ignore[method-assign]
    with pytest.raises(BackendUnavailableError):
        _ingest(seq=1, payload='{"new": 1}')
    repo.insert_scip_part = insert  # type: ignore[method-assign]
    repo.batch = done
    _ingest(seq=1, payload='{"new": 1}')
    assert repo.batch["status"] == ("pending" if replaces else status)


@pytest.mark.parametrize("status", ["pending", "applied"])
@pytest.mark.parametrize(("held", "sent"), [("scip-typescript", "scip-python"), ("", "scip-go")])
def test_a_part_of_another_tier_is_refused_before_any_write(
    repo: _Repo, status: str, held: str, sent: str
) -> None:
    """A batch's parts name no producer, so the apply reads them as the tier its record
    names: a part of another tier under its ID is refused."""
    repo.batch = {
        "status": status,
        "created_at": "t0",
        "total_parts": 2,
        "commit_sha": SHA,
        "producer": held,
    }
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        _ingest(producer=sent)
    assert repo.parts == {} and repo.upserts == []


def test_a_part_of_the_same_tier_under_another_name_lands(repo: _Repo) -> None:
    repo.batch = {
        "status": "pending",
        "created_at": "t0",
        "total_parts": 2,
        "commit_sha": SHA,
        "producer": "typescript",
    }
    assert _ingest(producer="scip-typescript").parts_received == 1
    assert repo.upserts == [] and repo.batch["producer"] == "typescript"


def test_a_part_that_lands_after_another_s_was_applied_makes_the_batch_pending(
    repo: _Repo,
) -> None:
    """Two first uploads of one batch of one part, of different bytes. Neither finds a part
    stored before its own, and the first's is applied before the second's lands."""
    insert = repo.insert_scip_part

    async def lands(*args: Any, **kw: Any) -> None:
        repo.insert_scip_part = insert  # type: ignore[method-assign]
        first = {"batch_id": BATCH, "total_parts": 1, "commit_sha": SHA}
        await h.handle_code_scip_ingest(
            CodeScipIngestInput(org="o", namespace="n", seq=0, payload='{"first": 1}', **first)
        )
        assert repo.batch is not None
        repo.batch["status"] = "applied"
        await insert(*args, **kw)

    repo.insert_scip_part = lands  # type: ignore[method-assign]
    assert _ingest(total_parts=1, payload='{"second": 1}').complete is True
    assert repo.batch is not None and repo.batch["status"] == "pending"


def test_two_first_uploads_of_one_batch_id_keep_the_tier_of_the_first(repo: _Repo) -> None:
    """Two first uploads of one batch ID, of two tiers. The first reserves the batch's tier
    with its record before it stores its part, so the second, sent while the first is
    paused after its part, reads that record and is refused before any write. Unreserved,
    its part would replace the first's under the record the first writes after it, and the
    apply would read it as the first's tier. The claim the two meet at is the next test's."""
    stored, resume = asyncio.Event(), asyncio.Event()
    insert = repo.insert_scip_part

    async def paused(*args: Any, **kw: Any) -> None:
        await insert(*args, **kw)
        payload = args[4]
        if payload == '{"ts": 0}':
            stored.set()
            await resume.wait()

    repo.insert_scip_part = paused  # type: ignore[method-assign]

    def part(producer: str, payload: str) -> CodeScipIngestInput:
        return CodeScipIngestInput(
            org="o",
            namespace="n",
            batch_id=BATCH,
            seq=0,
            total_parts=1,
            commit_sha=SHA,
            payload=payload,
            producer=producer,
        )

    async def race() -> None:
        first = asyncio.create_task(h.handle_code_scip_ingest(part("scip-typescript", '{"ts": 0}')))
        await stored.wait()
        try:
            with pytest.raises(ValidationError, match="takes a batch_id of its own"):
                await h.handle_code_scip_ingest(part("scip-python", '{"py": 0}'))
        finally:
            resume.set()
        assert (await first).complete is True

    asyncio.run(race())
    assert repo.parts == {0: ('{"ts": 0}', hashlib.sha256(b'{"ts": 0}').hexdigest())}
    assert repo.batch is not None and repo.batch["producer"] == "scip-typescript"
    assert {u["producer"] for u in repo.upserts} == {"scip-typescript"}


def test_a_first_upload_that_finds_no_record_waits_for_the_claim_and_reads_the_record_there(
    repo: _Repo,
) -> None:
    """Two first uploads of one batch ID, of two tiers, both read no record before the
    claim: the first is paused as it writes its record under the claim on the ID. The
    second waits for that claim, reads the first's record under it, and is refused before
    any write."""
    writing, resume, unclaimed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    upsert, get = repo.upsert_scip_batch, repo.get_scip_batch
    reads: list[dict[str, Any] | None] = []

    async def paused(org: str, ns: str, batch_id: str, **kw: Any) -> None:
        if kw["producer"] == "scip-typescript" and not writing.is_set():
            writing.set()
            await resume.wait()
        await upsert(org, ns, batch_id, **kw)

    async def read(org: str, ns: str, batch_id: str) -> dict[str, Any] | None:
        found = await get(org, ns, batch_id)
        reads.append(found)
        if len(reads) == 3:  # the first's two reads, then the second's before the claim
            unclaimed.set()
        return found

    repo.upsert_scip_batch = paused  # type: ignore[method-assign]
    repo.get_scip_batch = read  # type: ignore[method-assign]

    def part(producer: str, payload: str) -> CodeScipIngestInput:
        return CodeScipIngestInput(
            org="o",
            namespace="n",
            batch_id=BATCH,
            seq=0,
            total_parts=1,
            commit_sha=SHA,
            payload=payload,
            producer=producer,
        )

    async def race() -> None:
        first = asyncio.create_task(h.handle_code_scip_ingest(part("scip-typescript", '{"ts": 0}')))
        await writing.wait()
        second = asyncio.create_task(h.handle_code_scip_ingest(part("scip-python", '{"py": 0}')))
        await unclaimed.wait()
        await asyncio.sleep(0.05)
        assert not second.done() and reads[2] is None
        resume.set()
        with pytest.raises(ValidationError, match="takes a batch_id of its own"):
            await second
        assert (await first).complete is True

    asyncio.run(race())
    assert repo.parts == {0: ('{"ts": 0}', hashlib.sha256(b'{"ts": 0}').hexdigest())}
    assert repo.batch is not None and repo.batch["producer"] == "scip-typescript"


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"seq": 2, "total_parts": 2}, "seq 2 outside"),
        ({"total_parts": 513}, "exceeds max 512"),
    ],
)
def test_out_of_range_parts_are_refused_before_any_write(
    repo: _Repo, override: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        _ingest(**override)
    assert repo.parts == {} and repo.upserts == []


def test_an_oversized_part_is_refused_before_any_write(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_scip_max_part_bytes", 8)
    with pytest.raises(ValidationError, match="max 8"):
        _ingest(payload="é" * 5)  # 10 bytes in UTF-8, 5 characters
    assert repo.parts == {}


@pytest.mark.parametrize("sha", ["--output=/tmp/x", "abc", "g" * 40])
def test_a_commit_that_is_not_a_sha_is_refused_at_the_input(sha: str) -> None:
    with pytest.raises(InputValidationError):
        CodeScipIngestInput(batch_id=BATCH, seq=0, total_parts=1, payload="{}", commit_sha=sha)


@pytest.mark.parametrize("batch_id", ["not-a-uuid-at-all", "g" * 32, "12345678"])
def test_a_batch_id_that_is_not_a_uuid_is_refused_at_the_input(batch_id: str) -> None:
    # the staging tables key on a UUID column: a bad id is the caller's 422, not a failed insert
    with pytest.raises(InputValidationError, match="must be a UUID"):
        CodeScipIngestInput(batch_id=batch_id, seq=0, total_parts=1, payload="{}")


def test_the_input_schema_says_the_batch_id_is_a_uuid() -> None:
    schema = CodeScipIngestInput.model_json_schema()
    assert schema["properties"]["batch_id"]["format"] == "uuid"


@pytest.mark.parametrize("spelling", ["hex", "dashed"])
def test_both_uuid_spellings_are_accepted_as_sent(repo: _Repo, spelling: str) -> None:
    # scip_to_delta.py sends uuid4().hex, without dashes
    batch_id = uuid.UUID(int=9).hex if spelling == "hex" else str(uuid.UUID(int=9))
    out = _ingest(batch_id=batch_id, total_parts=1)
    assert out.complete is True and out.batch_id == batch_id


# -- an upload a pass hands off is fenced by that pass's entry lease -------------


@pytest.fixture
def lock_table(monkeypatch: pytest.MonkeyPatch) -> Any:
    from tests.unit.claims_fake import FakeLockTable

    ch = FakeLockTable()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


_LEASE = "scip_entry:o/n"


def test_a_part_from_a_pass_that_lost_its_entry_lease_is_refused(
    repo: _Repo, lock_table: Any
) -> None:
    """Another host took the entry over: the old pass's upload must not complete a batch."""
    lock_table.seed(_LEASE, "other-host:7:zz")
    with pytest.raises(h.EntryLeaseNotHeld):
        _ingest(entry_lease_holder="this-host:1:aa")
    assert repo.parts == {} and repo.upserts == []
    lock_table.keys.clear()  # released: the pass is over, its upload no longer fenced in
    with pytest.raises(h.EntryLeaseNotHeld):
        _ingest(entry_lease_holder="this-host:1:aa")
    assert repo.parts == {}


def test_a_part_from_the_holder_lands(repo: _Repo, lock_table: Any) -> None:
    lock_table.seed(_LEASE, "this-host:1:aa")
    assert _ingest(entry_lease_holder="this-host:1:aa").parts_received == 1
    lock_table.seed(_LEASE, "this-host:1:aa", stale=True)  # expired: takeable by another host
    with pytest.raises(h.EntryLeaseNotHeld):
        _ingest(seq=1, entry_lease_holder="this-host:1:aa")
    assert set(repo.parts) == {0}


def test_an_unfenced_upload_reads_no_lease(repo: _Repo, lock_table: Any) -> None:
    """CI pushes name no holder: no lease is read and the part lands."""
    lock_table.seed(_LEASE, "other-host:7:zz")
    assert _ingest().parts_received == 1
    assert lock_table.sql == []


# -- where MCP serves the upload ops, an upload needs a repository entry ----------


def test_an_upload_needs_a_repository_entry_only_where_mcp_serves_the_upload_ops(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over MCP every writer of some namespace reaches the op, so such a deployment
    takes uploads for its repositories only; elsewhere the op is as open as before."""
    assert _ingest().parts_received == 1  # off: `o/n` has no entry and the part lands
    monkeypatch.setattr(settings, "mcp_code_upload_tools", True)
    with pytest.raises(NotFoundError, match="o/n is not a repository index") as refused:
        _ingest(seq=1)
    assert "LOOM_MCP_CODE_UPLOAD_TOOLS" in refused.value.message
    assert set(repo.parts) == {0} and len(repo.upserts) == 1


@pytest.mark.parametrize("source", ["config", "registry"])
def test_an_operators_entry_and_one_added_through_the_api_both_take_uploads(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from server.code.domain.index import repos

    monkeypatch.setattr(settings, "mcp_code_upload_tools", True)
    if source == "config":
        entry = '[{"org": "o", "namespace": "n", "repo": "acme/widgets"}]'
        monkeypatch.setattr(settings, "code_repos_json", entry)
    else:
        monkeypatch.setattr(settings, "code_self_service_enabled", True)
        for name in ("_registry_repos", "_registry_namespaces", "_page_namespaces"):
            monkeypatch.setattr(repos, name, getattr(repos, name))  # put back afterwards
        added = repos.RepoConfig(
            org="o",
            namespace="n",
            repo="acme/widgets",
            git_dir="",
            git_remote="",
            git_branch="main",
            path_prefixes=(),
            github_token="",
            source="registry",
            row_kind="page",
        )
        repos.set_registry_repos([added], frozenset({("o", "n")}))
    assert _ingest().parts_received == 1


def test_an_upload_waits_for_the_registry_read_where_mcp_serves_the_upload_ops(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until the self-service registry is read, which namespaces have an entry is not
    known: the op answers 503 and stores nothing."""
    from server.code.domain.index import repos

    monkeypatch.setattr(settings, "mcp_code_upload_tools", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    with pytest.raises(repos.RegistryUnread):
        _ingest()
    assert repo.parts == {} and repo.upserts == []


def test_clickhouse_only_keeps_parts_in_clickhouse_with_a_bucket_configured(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """The bucket holds compiler-tier parts only under the Postgres authority."""
    from server.core import object_store
    from tests.unit.s3_fake import FakeS3

    bucket = FakeS3()
    monkeypatch.setattr(object_store, "_client", lambda: bucket)
    settings_override(
        storage_authority="clickhouse", document_s3_bucket="b", document_object_store="s3"
    )
    _ingest(seq=0, payload='{"part": 0}')
    assert repo.parts[0][0] == '{"part": 0}' and bucket.objects == {}
