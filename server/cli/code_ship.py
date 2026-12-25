"""`loom code ship`: send this instance's index of an entry to the Loom deployment that
serves it, as a complete snapshot or a delta, and follow it there until it is applied.

It runs on the indexer instance, the one that indexes the entry, and addresses the
serving deployment's entry of the same namespace name (a chunk's id holds the namespace)
with the token in LOOM_SHIP_TOKEN: a writer of that namespace, whose org is the serving
org. One run:

1. reads the serving entry (`code.paths_status` without a batch id) and refuses when its
   shape or format version differs from this instance's entry, before any part is cut;
2. finishes its own batch from the spool when one waits there: uploads the parts the
   deployment lacks and follows it;
3. reads the next shipment under the entry's refresh lease (`paths_ship.plan`: a complete
   snapshot or a delta from the serving head), cuts it into parts in the spool, uploads
   them part 0 first and follows the batch until it is applied or failed. A delta that
   fails is followed by one complete snapshot.

The spool also records the last batch the serving deployment applied: its id and the row
version its rows were read after. A delta follows it only while the serving entry names that
batch as the one it applied last, and holds every path with a row written since, so a row
the indexer rewrites without a commit naming its path (a dependent re-extracted, a path its
rules now refuse retired, a heal) is sent too.

Exit codes: 0 sent or nothing to send, 75 retry later (a batch left in the spool is
finished by the next run), 2 refused. Each step and each change of a batch's state is a
JSON line on standard output.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from server.cli import _client
from server.cli.code_run import _local_entry, _repo_cfg, _run
from server.code.app.index import gitrepo, paths_ship
from server.code.app.index.repo_modes import lock_file_mode, open_lock_file
from server.code.domain.index import path_snapshot
from server.code.domain.index.compiler_tiers import state_value
from server.code.domain.index.path_snapshot import PathsHeader
from server.code.domain.index.repos import RepoConfig
from server.core import pg
from server.core.ch import sequential_reads
from server.core.errors import (
    BackendTimeoutError,
    BackendUnavailableError,
    OverloadedError,
    error_class,
)
from server.core.file_lock import lock_exclusive
from server.settings import settings

# The variable that holds the serving deployment's token; never an argument.
SHIP_TOKEN_ENV = "LOOM_SHIP_TOKEN"
SENT, REFUSED, RETRY = 0, 2, 75
# How often a followed batch's status is read: about a quarter of the apply's interval.
POLL_S = 15.0  # not a setting: the apply pass runs every 60 seconds
# How long one run follows a batch; the next run follows it on from the spool.
FOLLOW_S = 3600.0  # not a setting: a scheduler runs the command again
# How many times one call is sent while the deployment answers that it is busy.
SENDS = 5  # not a setting: a retry after the wait the deployment names
# The longest wait taken before a call is sent again.
_LONGEST_WAIT_S = 300.0  # not a setting: a bound on the wait the deployment names
# The default spool, under the instance's var directory.
DEFAULT_SPOOL = "var/code_ship"
# The read slack in Postgres mode: the skew between a worker's clock and this host's.
_CLOCK_SLACK_S = 300.0  # not a setting: far above the skew of synchronized clocks


def default_read_slack_s() -> float:
    """How long before a shipment's read the row version it records sits, so the next delta
    sends the paths written this long before the read again. A row's version is taken by the
    process that builds it, and the ingest pass, `loom code backfill` and `loom code
    reconcile --heal` insert a round's rows when the round ends (`RoundReads`). The backfill
    and the heal hold the entry's refresh lease, which the read takes, from the build to the
    insert, and so does the pass in Postgres mode, where the slack covers clock skew alone.
    Under ClickHouse alone the pass takes no refresh lease, nor does a backfill or a heal
    whose lease store did not answer, and a read can fall between the two: two pass caps, as
    the supervisor cancels a pass at `code_ingest_max_pass_seconds` and the round it cancels
    still inserts its rows. Nothing caps a backfill or heal round, so for one of those the
    slack covers only a round shorter than two caps."""
    if pg.enabled():
        return _CLOCK_SLACK_S
    return 2.0 * settings.code_ingest_max_pass_seconds


class Stop(Exception):
    """A run ends with exit `code`, saying `message` on standard error."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class Answer:
    """One answer of the serving deployment: its HTTP status (0 when no Loom answer
    came) and its JSON object."""

    status: int
    body: dict[str, Any]

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def _detail(self) -> dict[str, Any]:
        detail = self.body.get("detail")
        return detail if isinstance(detail, dict) else {}

    @property
    def retryable(self) -> bool:
        """Whether the same call may succeed later: as the deployment's error body says,
        else as the error catalogue classes the status (a proxy's 502 or 504), and always
        when no answer came."""
        said = self._detail.get("retryable")
        if isinstance(said, bool):
            return said
        return self.status == 0 or error_class(self.code, self.status)[1]

    @property
    def code(self) -> str:
        return str(self._detail.get("code") or "")

    @property
    def wait_s(self) -> float:
        hint = self._detail.get("retry_after_s")
        if not isinstance(hint, int | float):
            return 5.0  # a busy answer that names no wait
        return min(max(float(hint), 1.0), _LONGEST_WAIT_S)

    def line(self) -> str:
        if self.status == 0:
            return f"no answer from the serving deployment: {self.body.get('detail')}"
        return _client.detail_line(self.status, "", _client.answered_detail(self.body))

    def refusal(self) -> Stop:
        """The end of a run this answer refuses: retry later when the deployment may
        answer otherwise then."""
        return Stop(RETRY if self.retryable else REFUSED, self.line())


