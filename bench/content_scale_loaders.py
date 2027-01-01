"""A hosted rung's load over processes (`content_scale_hosted`'s run, at H1 and at H2).

Before anything is written, each namespace takes the writer-bucket count that deals the
corpus most evenly over `--loaders` processes (`bucket_counts`), and each neighbour org's
namespace the same count, so a document's copy is written by the bucket of the same number.
One pass over `--texts` deals each document to a file of its namespace and bucket in the
deal folder, as its index and the byte offset of its line, and hashes the bytes it read
(`deal_texts`); the generator's documents are dealt by index (`deal_indices`). The buckets
go to the loaders largest first, each to the loader with the fewest documents so far
(`assigned`). Each loader writes its buckets' documents in the corpus's order as
`content_scale_hosted.load_corpus` writes them, reading a real document's line at its
offset and embedding its own batches, and keeps a record for each bucket of the documents
it sent and of those that landed (`Progress`). Where each namespace has a shard of its own
(H2), a loader takes no more of a namespace's documents once its batches hold its share of
a full shard's rows (`caps`). A loader copies each document among the load's first
`--neighbour-documents` into each neighbour org.

A growth, org or sweep mark is a barrier (`barriers`): each loader holding documents of the
first namespace stops at its share of the mark once its writes drained and lets go of the
bucket whose writer trains the slice, and the mark runs once they all have. A loader exits
once the process that started it is gone (`exit_with_parent`).

`--resume` continues a load from the buckets' records (`load_over_processes`): a bucket
whose documents with a live version its record cannot account for is refused, and each
loader counts the documents that landed, writes again those sent and not known to have
landed, then writes the rest. A load that ended is read back from the figures saved once
every loader was done (`LOADED`), with no loader started.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import functools
import hashlib
import heapq
import itertools
import json
import multiprocessing
import os
import queue
import struct
import sys
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from multiprocessing.process import BaseProcess
from multiprocessing.sharedctypes import Synchronized
from pathlib import Path
from typing import IO, Any, Protocol

from bench import content_scale_corpus as corpus
from bench import content_scale_fit as fits
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench.content_scale_run import STATEMENT_CALLS, rig_generator
from server.core import ch, content_directory, pg
from server.embedding import content as content_embedding
from server.knowledge.app import content_writer as cw
from server.settings import settings

BucketKey = tuple[str, int]  # a namespace and one of its writer buckets
Pair = tuple[int, int]  # a document's index and the byte offset of its line in --texts
# A dealt document in its bucket's file: its index and its line's offset, 0 for the
# generator's, which has no file.
PAIR = struct.Struct("<QQ")
REPORT_POLL_S = 1.0  # how often the coordinator looks for a loader that exited
GO_POLL_S = 0.5  # how often a loader at a mark looks whether it may go on
LOADED = "loaded.json"  # the load's figures, in the deal folder once every loader was done
FIXED = hosted.FIXED


# --- the deal -----------------------------------------------------------------------------
def deal_folder(args: argparse.Namespace) -> Path:
    """Where a load keeps its deal's files, its buckets' records and its figures."""
    return Path(args.deal_dir) if args.deal_dir else Path(args.out).with_suffix(".deal")


def deal_refusal(args: argparse.Namespace) -> str | None:
    """Why a load may not start: no loader, a resumed run with no deal to resume from, or
    a fresh one whose folder holds an earlier run's files."""
    if args.loaders < 1:
        return "the load runs in one loader process or more: --loaders"
    folder = deal_folder(args)
    if args.resume and not folder.is_dir():
        return f"the load resumes from its deal in {folder}: --deal-dir"
    if not args.resume and folder.exists() and (folder.is_file() or any(folder.iterdir())):
        return f"{folder} holds an earlier run's files: remove it or name another --deal-dir"
    return None


def copied(args: argparse.Namespace) -> int:
    """The load's first documents copied into each neighbour org: rung H2's latency leg
    searches beside the neighbours."""
    return args.neighbour_documents if args.rung == "H2" and "latency" in hosted.legs(args) else 0


def deal_record(args: argparse.Namespace) -> dict[str, Any]:
    """What a resumed run shares with the run it resumes, past the bytes of a real corpus
    (`Dealt.texts`): its rung and stack, its corpus, the generator's by its spec, its
    documents, queries and seed, and the neighbours' copies."""
    spec = {} if args.corpus == "real" else {"spec": asdict(rig_generator(args.rig)[0])}
    return {
        "rung": args.rung,
        "corpus": args.corpus,
        **spec,
        "documents": hosted.total_documents(args),
        "queries": args.queries,
        "seed": args.seed,
        "neighbour_documents": copied(args),
        "writer": args.writer,
        "search": args.search,
        "database": args.database,
    }


