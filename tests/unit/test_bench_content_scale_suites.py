"""The suites rung H1 runs on its kept services (`bench/content_scale_suites.py`): the stub
Drive change list the permissions suite drains, refusing an expired token and every token of
an earlier sequence, its unchanged files sharing one list; the migration suite's fixture
shares in the org and in each namespace, its superseded versions, its guarded rows' keys,
its writer processes' runs of the load's documents read from its deal, every document the
run left live written by default, the documents its erasure leg deleted left out, a short
deal and one not the run's refused before any write, a writer stopping at the first batch
that holds a document the load lost, a failed writer stopping the others, a failed beat
that does not stop the heartbeat and a delivery that waits once after a pass that publishes
nothing; the leakage suite's run with its section's plugin and the left-out cases
deselected; each suite refused without the kept services, the Postgres authority or what it
needs itself, or when its estimated spend passes what the run's cap leaves; and the suite
command naming a spend file not written yet and wiring the process before a suite runs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import multiprocessing
import os
import subprocess
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bench import content_scale as cli
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_loaders as loaders
from bench import content_scale_main as cm
from bench import content_scale_suites as suites
from bench.content_scale_corpus import uri_of
from server.clients import gdrive
from server.core import pg, retention_stamps
from server.identity.app import retention_stamp
from server.knowledge.app import pg_delivery
from server.knowledge.domain.content_seal import doc_address
from server.settings import settings

pytest_plugins = ("pytester",)

ENDPOINTS = {"writer": "w.invalid:8443", "search": "s.invalid:8443", "database": "ladder"}
SERVICES = {"services": {"svc-w": 5.0, "svc-s": 4.0}, "at": 0.0}
# Kept since the epoch, a spend the cap leaves room for.
KEPT = {"kept": {**ENDPOINTS, **SERVICES}, "spend": [], "spend_cap": {"usd": 1e9}}
KEPT_SERVICES = suites.Kept(**ENDPOINTS)


async def test_the_stub_change_list_pages_its_sequence_and_refuses_old_tokens() -> None:
    up = suites.Upstream({})
    start = await up.start_page_token("token")
    for n in range(3):
        up.change(suites.file_id(n), suites.GRANTED_READER)

    first = await up.changes("token", start, limit=2)
    rest = await up.changes("token", first.token, limit=2)

    assert [c["fileId"] for c in first.changes] == ["ladder-file-0", "ladder-file-1"]
    assert not first.ended
    assert [c["fileId"] for c in rest.changes] == ["ladder-file-2"] and rest.ended
    listed = rest.changes[0]["file"]
    assert listed["permissions"] == suites.permissions_of(suites.GRANTED_READER)
    assert listed["webViewLink"] == suites.link("ladder-file-2")
    up.refused.add(first.token)
    with pytest.raises(gdrive.PageTokenRefused):
        await up.changes("token", first.token, limit=2)
    up.start_again()
    with pytest.raises(gdrive.PageTokenRefused):
        await up.changes("token", start, limit=2)
    assert await up.start_page_token("token") == "1-0"
    assert (await up.changes("token", "1-0", limit=2)).changes == []


def test_a_change_replaces_the_list_the_unchanged_files_share() -> None:
    shared = suites.permissions_of(suites.KEPT_READER)
    up = suites.Upstream(dict.fromkeys(["a", "b"], shared))
    up.change("a", suites.GRANTED_READER)
    assert up.lists["a"] == suites.permissions_of(suites.GRANTED_READER)
    assert up.lists["b"] is shared and shared == suites.permissions_of(suites.KEPT_READER)


def test_one_namespace_s_documents_at_h1_are_those_the_load_deals_its_second() -> None:
    dealt = load.DEAL.count(1) * gates.RUNGS["H1"].documents // len(load.DEAL)
    assert suites.PERMISSION_DOCUMENTS == dealt


def test_the_fixture_s_kinds_take_their_shares_of_the_org_apart() -> None:
    n = 100_000
    kinds = [cm.kinds_of(i) for i in range(n)]
    for kind, (every, _) in cm.SHARES.items():
        assert sum(kind in k for k in kinds) == n // every
    assert all(len(k) <= 1 for k in kinds)


def test_each_namespace_holds_every_kind_at_its_share() -> None:
    n = 100_000
    found: dict[str, Counter[str]] = {ns: Counter() for ns in load.NAMESPACES}
    for i in range(n):
        found[load.namespace_of(i)].update(cm.kinds_of(i))
    for namespace, documents in hosted.dealt(n).items():
        shares = {kind: documents // every for kind, (every, _) in cm.SHARES.items()}
        assert found[namespace] == shares, namespace


def test_the_held_documents_fall_on_every_erased_user_and_no_other() -> None:
    held = [cm.fixture_doc(i, "ns0", f"ladder://doc/{i}", "text") for i in range(200_000)]
    held = [d for d in held if "held" in d.kinds]
    assert {d.user_id for d in held} == {f"ladder-user-{u}" for u in range(cm.ERASED_USERS)}
    assert cm.fixture_doc(1, "ns0", "ladder://doc/1", "text").user_id == "-"


@pytest.mark.parametrize("chunks", [1, 2, 5])
def test_a_superseded_version_is_its_text_without_the_last_window(chunks: int) -> None:
    text = "the minutes of the meeting, word by word, " * 10
    cut = cm.last_window_cut(text, chunks)
    assert text.startswith(cut) and 0 < len(cut) < len(text)
    if chunks > 1:
        assert abs(len(text) - len(cut) - len(text) / chunks) <= 1


def _corpus(tmp_path: Path, lines: int, empty: Collection[int] = ()) -> Path:
    """A corpus of `lines` documents, the lines of `empty` a blank line and a document with
    no text in turn."""
    rows = [json.dumps({"text": f"document {i}", "path": f"d/{i}"}) for i in range(lines)]
    for n, i in enumerate(sorted(empty)):
        rows[i] = json.dumps({"text": "", "path": f"d/{i}"}) if n % 2 else ""
    path = tmp_path / "corpus.jsonl"
    path.write_text("".join(row + "\n" for row in rows))
    return path


def _dealt(tmp_path: Path, path: Path, after: int, total: int) -> tuple[Path, dict[str, Any]]:
    """The deal a run's load of the corpus's `total` documents past line `after` leaves,
    over a few writer buckets a namespace, and the run's results, which record it and a load
    that landed each document whole."""
    entries = {
        ns: SimpleNamespace(writer_buckets=1 + n % 3) for n, ns in enumerate(load.NAMESPACES)
    }
    folder = tmp_path / "h1.deal"
    folder.mkdir()
    dealt = loaders.deal_texts(path, after, total, entries, folder, 0)
    sizes = [[ns, b, n] for (ns, b), n in sorted(dealt.sizes.items())]
    unlanded: dict[str, list[int]] = {cause: [] for cause in gates.UNLANDED}
    loaded = {"left_out": 0, "unlanded": unlanded}
    results = {"deal": {"corpus": "real", "sizes": sizes}, "loaded": loaded}
    (tmp_path / "h1.json").write_text(json.dumps(results))
    return folder, results


def _read(path: Path, found: list[suites.Piece]) -> list[list[int]]:
    """The lines of the corpus each run reads."""
    return [[i for i, _, _ in hosted.texts(path, p.first, p.offset, p.end)] for p in found]


# The load held out the first 7 lines and dealt the 1,000 documents after them, which skip a
# blank line and a document with no text.
_EMPTY = (500, 700)
_DEALT = [i for i in range(7, 1_009) if i not in _EMPTY]


@pytest.mark.parametrize("processes", [1, 3, 7, 8, 10, 12])
def test_each_writer_process_takes_a_run_of_the_load_s_documents_as_long_as_the_next(
    tmp_path: Path, processes: int
) -> None:
    path = _corpus(tmp_path, 1_100, _EMPTY)
    folder, results = _dealt(tmp_path, path, 6, 1_000)

    found = suites.pieces(folder, results, 1_000, processes)

    assert len(found) == processes
    assert (found[0].first, found[-1].end) == (7, 1_009)
    assert [p.first for p in found[1:]] == [p.end for p in found[:-1]]
    read = _read(path, found)
    assert [i for run in read for i in run] == _DEALT
    lengths = [len(run) for run in read]
    assert max(lengths) - min(lengths) <= 1


# Documents the run left out, inside the window: the last document and, at 4 processes, the
# one that would start the second run among them. The erasure leg deleted them, the load
# recorded them as not landed whole, or some of each, 8 by both.
_GONE = [8, 257, 600, 1_008]
_LEFT_OUT = {
    "erasure": (_GONE, {}),
    "load": ([], {"refused": [8, 600], "vectors_dropped": [257, 1_008]}),
    "both": ([8, 257], {"refused": [600], "vectors_dropped": [8, 1_008]}),
}


@pytest.mark.parametrize("by", sorted(_LEFT_OUT))
@pytest.mark.parametrize("processes", [1, 3, 4])
def test_the_documents_the_run_left_out_are_not_written(
    tmp_path: Path, processes: int, by: str
) -> None:
    path = _corpus(tmp_path, 1_100, _EMPTY)
    folder, results = _dealt(tmp_path, path, 6, 1_000)
    gone = _GONE
    deleted, unlanded = _LEFT_OUT[by]
    results[hosted.ERASURE_ENDS] = {"superseded": [], "deleted": deleted}
    results["loaded"]["unlanded"].update(unlanded)

    # By default, every document the run left live.
    count = suites.live_documents(results)
    assert count == 996
    found = suites.pieces(folder, results, count, processes)

    read = [[i for i in run if i not in gone] for run in _read(path, found)]
    assert [i for run in read for i in run] == [i for i in _DEALT if i not in gone]
    lengths = [len(run) for run in read]
    assert max(lengths) - min(lengths) <= 1
    assert all(p.first not in gone for p in found)
    # Each writer is told the ones its own run holds, to skip them.
    assert [sorted(p.skipped) for p in found] == [
        [d for d in gone if p.first <= d < p.end] for p in found
    ]
    with pytest.raises(RuntimeError, match="holds 996 documents the run left live, fewer"):
        suites.pieces(folder, results, 997, processes)


def test_a_deal_of_fewer_documents_is_refused(tmp_path: Path) -> None:
    path = _corpus(tmp_path, 1_100, _EMPTY)
    folder, results = _dealt(tmp_path, path, 6, 1_000)
    with pytest.raises(RuntimeError, match="holds 1,000 documents the run left live, fewer"):
        suites.pieces(folder, results, 1_001, 4)
    with pytest.raises(RuntimeError, match="is missing: --deal-dir names"):
        suites.pieces(tmp_path / "none", results, 10, 2)


def test_a_deal_other_than_the_runs_is_refused(tmp_path: Path) -> None:
    path = _corpus(tmp_path, 1_100, _EMPTY)
    folder, results = _dealt(tmp_path, path, 6, 1_000)
    ns, b, n = results["deal"]["sizes"][0]
    size = n * loaders.PAIR.size
    # Another run's deal: a bucket the run dealt more documents than its file holds.
    results["deal"]["sizes"][0] = [ns, b, n + 1]
    with pytest.raises(
        RuntimeError, match=f"holds {size:,} bytes, not the {size + loaders.PAIR.size:,}"
    ):
        suites.pieces(folder, results, 10, 2)
    results["deal"]["sizes"][0] = [ns, b, n]
    # A file with part of a record past its documents.
    with loaders.deal_path(folder, (ns, b)).open("ab") as f:
        f.write(b"stray")
    with pytest.raises(RuntimeError, match=f"holds {size + 5:,} bytes, not the {size:,} of"):
        suites.pieces(folder, results, 10, 2)
    loaders.deal_path(folder, (ns, b)).unlink()
    with pytest.raises(RuntimeError, match=f"{ns}-{b}.deal is missing"):
        suites.pieces(folder, results, 10, 2)


class _Written(Exception):
    """The suite's writes, stopped where they would start."""