class Serving(Protocol):
    """The serving deployment, as the token in LOOM_SHIP_TOKEN reaches it."""

    async def whoami(self) -> Answer: ...

    async def call(self, op: str, body: dict[str, Any], *, timeout_s: float) -> Answer: ...


class HttpServing:
    """The serving deployment at `base` over HTTP, each request signed with `token`."""

    def __init__(self, base: str, token: str) -> None:
        self._base, self._token = base.rstrip("/"), token

    async def whoami(self) -> Answer:
        url = f"{self._base}/v1/whoami"
        return Answer(*await asyncio.to_thread(_client.get_json, url, self._token, 30.0))

    async def call(self, op: str, body: dict[str, Any], *, timeout_s: float) -> Answer:
        sent = await asyncio.to_thread(
            _client.post_op, self._base, op, body, self._token, timeout_s
        )
        answer = Answer(*sent)
        if answer.ok:
            _client.count_notes(answer.body)
        return answer


@dataclass(frozen=True)
class Pending:
    """A batch cut into the spool: its id, its header and the row version its rows were read
    after."""

    batch_id: str
    header: PathsHeader
    rows_after: int


@dataclass(frozen=True)
class Shipped:
    """The newest batch of a spool that the serving deployment applied: its id and the row
    version its rows were read after."""

    batch_id: str
    rows_after: int