def prefix_digest(path: Path, size: int) -> str:
    """The SHA-256 of the first `size` bytes of `path`."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while size > 0 and (block := f.read(min(size, 1 << 20))):
            digest.update(block)
            size -= len(block)
    return digest.hexdigest()


def resume_refusal(args: argparse.Namespace) -> str | None:
    """Why a run may not resume the one `--out` holds: it dealt no load, or one of another
    rung, stack, corpus, documents, queries, seed or copies (`deal_record`), a real
    corpus's by the digest of the bytes its deal read."""
    out = Path(args.out)
    deal = (json.loads(out.read_text()) if out.exists() else {}).get("deal")
    if deal is None:
        return f"{args.out} holds no dealt load to resume"
    want = deal_record(args)
    if args.corpus == "real":
        try:
            want["texts_sha256"] = prefix_digest(Path(args.texts), deal.get("texts_bytes", 0))
        except OSError as e:
            return str(e)
    changed = [k for k, v in want.items() if deal.get(k) != v]
    if changed:
        return f"{args.out} holds a load of another {', '.join(changed)}"
    return None


def _even(n: int, count: int) -> list[int]:
    """`n` documents dealt over `count` buckets as evenly as they go."""
    return [n // count + (b < n % count) for b in range(count)]


def busiest(sizes: Mapping[BucketKey, int], loaders: int) -> int:
    """The documents of the loader `assigned` gives the most."""
    return max(sum(sizes[k] for k in keys) for keys in assigned(sizes, loaders))


def bucket_counts(documents: int, loaders: int) -> dict[str, int]:
    """Each namespace's writer buckets for a load over `loaders` processes. Each size of
    bucket a namespace's count gives, up to the most a namespace on one shard takes, is
    tried: every namespace takes as many buckets as keep its own no larger, and the counts
    whose buckets `assigned` deals with the fewest documents on the busiest loader win, then
    those with the fewest buckets. The deal hashes documents to buckets, so a bucket holds
    about its even share."""
    dealt = {ns: n for ns, n in hosted.dealt(documents).items() if n}
    most = content_directory.ONE_SHARD_BUCKETS
    tried = []
    for n, c in sorted({(n, c) for n in dealt.values() for c in range(1, most + 1)}):
        # Buckets of n / c documents: a namespace of m takes ceil(m * c / n) of them.
        counts = {ns: min(most, -(-m * c // n)) for ns, m in dealt.items()}
        sizes = {(ns, b): k for ns, m in dealt.items() for b, k in enumerate(_even(m, counts[ns]))}
        tried.append(((busiest(sizes, loaders), sum(counts.values())), counts))
    best = min(tried, key=lambda t: t[0])[1] if tried else {}
    return {ns: best.get(ns, 1) for ns in load.NAMESPACES}


async def with_buckets(
    entries: Mapping[str, content_directory.Entry], counts: Mapping[str, int]
) -> dict[str, content_directory.Entry]:
    """`entries` with each namespace's writer-bucket count changed to its count in
    `counts` (`content_writer.change_buckets`), before anything is written to them."""
    out = dict(entries)
    for ns, entry in entries.items():
        if entry.writer_buckets != counts[ns]:
            out[ns] = await cw.change_buckets(entry.org, ns, counts[ns])
    return out


def deal_path(folder: Path, key: BucketKey) -> Path:
    return folder / f"{key[0]}-{key[1]}.deal"


@dataclass
class Dealt:
    """A deal: each bucket's documents, the index below which a document is among the
    load's first `copied` (`copy_below`), and for a real corpus the digest of the bytes of
    `--texts` its pass read, from the file's start to the last document's line, and their
    count (`texts`)."""

    sizes: Counter[BucketKey]
    copy_below: int
    texts: dict[str, Any] = field(default_factory=dict)


class _Files:
    """The deal's file of each bucket, opened as its first document is dealt."""

    def __init__(self, stack: contextlib.ExitStack, folder: Path) -> None:
        self.stack, self.folder = stack, folder
        self.files: dict[BucketKey, IO[bytes]] = {}
        self.sizes: Counter[BucketKey] = Counter()

    def add(self, key: BucketKey, pair: Pair) -> None:
        if key not in self.files:
            self.files[key] = self.stack.enter_context(deal_path(self.folder, key).open("wb"))
        self.files[key].write(PAIR.pack(*pair))
        self.sizes[key] += 1


def deal_texts(
    path: Path,
    after: int,
    total: int,
    entries: Mapping[str, content_directory.Entry],
    folder: Path,
    copies: int,
) -> Dealt:
    """The `total` documents of the real corpus past line `after`, the last held out, each
    dealt in one pass to the file of its namespace and writer bucket in `folder` as its
    index and the offset of its line: each bucket's documents in the corpus's order. The
    bytes read are hashed as they are read. SystemExit when the file runs out."""
    digest, offset, dealt, last, copy_below = hashlib.sha256(), 0, 0, -1, None
    with contextlib.ExitStack() as stack:
        files = _Files(stack, folder)
        f = stack.enter_context(path.open("rb"))
        for i, line in enumerate(f):
            at, offset = offset, offset + len(line)
            digest.update(line)
            if i <= after or hosted.text_line(path, i, line) is None:
                continue
            if dealt == copies:
                copy_below = i
            ns = load.namespace_of(i)
            files.add((ns, hosted.bucket_of(entries[ns], i)), (i, at))
            dealt, last = dealt + 1, i
            if dealt == total:
                break
    if dealt < total:
        raise SystemExit(f"{path} ran out with {total - dealt:,} documents to load")
    texts = {"texts_sha256": digest.hexdigest(), "texts_bytes": offset}
    return Dealt(files.sizes, last + 1 if copy_below is None else copy_below, texts)


def deal_indices(
    total: int, entries: Mapping[str, content_directory.Entry], folder: Path, copies: int
) -> Dealt:
    """The generator's first `total` documents, each dealt to the file of its namespace and
    writer bucket in `folder` by its index: each bucket's documents in the corpus's order."""
    with contextlib.ExitStack() as stack:
        files = _Files(stack, folder)
        for d in range(total):
            ns = load.namespace_of(d)
            files.add((ns, hosted.bucket_of(entries[ns], d)), (d, 0))
    return Dealt(files.sizes, min(copies, total))


def dealt_pairs(folder: Path, key: BucketKey) -> Iterator[Pair]:
    """Bucket `key`'s documents in the corpus's order, as the deal wrote them."""
    with deal_path(folder, key).open("rb") as f:
        while block := f.read(PAIR.size * 4096):
            yield from PAIR.iter_unpack(block)


def assigned(sizes: Mapping[BucketKey, int], loaders: int) -> list[tuple[BucketKey, ...]]:
    """The buckets dealt over at most `loaders` processes, the largest first, each to the
    process with the fewest documents so far: each process's buckets, in order."""
    held: list[tuple[int, int, list[BucketKey]]] = [
        (0, k, []) for k in range(min(loaders, len(sizes)))
    ]
    for key in sorted(sizes, key=lambda k: (-sizes[k], k)):
        n, k, keys = heapq.heappop(held)
        keys.append(key)
        heapq.heappush(held, (n + sizes[key], k, keys))
    return [tuple(sorted(keys)) for _, _, keys in sorted(held, key=lambda h: h[1])]


def shares(marks: Sequence[int], mine: int, fixed: int) -> tuple[int, ...]:
    """A loader's share of each mark of the first namespace's rows, as its `mine` of the
    namespace's `fixed` documents: rounded up, so the shares reach each mark together.
    Empty for a loader that holds none of them."""
    return tuple(-(-n * mine // fixed) for n in marks) if mine else ()


def caps(rung: str, sizes: Mapping[BucketKey, int], keys: Sequence[BucketKey]) -> dict[str, int]:
    """A loader's cap on each of its namespaces' rows, where each namespace has a shard of
    its own: its share of a full shard's rows, as its share of the namespace's documents,
    rounded up so the caps reach a full shard together. None where one shard holds every
    namespace."""
    if hosted.SHARDS[rung] == 1:
        return {}
    dealt: Counter[str] = Counter()
    for (ns, _), n in sizes.items():
        dealt[ns] += n
    mine: Counter[str] = Counter()
    for key in keys:
        mine[key[0]] += sizes[key]
    return {ns: -(-gates.FULL_SHARD_ROWS * n // dealt[ns]) for ns, n in mine.items()}


# --- a bucket's record --------------------------------------------------------------------
@dataclass
class Record:
    """A writer bucket's load: its first `written` documents landed, with `rows` chunks,
    and none past its first `sent` handed to a write."""

    written: int = 0
    rows: int = 0
    sent: int = 0


def record_path(folder: Path, key: BucketKey) -> Path:
    return folder / f"{key[0]}-{key[1]}.json"


def read_record(folder: Path, key: BucketKey) -> Record:
    path = record_path(folder, key)
    return Record(**json.loads(path.read_text())) if path.exists() else Record()


@dataclass
class _Sent:
    end: int  # the bucket's documents sent once this batch was
    rows: int
    landed: bool = False


class Progress:
    """A bucket's record as its batches are sent and land, saved at each change: `sent`
    moves as a batch is sent, and `written` and `rows` as it lands once every batch sent
    before it has too, so the record never counts a document a write may still hold."""

    def __init__(self, folder: Path, key: BucketKey) -> None:
        self.path = record_path(folder, key)
        self.record = read_record(folder, key)
        self.open: list[_Sent] = []

    def send(self, documents: int, rows: int) -> _Sent:
        self.record.sent += documents
        sent = _Sent(self.record.sent, rows)
        self.open.append(sent)
        self.save()
        return sent

    def land(self, sent: _Sent) -> None:
        sent.landed = True
        while self.open and self.open[0].landed:
            done = self.open.pop(0)
            self.record.written, self.record.rows = done.end, self.record.rows + done.rows
        self.save()

    def caught_up(self, rows: int) -> None:
        """The documents sent before this process took the bucket, written now."""
        self.record.written, self.record.rows = self.record.sent, self.record.rows + rows
        self.save()

    def save(self) -> None:
        """The record written beside its file, flushed to the disk and renamed over it, the
        folder flushed too: after a crash the file holds the last record saved, never an
        older one that sent fewer documents than may have landed."""
        part = self.path.with_name(self.path.name + ".part")
        with part.open("w") as f:
            f.write(json.dumps(asdict(self.record)))
            f.flush()
            os.fsync(f.fileno())
        part.replace(self.path)
        folder = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


async def resumed(entry: content_directory.Entry, bucket: int, record: Record) -> None:
    """Refuse to resume bucket `bucket` of `entry`'s namespace when its documents with a
    live version are fewer than its record says landed, or more than it says were sent."""
    live = await load.live_heads(entry, bucket)
    if not record.written <= live <= record.sent:
        raise RuntimeError(
            f"bucket {bucket} of {entry.namespace} holds {live:,} live documents, its record"
            f" {record.written:,} written and {record.sent:,} sent: another run wrote it"
        )


# --- a loader -----------------------------------------------------------------------------
@dataclass(frozen=True, kw_only=True)
class Job:
    """What one loader process writes: its writer buckets, the corpus they are dealt from
    and the neighbour orgs it copies into, its share of each mark (`shares`), its caps
    (`caps`), and how it writes."""

    number: int
    buckets: tuple[BucketKey, ...]
    entries: dict[str, content_directory.Entry]
    neighbours: dict[str, dict[str, content_directory.Entry]] = field(default_factory=dict)
    total: int  # the corpus's documents, which give each namespace's layout
    folder: str  # the deal's files and the buckets' records
    shares: tuple[int, ...] = ()
    caps: dict[str, int] = field(default_factory=dict)
    copy_below: int = 0  # documents of a lower index are copied into each neighbour org
    batch: int
    in_flight: int
    training_wait: float
    spec: corpus.Spec | None = None  # the generator's; None for the real corpus
    texts: str = ""  # the real corpus's file
    model: str = ""  # the real corpus's content model
    concurrency: int = 1  # the real corpus's embedding calls at once a batch


class Reader(Protocol):
    def batch(self, pairs: Sequence[Pair]) -> hosted.Batch: ...

    def counted(self, pairs: Iterable[Pair]) -> Iterator[tuple[int, str | None, int]]: ...


class Generated:
    """The generator's documents, each drawn by its index."""

    def __init__(self, spec: corpus.Spec) -> None:
        self.spec = spec

    def batch(self, pairs: Sequence[Pair]) -> hosted.Batch:
        return hosted.generator_batch([corpus.document(self.spec, i) for i, _ in pairs])

    def counted(self, pairs: Iterable[Pair]) -> Iterator[tuple[int, str | None, int]]:
        """Each document's index, directory and chunks, with no chunk vector drawn."""
        for i, _ in pairs:
            topic, chunks = corpus.document_shape(self.spec, i)
            yield i, str(topic), chunks


class Texts:
    """The real corpus's documents, each read from its line in `--texts`, chunked as a
    write chunks it and embedded as text stored in its namespace."""

    def __init__(self, f: IO[bytes], job: Job) -> None:
        self.f, self.path = f, Path(job.texts)
        self.embedder = content_embedding.content_embedder(job.model)
        self.concurrency, self.org = job.concurrency, job.entries[FIXED].org

    def line(self, i: int, at: int) -> tuple[int, str, str]:
        self.f.seek(at)
        found = hosted.text_line(self.path, i, self.f.readline())
        if found is None:
            raise ValueError(f"{self.path}, line {i + 1}: no document where the deal found one")
        return found

    def batch(self, pairs: Sequence[Pair]) -> hosted.Batch:
        lines = [self.line(i, at) for i, at in pairs]
        return hosted.text_batch(self.embedder, lines, self.concurrency, self.org)

    def counted(self, pairs: Iterable[Pair]) -> Iterator[tuple[int, str | None, int]]:
        """Each document's index, directory and chunks, with nothing embedded."""
        for i, at in pairs:
            _, text, directory = self.line(i, at)
            yield i, directory, len(hosted.chunk_texts(text, self.embedder))


@contextlib.contextmanager
def reading(job: Job) -> Iterator[Reader]:
    """The reader of the job's corpus."""
    if job.spec is not None:
        yield Generated(job.spec)
        return
    with Path(job.texts).open("rb") as f:
        yield Texts(f, job)


def _landed(sent: Sequence[tuple[Progress, _Sent]], told: Callable[[], None]) -> None:
    for progress, one in sent:
        progress.land(one)
    told()


def _job_batches(
    job: Job,
    reader: Reader,
    streams: Mapping[BucketKey, Iterator[Pair]],
    progress: Mapping[BucketKey, Progress],
    told: Callable[[], None],
    wanted: hosted.Wanted,
) -> Iterator[hosted.Batch]:
    """The job's buckets' documents left to write, in the corpus's order, those the load
    wants alone (`wanted`), `--batch` at a time, each batch's recorded as sent as it is
    drawn and as written once it landed, when `told` is called."""
    merged = heapq.merge(*(zip(s, itertools.repeat(key)) for key, s in streams.items()))
    while taken := list(itertools.islice(merged, job.batch)):
        if not (kept := [(pair, key) for pair, key in taken if wanted(pair[0])]):
            continue
        batch = reader.batch([pair for pair, _ in kept])
        chunks = dict(batch.chunks)
        rows: dict[BucketKey, list[int]] = defaultdict(list)
        for (i, _), key in kept:
            rows[key].append(len(chunks[i]))
        sent = [(progress[key], progress[key].send(len(n), sum(n))) for key, n in rows.items()]
        yield replace(batch, landed=functools.partial(_landed, sent, told))


async def let_trainer_go(entry: content_directory.Entry) -> None:
    """The bucket whose writer trains `entry`'s slice released, if this process holds it."""
    held = hosted.trainer_bucket(entry)
    if held is not None:
        await cw.release(held)


async def _caught_up(
    job: Job, reader: Reader, run: hosted.Run, ns: str, stream: Iterator[Pair], record: Record
) -> tuple[int, load.Loaded]:
    """The documents of a bucket of namespace `ns` an earlier run handed to a write, as
    its `record` gives them: those that landed counted, not written again, and those not
    known to have landed written again, only what did not land (`load.write_again`), their
    copies too. How many were counted and what was written again."""
    counted, again = 0, load.Loaded()
    for d, directory, chunks in reader.counted(itertools.islice(stream, record.written)):
        run.count(ns, d, directory, chunks)
        run.rows[ns] += chunks
        counted += 1
        if d < job.copy_below:
            for org in job.neighbours:
                run.mirrored[org] += 1
                run.copies += chunks
    for part in itertools.batched(
        itertools.islice(stream, record.sent - record.written), job.batch
    ):
        docs = await reader.batch(part).documents()
        got = await load.write_again(job.entries[ns], docs, run.layouts[ns])
        copies = [d for d in docs if d.index < job.copy_below]
        for org, entries in job.neighbours.items() if copies else ():
            copy = await load.write_again(entries[ns], copies, run.layouts[ns])
            run.mirrored[org] += copy.documents
            run.copies += copy.chunks
        for doc in docs:
            run.count(ns, doc.index, doc.directory, len(doc.texts))
        run.rows[ns] += got.chunks
        again.add(got)
    return counted, again


async def load_buckets(
    job: Job, at_mark: Callable[[int, int], Awaitable[None]], told: Callable[[int], None]
) -> dict[str, Any]:
    """The job's buckets written, each from where its record says an earlier run stopped
    (`_caught_up`), then the rest as `load_corpus` writes them, and what the legs read of
    them (`Run.count`). After each batch landed, `told` is told the chunks the job's
    buckets hold. At each of the job's shares, once its writes drained, the first
    namespace's trainer bucket is let go if this process holds it, for the coordinator's
    checkpoint, and `at_mark` runs with the mark's number and the namespace's rows."""
    folder = Path(job.folder)
    progress = {key: Progress(folder, key) for key in job.buckets}
    streams = {key: dealt_pairs(folder, key) for key in job.buckets}
    args = argparse.Namespace(in_flight=job.in_flight)
    with reading(job) as reader:

        def landed() -> None:
            told(sum(run.rows.values()))

        batches = functools.partial(_job_batches, job, reader, streams, progress, landed)
        name = fits.SELF_HOSTED if job.spec is None else fits.GENERATOR
        source = hosted.Source(name, [], batches)
        run = hosted.Run(
            args,
            job.entries,
            hosted.layouts(job.total),
            source,
            neighbours=job.neighbours,
            caps=job.caps,
            copy_below=job.copy_below,
            exhaustive_rows=0,
        )
        counted, again = 0, load.Loaded()
        for key, stream in streams.items():
            n, got = await _caught_up(job, reader, run, key[0], stream, progress[key].record)
            progress[key].caught_up(got.chunks)
            counted += n
            again.add(got)
        landed()
        reached = itertools.count()

        async def at_share(_: int) -> None:
            if (FIXED, hosted.trainer_number(job.entries[FIXED])) in job.buckets:
                await hosted.checks_ended([job.entries[FIXED]], job.training_wait)
                await let_trainer_go(job.entries[FIXED])
            await at_mark(next(reached), run.rows[FIXED])

        # The CPU a document of the documents this run writes afresh, the counting and the
        # writing again left out.
        cpu = time.process_time()
        fresh = await hosted.load_corpus(run, job.shares, at_share)
        cpu_s = time.process_time() - cpu
    # The checks its writers started, at the catalog's growth, end before it lets them go.
    copies = [e for entries in job.neighbours.values() for e in entries.values()]
    await hosted.checks_ended([*job.entries.values(), *copies], job.training_wait)
    return {
        "loaded": {
            "documents": counted + again.documents + fresh["documents"],
            "chunks": sum(run.rows.values()),
            "refused": again.refused + fresh["refused"],
            "vectors_dropped": again.vectors_dropped + fresh["vectors_dropped"],
            "left_out": fresh["left_out"],
            "written": fresh["documents"],
            "cpu_s": cpu_s,
        },
        "rows": dict(run.rows),
        "group_rows": {ns: dict(found) for ns, found in run.group_rows.items()},
        "wide_rows": dict(run.wide_rows),
        "directories": {g: dict(found) for g, found in run.directories.items()},
        "gets": run.gets,
        "ended": run.ended,
        "mirrored": dict(run.mirrored),
        "copies": run.copies,
    }


def exit_with_parent() -> None:
    """Exit this process at once when the process that started it is gone: one killed runs
    no exit handler that would stop its children, and a loader left running would hold its
    buckets and write on with no one to read what it loaded."""
    parent = multiprocessing.parent_process()
    if parent is not None:
        threading.Thread(target=_exit_after, args=(parent,), daemon=True).start()


def _exit_after(parent: BaseProcess) -> None:
    parent.join()
    os._exit(1)


def loader_process(
    job: Job,
    *,
    configured: Mapping[str, Any],
    reports: Any,
    go: Synchronized[int],
    chunks: Any,
) -> None:
    """Loader `job` in a process of its own, under the settings of the process that
    started it (`configured`): each mark it reaches reported on `reports` with the first
    namespace's rows, then waiting until `go` has passed it; the chunks its buckets hold in
    its slot of `chunks` as each batch lands; once it is done what it loaded, or why it
    failed."""
    exit_with_parent()
    for name, value in configured.items():
        setattr(settings, name, value)
    try:
        found = asyncio.run(_loader(job, reports, go, chunks))
    except BaseException as e:
        reports.put(("failed", job.number, f"{type(e).__name__}: {e}"))
        raise
    reports.put(("done", job.number, found))


async def _loader(job: Job, reports: Any, go: Synchronized[int], chunks: Any) -> dict[str, Any]:
    async def at_mark(i: int, rows: int) -> None:
        reports.put(("mark", job.number, (i, rows)))
        while go.value <= i:  # noqa: ASYNC110 — a value shared with the coordinator's process
            await asyncio.sleep(GO_POLL_S)

    def told(n: int) -> None:
        chunks[job.number] = n

    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        async with load.writing():
            return await load_buckets(job, at_mark, told)
    finally:
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


# --- the coordinator ----------------------------------------------------------------------
Report = tuple[str, int, Any]  # its kind, the loader's number and what it says


async def barriers(
    run: hosted.Run,
    jobs: Sequence[Job],
    report: Callable[[Collection[int]], Awaitable[Report]],
    go: Synchronized[int],
    marks: Sequence[int],
    at_mark: Callable[[int], Awaitable[None]],
    held: Callable[[], int],
) -> list[dict[str, Any]]:
    """The loaders' reports (`report`, given the loaders done) until each is done: each
    mark once every loader with a share of it reported it or is done, with the first
    namespace's rows then and the chunks the loaders hold (`held`), and `go` moved past
    it. A mark their rows do not reach is left out, and said so. What each
    loader loaded, in the jobs' order. RuntimeError for a loader that failed."""
    holders = {job.number for job in jobs if job.shares}
    at: dict[int, dict[int, int]] = defaultdict(dict)
    done: dict[int, dict[str, Any]] = {}
    missed = []

    async def take() -> None:
        kind, number, value = await report(done.keys())
        if kind == "failed":
            raise RuntimeError(f"loader {number} failed: {value}")
        if kind == "mark":
            at[value[0]][number] = value[1]
        else:
            done[number] = value

    for i, n in enumerate(marks):
        while not holders <= at[i].keys() | done.keys():
            await take()
        run.rows[FIXED] = sum(
            at[i][k] if k in at[i] else done[k]["rows"].get(FIXED, 0) for k in holders
        )
        run.chunks = held()
        if run.rows[FIXED] >= n:
            await at_mark(n)
            # The checkpoint took the trainer bucket: its loader takes it again.
            await let_trainer_go(run.entries[FIXED])
        else:
            missed.append(n)
        go.value = i + 1
    while len(done) < len(jobs):
        await take()
    if missed:
        print(f"checkpoints not reached: {missed}", file=sys.stderr)
    return [done[job.number] for job in jobs]


async def _report(reports: Any, processes: Mapping[int, Any], done: Collection[int]) -> Report:
    """The loaders' next report. RuntimeError once one that is not done has exited and left
    nothing to read: it failed before it could say so, or was killed."""
    while True:
        exited = [n for n, p in processes.items() if n not in done and p.exitcode is not None]
        try:
            return await asyncio.to_thread(reports.get, True, REPORT_POLL_S)
        except queue.Empty:
            if exited:
                code = processes[exited[0]].exitcode
                raise RuntimeError(f"loader {exited[0]} exited with {code}") from None


async def in_processes(
    run: hosted.Run,
    jobs: Sequence[Job],
    marks: Sequence[int],
    at_mark: Callable[[int], Awaitable[None]],
    target: Callable[..., None] = loader_process,
) -> list[dict[str, Any]]:
    """`jobs`, each in a process of its own (`target`) under this process's settings, with
    each mark run as `barriers` runs it: what each loaded. A loader left running when it
    fails is stopped."""
    ctx = multiprocessing.get_context("spawn")
    reports, go = ctx.Queue(), ctx.Value(ctypes.c_int, 0)
    chunks = ctx.Array(ctypes.c_longlong, len(jobs))
    configured = dict(settings)
    processes: dict[int, Any] = {}
    try:
        for job in jobs:
            processes[job.number] = ctx.Process(
                target=target,
                args=(job,),
                kwargs={"configured": configured, "reports": reports, "go": go, "chunks": chunks},
                daemon=True,
            )
            processes[job.number].start()
        report = functools.partial(_report, reports, processes)
        found = await barriers(run, jobs, report, go, marks, at_mark, lambda: sum(chunks[:]))
        for process in processes.values():
            await asyncio.to_thread(process.join)
        return found
    finally:
        for process in processes.values():
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join)


def tallied(run: hosted.Run, found: Sequence[Mapping[str, Any]], seconds: float) -> dict[str, Any]:
    """What the loaders loaded, in `run` as the legs read it and as the load's figures."""
    loaded: Counter[str] = Counter()
    run.rows, run.mirrored, run.copies = Counter(), Counter(), 0
    for f in found:
        loaded.update(f["loaded"])
        run.rows.update(f["rows"])
        run.wide_rows.update(f["wide_rows"])
        for ns, rows in f["group_rows"].items():
            run.group_rows[ns].update(rows)
        for g, directories in f["directories"].items():
            run.directories[g].update(directories)
        run.gets += f["gets"]
        run.ended += f["ended"]
        run.mirrored.update(f["mirrored"])
        run.copies += f["copies"]
    # Each loader kept the lowest-numbered groups it saw, so these are counted whole.
    for g in sorted(run.directories)[hosted.DEAL_SAMPLE :]:
        del run.directories[g]
    run.sampled = [-g for g in run.directories]
    heapq.heapify(run.sampled)
    run.gets = sorted(run.gets)[:STATEMENT_CALLS]
    run.ended.sort()
    run.chunks = loaded["chunks"]
    cpu_s, written = loaded.pop("cpu_s"), loaded.pop("written")
    return {
        **loaded,
        "seconds": seconds,
        "loaders": len(found),
        "cpu_s_a_document": round(cpu_s / written, 4) if written else None,
    }


def saved_load(run: hosted.Run, loaded: Mapping[str, Any]) -> dict[str, Any]:
    """The load's figures and what the legs read of it, as JSON holds them: each map keyed
    by a number or a directory as a list of pairs."""
    return {
        "loaded": dict(loaded),
        "rows": dict(run.rows),
        "chunks": run.chunks,
        "group_rows": {ns: list(found.items()) for ns, found in run.group_rows.items()},
        "wide_rows": dict(run.wide_rows),
        "directories": [[g, list(found.items())] for g, found in run.directories.items()],
        "gets": run.gets,
        "ended": run.ended,
        "mirrored": dict(run.mirrored),
        "copies": run.copies,
    }


def restored(run: hosted.Run, saved: Mapping[str, Any]) -> dict[str, Any]:
    """The load `saved_load` saved, back in `run`: its figures."""
    run.rows, run.chunks = Counter(saved["rows"]), saved["chunks"]
    for ns, rows in saved["group_rows"].items():
        run.group_rows[ns] = Counter(dict(rows))
    run.wide_rows = Counter(saved["wide_rows"])
    run.directories.clear()
    for g, directories in saved["directories"]:
        run.directories[g] = Counter(dict(directories))
    run.sampled = [-g for g in run.directories]
    heapq.heapify(run.sampled)
    run.gets = list(saved["gets"])
    run.ended = [(d, directory) for d, directory in saved["ended"]]
    run.mirrored, run.copies = Counter(saved["mirrored"]), saved["copies"]
    return dict(saved["loaded"])


async def _dealt(run: hosted.Run, total: int) -> tuple[dict[BucketKey, int], int]:
    """A fresh load's deal (`deal_texts`, `deal_indices`), on writer buckets counted for
    its loaders (`bucket_counts`) in its own org and each neighbour org, recorded in the
    results (`deal_record`): each bucket's documents and the index below which a document
    is copied."""
    args, folder = run.args, deal_folder(run.args)
    counts = bucket_counts(total, args.loaders)
    run.entries = await with_buckets(run.entries, counts)
    run.neighbours = {org: await with_buckets(e, counts) for org, e in run.neighbours.items()}
    folder.mkdir(parents=True, exist_ok=True)
    deal: Callable[..., Dealt] = deal_indices
    if run.source.spec is None:
        after = run.source.queries[-1].index if run.source.queries else -1
        deal = functools.partial(deal_texts, Path(args.texts), after)
    dealt = await asyncio.to_thread(deal, total, run.entries, folder, copied(args))
    run.results["deal"] = {
        **deal_record(args),
        **dealt.texts,
        "copy_below": dealt.copy_below,
        "buckets": counts,
        "sizes": [[ns, b, n] for (ns, b), n in sorted(dealt.sizes.items())],
    }
    run.save(run.results)
    return dict(dealt.sizes), dealt.copy_below


async def _dealt_before(run: hosted.Run) -> tuple[dict[BucketKey, int], int]:
    """The deal of the load a run resumes, once each namespace, its own and its neighbours',
    holds the writer buckets it was dealt over and each bucket's live documents lie within
    its record (`resumed`)."""
    deal, folder = run.results["deal"], deal_folder(run.args)
    for entries in (run.entries, *run.neighbours.values()):
        changed = [ns for ns, e in entries.items() if e.writer_buckets != deal["buckets"][ns]]
        if changed:
            raise RuntimeError(f"{', '.join(changed)} changed writer buckets since the deal")
    sizes = {(ns, int(b)): n for ns, b, n in deal["sizes"]}
    for key in sizes:
        await resumed(run.entries[key[0]], key[1], read_record(folder, key))
    return sizes, deal["copy_below"]


async def load_over_processes(
    run: hosted.Run,
    total: int,
    marks: Sequence[int],
    at_mark: Callable[[int], Awaitable[None]],
) -> dict[str, Any]:
    """The load, over `--loaders` processes: dealt (`_dealt`), or the deal of the load a run
    resumes (`_dealt_before`); the buckets dealt over the loaders (`assigned`), each loader
    writing its own (`load_buckets`), each mark of the first namespace's rows a barrier
    (`barriers`). A resumed load leaves out the marks the records' rows passed, and a load
    that ended is read back (`restored`). What the loaders loaded is in `run`, and the
    figures returned (`tallied`), saved in the deal folder (`LOADED`)."""
    args, folder = run.args, deal_folder(run.args)
    if args.resume and (folder / LOADED).exists():
        print("the load ended before the resume: read back", file=sys.stderr)
        return restored(run, json.loads((folder / LOADED).read_text()))
    sizes, copy_below = await (_dealt_before(run) if args.resume else _dealt(run, total))
    start = sum(read_record(folder, key).rows for key in sizes if key[0] == FIXED)
    if passed := [n for n in marks if n <= start]:
        print(f"checkpoints passed before the resume: {passed}", file=sys.stderr)
    marks = [n for n in marks if n > start]
    fixed = sum(n for (ns, _), n in sizes.items() if ns == FIXED)
    jobs = [
        Job(
            number=number,
            buckets=keys,
            entries=dict(run.entries),
            neighbours={org: dict(e) for org, e in run.neighbours.items()},
            total=total,
            folder=str(folder),
            shares=shares(marks, sum(sizes[k] for k in keys if k[0] == FIXED), fixed),
            caps=caps(args.rung, sizes, keys),
            copy_below=copy_below,
            batch=args.batch,
            in_flight=args.in_flight,
            training_wait=args.training_wait,
            spec=run.source.spec,
            texts=args.texts or "",
            model=run.entries[FIXED].models[0],
            concurrency=args.embed_concurrency,
        )
        for number, keys in enumerate(assigned(sizes, args.loaders))
    ]
    started = time.monotonic()
    found = await in_processes(run, jobs, marks, at_mark)
    loaded = tallied(run, found, time.monotonic() - started)
    with (folder / LOADED).open("w") as f:
        json.dump(saved_load(run, loaded), f)
    return loaded