def _migration_writes(monkeypatch: pytest.MonkeyPatch) -> tuple[list[suites.Piece], list[str]]:
    """The runs the migration suite hands its writers, which raise `_Written` in place of
    any write, and the sources it registers in its Postgres; none where it stops before."""
    runs: list[suites.Piece] = []
    registered: list[str] = []

    async def fresh_directory() -> None:
        pass

    async def register_source(org: str, namespace: str, name: str) -> None:
        registered.append(name)

    async def write_main(main: Any, services: Any, args: Any, found: list[suites.Piece]) -> Any:
        runs.extend(found)
        raise _Written

    monkeypatch.setattr(suites, "fresh_directory", fresh_directory)
    monkeypatch.setattr(cm, "register_source", register_source)
    monkeypatch.setattr(suites, "write_main", write_main)
    return runs, registered


async def test_the_migration_suite_refuses_a_short_deal_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _corpus(tmp_path, 100)
    _dealt(tmp_path, path, -1, 50)
    runs, registered = _migration_writes(monkeypatch)
    args = SimpleNamespace(
        documents=51, processes=2, deal_dir="", results=str(tmp_path / "h1.json")
    )
    with pytest.raises(RuntimeError, match="holds 50 documents the run left live, fewer"):
        await suites.migration(KEPT_SERVICES, args)
    assert runs == [] and registered == []