class Spool:
    """The directory that keeps one batch until the serving deployment applies it:
    `part-<seq>` files, then `batch.json` (the batch id, the header and the row version),
    written last, so a run that stopped while it cut leaves no batch to finish. A retry of a
    batch needs the same header and part bytes, which only this directory holds. Once the
    batch is applied, `shipped.json` records it (`Shipped`), until the next one is."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.body = root / "body.jsonl"
        self.listing = root / "live_paths.jsonl"
        self._batch = root / "batch.json"
        self._shipped = root / "shipped.json"

    @classmethod
    def of(cls, spool_root: Path, cfg: RepoConfig, to: str, org: str) -> Spool:
        """The spool under `spool_root` of `cfg`'s entry for org `org` of the serving
        deployment at `to`."""
        digest = hashlib.sha256(f"{to}\n{org}".encode()).hexdigest()[:16]
        entry = spool_root / quote(cfg.org, safe="") / quote(cfg.namespace, safe="")
        return cls(entry / digest)

    def lock(self) -> int | None:
        """A descriptor that holds this spool's lock, None while another run holds it.
        OSError when the spool or its lock file cannot be made or opened."""
        self.root.mkdir(parents=True, exist_ok=True)
        path = str(self.root / "lock")
        fd = open_lock_file(path, lock_file_mode(path))
        try:
            lock_exclusive(fd)
        except BlockingIOError:
            os.close(fd)
            return None
        except OSError:
            os.close(fd)
            raise
        return fd

    def pending(self) -> Pending | None:
        try:
            held = json.loads(self._batch.read_text("utf-8"))
            header = PathsHeader.model_validate(held["header"])
            return Pending(str(held["batch_id"]), header, int(held["rows_after"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def shipped(self) -> Shipped | None:
        try:
            held = json.loads(self._shipped.read_text("utf-8"))
            return Shipped(str(held["batch_id"]), int(held["rows_after"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def part(self, seq: int) -> str:
        return (self.root / f"part-{seq}").read_text("ascii")

    def clear(self) -> None:
        """Forget the batch first, then its files; the record of the last applied batch
        stays."""
        self._batch.unlink(missing_ok=True)
        for path in self.root.iterdir():
            if path.name not in ("lock", self._shipped.name):
                path.unlink(missing_ok=True)

    def record(self, shipped: Shipped) -> None:
        """Keep `shipped` as the newest batch of this spool the serving deployment
        applied."""
        self._write(self._shipped, {"batch_id": shipped.batch_id, "rows_after": shipped.rows_after})

    def cut(self, fields: dict[str, Any], paths: int, part_chars: int, rows_after: int) -> Pending:
        """Cut the body into parts and keep the batch: a new batch id, the header of
        `fields` with the part and path counts, and `rows_after`."""
        total = 0
        with self.body.open("rb") as body:
            for seq, payload in enumerate(path_snapshot.slice_parts(body, part_chars)):
                if seq >= path_snapshot.MAX_PARTS:
                    raise Stop(REFUSED, "the shipment needs more parts than a batch takes")
                (self.root / f"part-{seq}").write_text(payload, "ascii")
                total = seq + 1
        header = PathsHeader(**fields, total_parts=total, paths=paths)
        pending = Pending(str(uuid.uuid4()), header, rows_after)
        held = {
            "batch_id": pending.batch_id,
            "header": header.model_dump(mode="json"),
            "rows_after": rows_after,
        }
        self._write(self._batch, held)
        self.body.unlink(missing_ok=True)
        self.listing.unlink(missing_ok=True)
        return pending

    @staticmethod
    def _write(path: Path, held: dict[str, Any]) -> None:
        """Write `held` to `path` whole, through a file renamed over it."""
        written = path.with_suffix(".tmp")
        written.write_text(json.dumps(held), "utf-8")
        os.replace(written, path)


@dataclass
class Run:
    """One `loom code ship`: this instance's entry and its mirror, the serving deployment
    and the org its token signs for, and the spool kept for that org's entry there."""

    cfg: RepoConfig
    git_dir: str
    repo: Any
    serving: Serving
    org: str
    spool: Spool
    model: str
    forced: bool = False
    listed: tuple[str, ...] = ()
    part_chars: int = path_snapshot.MAX_PART_CHARS
    read_slack_s: float = field(default_factory=default_read_slack_s)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


def _emit(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}), flush=True)


async def ship(run: Run) -> int:
    """Run one `loom code ship` to its exit code."""
    return await exit_code(_ship(run))


async def exit_code(steps: Awaitable[int]) -> int:
    """The exit code `steps` return, or the one of the way they stop, with the reason on
    standard error: a `Stop`'s; 75 when this instance's ClickHouse is unreachable, busy or
    runs a statement past its deadline, or git fails, which a later run may find working; 2
    when a file of the run cannot be read or written."""
    try:
        return await steps
    except Stop as e:
        return _stopped(e.code, e.message)
    except (BackendUnavailableError, OverloadedError, BackendTimeoutError, gitrepo.GitError) as e:
        return _stopped(RETRY, f"{type(e).__name__}: {e}")
    except OSError as e:
        return _stopped(REFUSED, f"{type(e).__name__}: {e}")