@pytest.mark.parametrize(
    ("documents", "end", "per_run", "skipped"),
    [
        # By default, every document the run left live, in runs [1, 26) and [26, 50). Each
        # one left out counts once: 30, deleted and with a vector dropped, under `deleted`;
        # 0, before the first run, too.
        (None, 50, [[7, 12], [30]], {"deleted": 3, "refused": 1, "vectors_dropped": 0}),
        # The first 20, in runs [1, 13) and [13, 23): none left out past 22 counts.
        (20, 23, [[7, 12], []], {"deleted": 2, "refused": 1, "vectors_dropped": 0}),
    ],
)
async def test_the_migration_suite_writes_the_documents_left_live_and_counts_each_left_out_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    documents: int | None,
    end: int,
    per_run: list[list[int]],
    skipped: dict[str, int],
) -> None:
    path = _corpus(tmp_path, 100)
    _, results = _dealt(tmp_path, path, -1, 50)
    results[hosted.ERASURE_ENDS] = {"superseded": [], "deleted": [0, 7, 30]}
    results["loaded"]["unlanded"] = {"refused": [12], "vectors_dropped": [30]}
    (tmp_path / "h1.json").write_text(json.dumps(results))
    runs, registered = _migration_writes(monkeypatch)
    args = SimpleNamespace(
        documents=documents, processes=2, deal_dir="", results=str(tmp_path / "h1.json")
    )
    with pytest.raises(_Written):
        await suites.migration(KEPT_SERVICES, args)
    gone = (0, 7, 12, 30)
    read = [i for run in _read(path, runs) for i in run if i not in gone]
    assert read == [i for i in range(end) if i not in gone]
    assert runs[0].first == 1
    assert [sorted(p.skipped) for p in runs] == per_run
    assert registered == [suites.MIGRATION_SOURCE]
    # The section's documents and those it counts as left out add up to the window's.
    counted = suites.skipped_by_cause(results, end)
    assert counted == skipped
    assert len(read) + sum(counted.values()) == end


def test_a_guarded_row_keys_its_document_apart_where_the_sort_key_names_no_address() -> None:
    row: Any = SimpleNamespace(
        org="o", namespace="ns1", source_uri="ladder://doc/3", version=7, revision=2
    )
    columns = frozenset({"org", "namespace", "source_uri", "dataset_id", "row_id"})
    rows = cm.Guarded(columns, ("dataset_id",))
    assert cm.guarded_row(rows, row) == {
        "org": "o",
        "namespace": "ns1",
        "source_uri": "ladder://doc/3",
        "dataset_id": "ladder://doc/3",
    }
    turns = cm.Guarded(frozenset({"org", "namespace", "source_uri", "revision"}))
    assert cm.guarded_row(turns, row) == {
        "org": "o",
        "namespace": "ns1",
        "source_uri": "ladder://doc/3",
        "revision": 2,
    }


def test_a_guarded_table_s_org_and_namespace_never_take_the_address() -> None:
    types = dict.fromkeys(["org", "namespace", "dataset_id"], "String") | {"row_id": "UInt64"}
    key = ["org", "namespace", "dataset_id", "row_id"]
    assert cm.address_columns(key, types) == ("dataset_id",)
    assert cm.address_columns([*key, "source_uri"], types) == ()


async def test_a_failed_beat_is_logged_and_the_next_one_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    beats: list[int] = []
    fourth = asyncio.Event()

    async def beat() -> None:
        beats.append(len(beats))
        if len(beats) == 4:
            fourth.set()
        if len(beats) == 2:
            raise OSError("pool timed out")

    monkeypatch.setattr(cm, "_beat", beat)
    monkeypatch.setattr(settings, "instance_heartbeat_seconds", 0.01)
    with pytest.raises(ValueError, match="the block's own"):
        async with cm.beating():
            # The beats after the one that failed still run.
            await asyncio.wait_for(fourth.wait(), 10)
            raise ValueError("the block's own")
    assert "heartbeat failed: OSError: pool timed out" in capsys.readouterr().err