def _stopped(code: int, why: str) -> int:
    print(f"loom code ship: {why}", file=sys.stderr)
    return code


async def _ship(run: Run) -> int:
    fd = run.spool.lock()
    if fd is None:
        raise Stop(RETRY, "another run ships this entry to the serving deployment")
    try:
        return await _locked(run)
    finally:
        os.close(fd)


async def serving_org(serving: Serving) -> str:
    """The org the token signs for, as the serving deployment verifies it."""
    answer = await serving.whoami()
    if not answer.ok:
        raise answer.refusal()
    org = str(answer.body.get("org") or "")
    if answer.body.get("authenticated") is False or not org:
        why = answer.body.get("reason") or "it names no org"
        raise Stop(REFUSED, f"the serving deployment does not take {SHIP_TOKEN_ENV}: {why}")
    return org


async def _locked(run: Run) -> int:
    serving = await _entry_status(run)
    if lines := paths_ship.shape_differences(serving, run.cfg):
        why = "the serving entry does not fit this instance's entry:\n  " + "\n  ".join(lines)
        raise Stop(REFUSED, why)
    forced = run.forced
    if (pending := run.spool.pending()) is not None:
        _emit("resumed", batch_id=pending.batch_id, complete=pending.header.complete)
        if (await _finish(run, pending))["status"] == "failed":
            if pending.header.complete:
                raise Stop(REFUSED, f"the complete snapshot {pending.batch_id} failed")
            forced = True
        serving = await _entry_status(run)
    elif _waits(serving):
        raise Stop(RETRY, f"batch {serving['batch_id']} waits to be applied; ship after it")
    while (built := await _build(run, serving, forced)) is not None:
        if (await _finish(run, built))["status"] == "applied":
            return SENT
        if built.header.complete:
            raise Stop(REFUSED, f"the complete snapshot {built.batch_id} failed")
        forced = True  # a failed delta is followed by a complete snapshot
        serving = await _entry_status(run)
    return SENT


def _waits(serving: dict[str, Any]) -> bool:
    """Whether the serving entry's newest batch, which is not this run's, holds every
    part and waits to be applied: a delta started now would follow the head it moves
    from."""
    total = int(serving.get("total_parts") or 0)
    received = int(serving.get("parts_received") or 0)
    return serving.get("status") == "pending" and 0 < total <= received


async def _call(run: Run, op: str, body: dict[str, Any], *, timeout_s: float) -> Answer:
    """`op`'s answer, sent again after the wait the deployment names while it is busy,
    `SENDS` times at most."""
    for _ in range(SENDS - 1):
        answer = await run.serving.call(op, body, timeout_s=timeout_s)
        if answer.ok or not answer.retryable:
            return answer
        await run.sleep(answer.wait_s)
    return await run.serving.call(op, body, timeout_s=timeout_s)


async def _status(run: Run, batch_id: str) -> Answer:
    body = {"org": run.org, "namespace": run.cfg.namespace, "batch_id": batch_id}
    return await _call(run, "code.paths_status", body, timeout_s=60.0)


async def _entry_status(run: Run) -> dict[str, Any]:
    """The serving entry and its newest batch."""
    answer = await _status(run, "")
    if not answer.ok:
        raise answer.refusal()
    return answer.body


async def _batch_status(run: Run, batch_id: str) -> dict[str, Any] | None:
    """The batch's status; None when the serving deployment holds no such batch."""
    answer = await _status(run, batch_id)
    if answer.status == 404:
        return None
    if not answer.ok:
        raise answer.refusal()
    return answer.body