async def test_the_delivery_waits_while_a_pass_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owed = [1, 1, 0]
    passes = [(1, 0, 0), (1, 1, 0)]

    async def fetchrow(sql: str, org: str) -> dict[str, int]:
        return {"owed": owed.pop(0), "parked": 0}

    async def publish_due(limit: int) -> tuple[int, int, int]:
        return passes.pop(0)

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    slept: list[float] = []
    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    monkeypatch.setattr(pg_delivery, "publish_due", publish_due)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    await cm.deliver_owed("org-d")
    # The pass that published nothing (a claim released with ClickHouse away) waits once;
    # the pass that published goes on at once.
    assert slept == [cm._DELIVERY_WAIT_S]
    assert owed == [] and passes == []


async def test_a_failed_writer_process_stops_the_others_at_once() -> None:
    started = time.monotonic()
    with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context("spawn")) as pool:
        with pytest.raises(ValueError):
            calls: list[tuple[Callable[..., Any], tuple[Any, ...]]] = [
                (int, ("not a number",)),
                (time.sleep, (120,)),
            ]
            await suites.run_all(pool, calls)
    assert time.monotonic() - started < 60
    assert multiprocessing.active_children() == []


def _stub_writes(monkeypatch: pytest.MonkeyPatch, lost: set[int]) -> tuple[list[int], list[int]]:
    """The documents the migration suite's writers hand main's writer, on a kept shard whose
    load landed each document whole but those of `lost`, read at each batch, and those the
    writers read of the shard."""
    written: list[int] = []
    asked: list[int] = []

    @contextlib.asynccontextmanager
    async def kept_shard(services: Any) -> AsyncIterator[tuple[Any, dict[str, Any]]]:
        yield None, {ns: (1, n) for n, ns in enumerate(load.NAMESPACES)}

    async def copy_types() -> dict[str, str]:
        return {}

    async def landed(c: Any, ns: Any, keys: list[bytes]) -> dict[bytes, suites.Landed]:
        index = {doc_address(uri_of(i)): i for i in range(100)}
        asked.extend(index[k] for k in keys)
        return {k: suites.Landed(1, 1, 8) for k in keys if index[k] not in lost}

    class Writer:
        def __init__(self, org: str, embedder: Any) -> None:
            pass

        async def write(self, namespace: str, docs: list[Any], *_: Any) -> cm.Written:
            written.extend(d.i for d in docs)
            return cm.Written(documents=Counter({namespace: len(docs)}))

    async def beat() -> None:
        pass

    monkeypatch.setattr(suites, "kept_shard", kept_shard)
    monkeypatch.setattr(suites, "copy_types", copy_types)
    monkeypatch.setattr(suites, "landed", landed)
    monkeypatch.setattr(suites, "get_embedder", lambda: None)
    monkeypatch.setattr(cm, "Writer", Writer)
    monkeypatch.setattr(cm, "_beat", beat)
    return written, asked


async def test_a_writer_skips_the_documents_the_run_left_out_and_stops_at_any_other_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _corpus(tmp_path, 30)
    # Document 3 the load lost and recorded, and 5 the erasure leg deleted.
    lost = {3, 5}
    written, asked = _stub_writes(monkeypatch, lost)
    main = suites.Main("org-w", 8, 16, "ladder")
    args = SimpleNamespace(texts=str(path), batch=4, in_flight=1)
    piece = suites.Piece(0, 0, 30, frozenset({3, 5}))

    out = await suites.write_part(main, KEPT_SERVICES, args, piece)
    assert sorted(written) == [i for i in range(30) if i not in lost]
    assert sum(out.documents.values()) == 28
    # Neither is read of the kept shard.
    assert sorted(asked) == sorted(written)

    # Document 1, which the run did not leave out, is lost too: the first batch, the first
    # namespace's four documents, holds it, and nothing is written.
    written.clear()
    lost.add(1)
    with pytest.raises(RuntimeError, match="did not land line 2 of --texts whole and did not"):
        await suites.write_part(main, KEPT_SERVICES, args, piece)
    assert written == []


def test_only_a_piece_s_lines_of_the_corpus_are_parsed(tmp_path: Path) -> None:
    path = tmp_path / "corpus.jsonl"
    path.write_text('not json\n{"text": "b", "path": "d/1"}\n\n{"text": "d", "path": "d/3"}\nnot\n')
    assert list(hosted.texts(path, 1, len("not json\n"), 4)) == [(1, "b", "d"), (3, "d", "d")]


def _args(tmp_path: Path, name: str, results: dict[str, Any], **extra: Any) -> Any:
    path = tmp_path / "h1.json"
    path.write_text(json.dumps(results))
    return SimpleNamespace(
        name=name,
        results=str(path),
        texts="",
        **{"hours": 1.0, "spend_file": None, "cloud_service": "", **extra},
    )


@pytest.mark.parametrize(
    "results",
    [
        {"rung": "H1"},
        {"kept": {"cloud_org": "org-1", "search": "s.invalid:8443", "database": "ladder"}},
        {"kept": {"writer": "w.invalid:8443", "search": "s.invalid:8443"}},
    ],
    ids=["no-kept-record", "no-writer", "no-database"],
)
def test_a_suite_is_refused_without_every_kept_service(
    results: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert "--keep-services" in str(suites.refusal(_args(tmp_path, "permissions", results)))


def test_a_suite_is_refused_without_the_postgres_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert suites.refusal(_args(tmp_path, "permissions", KEPT)) is None
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert "LOOM_PG_DSN" in str(suites.refusal(_args(tmp_path, "permissions", KEPT)))


def test_a_suite_whose_estimated_spend_passes_the_caps_remainder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    now = 2 * 3600.0
    results = {
        "kept": {**ENDPOINTS, **SERVICES},
        "spend": [{"what": "rung H1", "hours": 5.0, "dollars": 50.0}],
        "spend_cap": {"usd": 100.0},
    }
    # $50 spent and two hours kept at $9 an hour leave $32 of the cap.
    assert suites.cap_refusal(results, [], 3.0, now) is None
    assert suites.cap_refusal(results, [], 4.0, now) == (
        "its 4 h at the kept services' $9.00 an hour, $36.00, pass the $32.00 left of the spend cap"
    )
    # The answers' model dollars count toward the cap too.
    answers = {"spend": [{"what": "the agents' model calls", "hours": 0.0, "dollars": 10.0}]}
    assert "pass the $22.00 left" in str(suites.cap_refusal(results, [answers], 3.0, now))
    uncapped = {**results, "spend_cap": {}}
    assert "recorded no spend cap" in str(suites.cap_refusal(uncapped, [], 0.0, now))

    # The suite command refuses before it starts, the answers' file read with the run's.
    monkeypatch.setattr(suites, "time", SimpleNamespace(time=lambda: now))
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(answers))
    args = _args(tmp_path, "permissions", results, hours=3.0, spend_file=[str(path)])
    assert "pass the $22.00 left" in str(suites.refusal(args))
    args.spend_file = None
    assert suites.refusal(args) is None