async def _send_part(run: Run, pending: Pending, seq: int) -> None:
    body: dict[str, Any] = {
        "org": run.org,
        "namespace": run.cfg.namespace,
        "batch_id": pending.batch_id,
        "seq": seq,
        "payload": run.spool.part(seq),
    }
    if seq == 0:
        body["header"] = pending.header.model_dump(mode="json")
    answer = await _call(run, "code.paths_ingest", body, timeout_s=300.0)
    if answer.ok:
        return
    if answer.code == "INDEXER_MISMATCH":
        run.spool.clear()  # no batch for this entry is taken until it changes
        raise Stop(REFUSED, answer.line())
    if answer.status == 404 or answer.code in ("BATCH_CONFLICT", "BATCH_NOT_STARTED"):
        # the batch is gone or takes no more parts: the next run cuts a new one
        run.spool.clear()
        raise Stop(RETRY, answer.line())
    raise answer.refusal()


async def _upload(run: Run, pending: Pending) -> None:
    """Send the parts the serving deployment lacks, in order: every part of a batch it
    does not hold, part 0 first, else the missing parts its status lists. Parts still
    listed after a few rounds are left to the next run."""
    for _ in range(SENDS):
        status = await _batch_status(run, pending.batch_id)
        if status is None:
            missing = list(range(pending.header.total_parts))
        elif status.get("status") != "pending":
            return
        else:
            missing = [int(seq) for seq in status.get("missing_parts") or []]
        if not missing:
            return
        for seq in missing:
            await _send_part(run, pending, seq)
        _emit("uploaded", batch_id=pending.batch_id, parts=len(missing))
    raise Stop(RETRY, f"batch {pending.batch_id} still lacks parts after {SENDS} uploads")


async def _follow(run: Run, pending: Pending) -> dict[str, Any]:
    """The batch's status once it is applied or failed, a line at each change; the
    spool then records an applied batch (`Spool.record`) and is emptied. A batch still
    pending after `FOLLOW_S` is left to the next run."""
    deadline, seen = time.monotonic() + FOLLOW_S, None
    while True:
        status = await _batch_status(run, pending.batch_id)
        if status is None:
            run.spool.clear()
            raise Stop(RETRY, f"the serving deployment no longer holds batch {pending.batch_id}")
        state = status.get("status")
        now = (state, status.get("paths_applied"))
        if now != seen:
            shown = ("status", "paths", "paths_applied", "commit_sha", "error")
            _emit("batch", batch_id=pending.batch_id, **{k: status.get(k) for k in shown})
            seen = now
        if state in ("applied", "failed"):
            if state == "applied":
                run.spool.record(Shipped(pending.batch_id, pending.rows_after))
            run.spool.clear()
            return status
        if time.monotonic() >= deadline:
            raise Stop(
                RETRY, f"batch {pending.batch_id} is not applied yet; the next run follows it"
            )
        await run.sleep(POLL_S)


async def _finish(run: Run, pending: Pending) -> dict[str, Any]:
    await _upload(run, pending)
    return await _follow(run, pending)


async def _head(run: Run) -> str:
    with sequential_reads():
        return str(await run.repo.get_state(run.cfg.org, run.cfg.namespace, "git_head") or "")


@dataclass(frozen=True)
class _Read:
    """A shipment read into the spool's body: its header but the part and path counts, its
    record count, why it is a complete snapshot, and the row version its rows were read
    after."""

    fields: dict[str, Any]
    paths: int
    why: str
    rows_after: int

    @property
    def head(self) -> str:
        return str(self.fields["commit_sha"])