def test_the_migration_suite_writes_main_s_tables_on_the_kept_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert "--texts" in str(suites.refusal(_args(tmp_path, "migration", KEPT)))
    # The suite reads the deal of a load of the real corpus that ended.
    deal = {"deal": {"corpus": "real"}}
    generator = {"deal": {"corpus": "generator"}, "loaded": {}}
    for results in (KEPT, {**KEPT, **deal}, {**KEPT, **generator}):
        args = _args(tmp_path, "migration", results)
        args.texts = "corpus.jsonl"
        assert "load of the real corpus ended" in str(suites.refusal(args))
    # A load that left documents out at its caps, as only H2's does.
    deal = {"deal": {"corpus": "real", "sizes": [["ns", 0, 150_000], ["ns", 1, 50_000]]}}
    unlanded: dict[str, list[int]] = {"refused": [4], "vectors_dropped": [9]}
    capped = {**KEPT, **deal, "loaded": {"left_out": 2_000, "unlanded": unlanded}}
    args = _args(tmp_path, "migration", capped)
    args.texts = "corpus.jsonl"
    assert "the load left 2,000 out at its caps" in str(suites.refusal(args))
    # A load that recorded more than a hundred thousandth of its documents as not landed
    # whole: the third document is one past the bound.
    recorded = {"left_out": 0, "unlanded": unlanded}
    unlanded["refused"].append(17)
    args = _args(tmp_path, "migration", {**KEPT, **deal, "loaded": recorded})
    args.texts = "corpus.jsonl"
    assert str(suites.refusal(args)) == (
        "the run's load recorded 3 of its 200,000 documents as not landed whole (2 refused, "
        "1 vectors_dropped), more than the 2 its gate allows"
    )
    # Two, at the bound, are left out.
    unlanded["refused"].pop()
    args = _args(tmp_path, "migration", {**KEPT, **deal, "loaded": recorded})
    args.texts = "corpus.jsonl"
    monkeypatch.setattr(settings, "ch_host", "127.0.0.1")
    monkeypatch.setattr(settings, "ch_port", 8123)
    assert "name the kept writer service, w.invalid:8443" in str(suites.refusal(args))
    monkeypatch.setattr(settings, "ch_host", "w.invalid")
    monkeypatch.setattr(settings, "ch_port", 8443)
    monkeypatch.setattr(settings, "document_object_store", "clickhouse")
    assert "LOOM_DOCUMENT_OBJECT_STORE=s3" in str(suites.refusal(args))
    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(settings, "document_s3_bucket", "originals")
    assert "--cloud-service" in str(suites.refusal(args))
    args.cloud_service = "svc-w"
    monkeypatch.setattr(settings, "content_cloud_api_key", "")
    assert "LOOM_CONTENT_CLOUD_API_KEY" in str(suites.refusal(args))
    monkeypatch.setattr(settings, "content_cloud_api_key", "key:secret")
    monkeypatch.setattr(settings, "content_cloud_organization", "org-1")
    assert suites.refusal(args) is None


def test_the_leakage_suite_runs_against_a_server_on_the_kept_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.delenv("LOOM_BASE_URL", raising=False)
    args = _args(tmp_path, "leakage", KEPT)
    assert "LOOM_BASE_URL" in str(suites.refusal(args))
    monkeypatch.setenv("LOOM_BASE_URL", "http://127.0.0.1:7777")
    monkeypatch.setattr(settings, "ch_host", "127.0.0.1")
    monkeypatch.setattr(settings, "ch_port", 8123)
    assert "name the kept writer service, w.invalid:8443" in str(suites.refusal(args))
    monkeypatch.setattr(settings, "ch_host", "w.invalid")
    monkeypatch.setattr(settings, "ch_port", 8443)
    assert suites.refusal(args) is None