async def _build(run: Run, serving: dict[str, Any], forced: bool) -> Pending | None:
    """The next shipment cut into the spool; None when the serving entry is at this
    instance's head and nothing is listed. Its rows are read under the entry's refresh
    lease, which their writers hold while they write them (`refresh_lease_name`), and a
    head that moved while they were read reads them once more."""
    from server.code.app.index.entry_lock import entry_lease_ttl_s
    from server.code.app.ingest import refresh_lease_name
    from server.core import leases

    name = refresh_lease_name(run.cfg.org, run.cfg.namespace)
    try:
        async with leases.cluster_lease(name, ttl_s=entry_lease_ttl_s()):
            for _ in range(2):
                run.spool.clear()
                read = await _read(run, serving, forced)
                if read is None:
                    return None
                if await _head(run) == read.head:
                    break
            else:
                raise Stop(RETRY, "this instance's head moved twice while the shipment was read")
    except leases.LeaseBusy:
        raise Stop(RETRY, f"the entry's refresh lease {name} is held") from None
    except leases.LeaseUnavailable as e:
        raise Stop(RETRY, f"the entry's refresh lease cannot be taken: {e}") from None
    except leases.LeaseLost:
        raise Stop(RETRY, "the entry's refresh lease was lost while it was read") from None
    pending = await asyncio.to_thread(
        run.spool.cut, read.fields, read.paths, run.part_chars, read.rows_after
    )
    header = pending.header
    _emit(
        "cut",
        batch_id=pending.batch_id,
        complete=header.complete,
        commit_sha=header.commit_sha,
        base_sha=header.base_sha,
        paths=header.paths,
        parts=header.total_parts,
        why=read.why,
    )
    return pending


async def _read(run: Run, serving: dict[str, Any], forced: bool) -> _Read | None:
    """The next shipment, its body written to the spool; None when there is nothing to send.
    A delta follows the last batch the spool records as applied, while the serving entry
    names it as the batch it applied last (`paths_ship.plan`)."""
    rows_after = time.time_ns() - int(run.read_slack_s * 1e9)
    org, ns = run.cfg.org, run.cfg.namespace
    with sequential_reads():
        state = await run.repo.all_state(org, ns)
    if why := paths_ship.unsettled(state):
        raise Stop(RETRY, why)
    head = state_value(state, "git_head")
    shipped = run.spool.shipped()
    if shipped is not None and shipped.batch_id != serving.get("index_shipment"):
        shipped = None  # the batch the serving entry applied last is not this spool's
    with sequential_reads():
        plan = await paths_ship.plan(
            run.repo,
            run.cfg,
            run.model,
            run.git_dir,
            head,
            serving,
            forced=forced,
            since=shipped.rows_after if shipped else None,
            listed=run.listed,
        )
    if plan is None:
        _emit("current", commit_sha=head)
        return None
    fields = await paths_ship.header_fields(run.cfg, run.git_dir, state, head, plan)
    return _Read(fields, await _write_body(run, plan), plan.why, rows_after)


async def _write_body(run: Run, plan: paths_ship.Plan) -> int:
    """Write the shipment's records to the spool's body, a complete snapshot's live
    paths last; the number of records."""
    count = 0
    with (
        run.spool.body.open("wb") as body,
        run.spool.listing.open("w", encoding="utf-8") as live,
        sequential_reads(),
    ):
        async for paths in _rounds(run, plan):
            records = await paths_ship.records(run.repo, run.cfg, run.model, paths)
            body.writelines(path_snapshot.encode_lines(records))
            live.writelines(json.dumps(r.path) + "\n" for r in records if not r.deleted)
            count += len(records)
    if plan.complete:
        with run.spool.listing.open(encoding="utf-8") as listed, run.spool.body.open("ab") as body:
            listing = path_snapshot.live_path_lines(json.loads(line) for line in listed)
            body.writelines(path_snapshot.encode_lines(listing))
    return count


async def _rounds(run: Run, plan: paths_ship.Plan) -> AsyncIterator[list[str]]:
    """The shipment's paths a read at a time: every live path of a complete snapshot,
    the paths of a delta."""
    if plan.complete:
        async for page in paths_ship.live_paths(run.repo, run.cfg):
            yield page
        return
    step = paths_ship.PATHS_PER_READ
    for i in range(0, len(plan.paths), step):
        yield list(plan.paths[i : i + step])


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


_HELP = (
    "Send this instance's index of an entry to the Loom deployment that serves it "
    "(code.paths_ingest), a complete snapshot or a delta from the serving head, and "
    "follow it until it is applied. The token is read from LOOM_SHIP_TOKEN. Exit 0 sent "
    "or nothing to send, 75 retry later, 2 refused."
)