def test_the_leakage_suite_writes_its_section_with_the_left_out_cases_deselected(
    tmp_path: Path,
) -> None:
    ran: list[tuple[list[str], Path]] = []

    def runner(argv: list[str], *, cwd: Path, check: bool) -> Any:
        ran.append((argv, cwd))
        return subprocess.CompletedProcess(argv, 1)

    out = tmp_path / "out" / "leakage.json"
    assert suites.leakage(str(out), runner) == 1
    [(argv, cwd)] = ran
    assert cwd == suites.ROOT and out.parent.is_dir()
    assert argv[:5] == [sys.executable, "-m", "pytest", "-p", "tests._leakage_section"]
    assert argv[5:7] == ["--leakage-section", str(out)]
    assert argv[-1] == suites.LEAKAGE_SUITE
    left_out = {a.removeprefix(f"--deselect={suites.LEAKAGE_SUITE}::") for a in argv[7:-1]}
    assert left_out == set(gates.LEAKAGE_LEFT_OUT)


@pytest.mark.parametrize("planted", [False, True])
def test_the_leakage_suite_run_writes_the_section_its_gate_reads(
    planted: bool, pytester: pytest.Pytester
) -> None:
    """A stub of the suite, of a clean case, a planted cross-org read when asked, and the
    cases the ladder's stack leaves out, run as the suite runs it."""
    cases = ["def test_clean():\n    pass\n"]
    if planted:
        cases.append("def test_planted():\n    assert False, 'org B read org A'\n")
    cases += [f"def {name}():\n    pass\n" for name in gates.LEAKAGE_LEFT_OUT]
    stub = pytester.path / suites.LEAKAGE_SUITE
    stub.parent.mkdir(parents=True)
    stub.write_text("\n\n".join(cases))

    def runner(argv: list[str], *, cwd: Path, check: bool) -> Any:
        env = {**os.environ, "PYTHONPATH": str(suites.ROOT)}
        return subprocess.run([*argv, "-p", "no:randomly"], cwd=pytester.path, env=env)

    out = pytester.path / "leakage.json"
    assert suites.leakage(str(out), runner) == int(planted)
    section = json.loads(out.read_text())
    assert section == {
        "cross_org_reads": int(planted),
        "ran": 1 + planted,
        "left_out": sorted(gates.LEAKAGE_LEFT_OUT),
    }
    line = gates.leakage({"leakage": section}, gates.Model())
    assert line.verdict == ("fail" if planted else "pass")


def test_the_suite_command_names_its_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    results = tmp_path / "h1.json"
    results.write_text(json.dumps({"rung": "H1"}))
    out = tmp_path / "permissions.json"
    argv = ["suite", "permissions", "--results", str(results), "--out", str(out), "--hours", "2"]
    # A spend file not written yet is named, so a mistyped one shows beside the refusal.
    later = tmp_path / "h1-answer.json"
    assert cli.main([*argv, "--spend-file", str(later)]) == 2
    err = capsys.readouterr().err
    assert f"spend files not written yet, counted as none: {later}" in err
    assert "refused: the suites run on the services a run kept" in err
    assert not out.exists()


def test_the_suite_command_wires_the_process_before_a_suite_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command, not the test session, registers the retention stamper main's tables
    take: a process the tests did not wire refuses their inserts without it."""
    monkeypatch.setattr(retention_stamps, "_stamper", None)
    monkeypatch.setattr(suites, "refusal", lambda args: None)
    stampers: list[object] = []

    def run(args: Any) -> int:
        stampers.append(retention_stamps._stamper)
        return 0

    monkeypatch.setattr(suites, "run", run)
    argv = ["suite", "migration", "--results", str(tmp_path / "h1.json"), "--out", "m.json"]
    assert cli.main([*argv, "--texts", "corpus.jsonl", "--hours", "12"]) == 0
    assert stampers == [retention_stamp.stamp_rows]