def register_ship_cli(csub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = csub.add_parser("ship", help=_HELP)
    p.add_argument("--org", default=None, help="default: LOOM_CODE_ORG")
    p.add_argument("--namespace", default=None, help="default: LOOM_CODE_NAMESPACE")
    p.add_argument(
        "--to",
        required=True,
        help="the serving deployment's address; its entry of the same namespace name "
        "takes the index",
    )
    p.add_argument(
        "--complete",
        action="store_true",
        help="send a complete snapshot even when a delta would do",
    )
    p.add_argument(
        "--paths-file",
        default="",
        help="repo-relative paths (one per line) to send besides the ones git names "
        "changed since the serving head; with the serving entry at this head, a delta of "
        "these paths and of those written since the last applied batch",
    )
    p.add_argument(
        "--spool",
        default=DEFAULT_SPOOL,
        help="where a batch's parts are kept until it is applied, and the record of the last "
        f"applied batch that a delta follows on from (default: {DEFAULT_SPOOL})",
    )
    p.set_defaults(func=_cmd_ship)


@_client.run_notes()
def _cmd_ship(args: argparse.Namespace) -> int:
    return _run("ship", _ship_command(args), unreachable=RETRY)


def _listed(paths_file: str) -> tuple[str, ...]:
    """The repository-relative paths of `--paths-file`, one a line, blank lines left out;
    a line that is no such path refuses the run, before any part is cut."""
    if not paths_file:
        return ()
    try:
        text = Path(paths_file).read_text("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise Stop(REFUSED, f"--paths-file: {e}") from None
    listed = tuple(dict.fromkeys(ln.strip() for ln in text.splitlines() if ln.strip()))
    for path in listed:
        if why := path_snapshot.path_problem(path):
            raise Stop(REFUSED, f"--paths-file: {why}; list paths as git names them")
    return listed


async def _ship_command(args: argparse.Namespace) -> int:
    return await exit_code(_started(args))


async def _started(args: argparse.Namespace) -> int:
    from server.cli._ch import CellStateUnanswered, connect_code_plane
    from server.code.app.index import mirrors
    from server.code.app.index.repo_registry import REGISTRY_UNREAD_MESSAGE
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.embedder import served_model_label
    from server.settings import settings

    token = os.environ.get(SHIP_TOKEN_ENV, "").strip()
    to = str(args.to).rstrip("/")
    if not token:
        raise Stop(REFUSED, f"set {SHIP_TOKEN_ENV} to the serving deployment's token")
    if why := _client.address_refusal(to):
        raise Stop(REFUSED, f"--to: {why}")
    listed = _listed(args.paths_file)
    try:
        # Before declaring the org: an unconfigured entry records nothing.
        cfg = _local_entry(_repo_cfg(args))
        await connect_code_plane(get_client(), args)
    except SystemExit as e:
        # An entry not shipped from here, or an org refused; an unread registry, or a
        # Postgres that did not answer the cell state read, is retried.
        retry = isinstance(e, CellStateUnanswered) or e.code == REGISTRY_UNREAD_MESSAGE
        raise Stop(RETRY if retry else REFUSED, str(e.code)) from None
    git_dir = await mirrors.dir_on_disk(cfg)
    if not git_dir:
        raise Stop(
            REFUSED, f"{cfg.label}'s mirror is not on this host: run it where the ingest pass runs"
        )
    serving = HttpServing(to, token)
    org = await serving_org(serving)
    run = Run(
        cfg=cfg,
        git_dir=git_dir,
        repo=CodeRepo(),
        serving=serving,
        org=org,
        spool=Spool.of(Path(args.spool), cfg, to, org),
        # The served model's label, not its embedder: a ship sends stored rows, embeds none.
        model=served_model_label(settings.embedding_model),
        forced=bool(args.complete),
        listed=listed,
    )
    return await _ship(run)
