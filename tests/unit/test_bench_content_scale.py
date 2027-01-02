"""bench/content_scale.py and bench/content_scale_run.py: the plan of each rung, a hosted
rung refused before anything is created, and on a build without its needs before its corpus
is read, rung H3 refused on a generator whose rows are lighter than real ones or of another
spec, rung H1 refused until rung L's results pass on the model file's lines, with each
failing check's detail, rung L refused without a rig or a spec and run as load on a
generator whose check failed or never ran, its generator saved apart from the growth file's,
its results saved after each row and kept by a resumed run of the same draw, the
vector-growth leg on small real and generated vectors over its calibration grid, its
measurements kept and read back only by a run of the same queries, seed and settings, its
check alone, and the generator's filtered check on the held-out vectors alone, rung H1's
results and points saved as it measures them, kept services dropped, all or one, their hours
in the spend at their prices, and guarded at the run's spend cap with the answers' spend
counted, one a drop at the cap left standing dropped at the next reading, the growth fit
over every file's points with the generator section rung H3 reads, its checkpoints' bytes
among it, refused over generator points of another spec than the rig's, the judge's exit
codes on merged results files and sections read whole, its refusal of two files that hold
one section with different values but a section read whole, a run's own record left out, and
rung H3's generator gate the same beside rung L's results in either order, and rung L's
share grants, truth chunks, result rows from stubbed searches, its scheduled writer, its
timed writes of one document beside the batches, the documents of both drawn off the loop,
each timed write and step and the write-chain section from them, the rate it reached and the
process it runs in, and its readers' warm gets; the sections rung L counts once its writer
stopped, in order: each op's most statements a call under a tag of its own, after a write
that started each bucket's writer, the masking pass's deletes with their plans and reads,
and keyed reads of each case with each timed round's figures, the warm ones after an untimed
pass, and a refill search's rounds once its page's versions are ended; a resumed load
started once the masking pass took the versions an earlier run ended, and stopped by a pass
that failed; and the code partitions' parts read after the load and recorded. The rig's
vector-growth section holds the recall across shards and, with a model, after 30 days of
inserts. The results saver makes its file's directory when it is made. A resumed rung H1
starts from the results and points the run it resumes saved. A fresh hosted run refuses
results that record services still billing. While another process holds a run's lock, a run
refuses before any check and a drop and a guard refuse, and the kernel lets go of the lock
once that process is killed. No server and no spend."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import os
import pickle
import re
import select
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from bench import content_scale as cli
from bench import content_scale_corpus as corpus
from bench import content_scale_fit as fits
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_loaders as loaders
from bench import content_scale_rig as rig
from bench import content_scale_run as run
from server.core import ch, content_directory, pg
from server.knowledge.app import content_search
from server.knowledge.app import content_writer as cw
from server.knowledge.domain.content_batch import Read, Refusal
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.store.content_search import HeadCheck
from server.settings import settings
from tests.unit import test_content_search as search_tests
from tests.unit import test_vector_leg as vector_tests
from tests.unit.test_bench_content_scale_gates import (
    checkpoint_bytes,
    passing_h1,
    passing_model,
    passing_results,
)


@pytest.fixture(autouse=True)
def on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs each test as on Linux: a hosted rung is refused elsewhere. The test of that
    refusal sets its own platform."""
    monkeypatch.setattr(sys, "platform", "linux")


def test_plan_names_what_each_rung_judges_holds_and_points_to(capsys, monkeypatch) -> None:
    # Only the content tier serving searches is missing from this build.
    assert cli.main(["plan", "--rung", "H3"]) == 0
    out = capsys.readouterr().out

    assert f"starts: no, rung H3 needs {gates.CUTOVER.label}\n" in out
    assert gates.MOVES.label not in out
    assert "leakage cases: " + "; ".join(gates.RUNGS["H3"].leakage) in out
    [judges] = [line for line in out.splitlines() if "judges: " in line]
    assert {"moves", "org_deletion"} <= set(judges.split(": ")[1].split(", "))
    assert "held back:" not in out

    assert cli.main(["plan", "--rung", "H2"]) == 0
    assert "starts: yes" in capsys.readouterr().out

    assert cli.main(["plan", "--rung", "H1"]) == 0
    out = capsys.readouterr().out
    [judges] = [line for line in out.splitlines() if "judges: " in line]
    assert {"permissions", "erasure_passes", "migration"} <= set(judges.split(": ")[1].split(", "))
    assert "held back:" not in out

    assert "records as load" not in out

    assert cli.main(["plan"]) == 0
    out = capsys.readouterr().out
    assert "starts: yes" in out
    assert "reported by bench/prefix_dims.py: dimensions" in out
    [load_line] = [line for line in out.splitlines() if "records as load" in line]
    assert load_line == (
        "  records as load, the generator is not evidence: "
        "end_to_end, cold, exhaustive, latency, lexical, cost"
    )

    # A gate whose need the build lacks is named with what it waits for.
    monkeypatch.setattr(gates.Need, "held", lambda self: self is not gates.MOVES)
    assert cli.main(["plan", "--rung", "H3"]) == 0
    out = capsys.readouterr().out
    assert f"held back: moves, until the build has {gates.MOVES.label}\n" in out
    assert f"held back: org_deletion, until the build has {gates.MOVES.label}\n" in out


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        ([], "name their endpoints"),
        (["--writer", "w:1", "--search", "s:1"], "the spend's approval"),
        (["--writer", "w:1", "--search", "s:1", "--approve-spend"], "--rung-l"),
        (["--rung", "H2", "--writer", "w:1", "--search", "s:1", "--approve-spend"], "3x peak"),
        (["--rung", "H3", "--writer", "w:1", "--search", "s:1", "--approve-spend"], "generator"),
    ],
)
def test_a_hosted_rung_is_refused_before_anything_is_created(
    tmp_path, capsys, monkeypatch, extra, why
) -> None:
    def no_run(*args: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    monkeypatch.setattr(run, "rung_l", no_run)
    monkeypatch.setattr(hosted, "rung", no_run)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    # The build holds every rung's needs: each refusal is the run's own.
    monkeypatch.setattr(gates.Need, "held", lambda self: True)
    out = tmp_path / "h1.json"

    assert cli.main(["run", "--rung", "H1", "--out", str(out), *extra]) == 2

    assert why in capsys.readouterr().err
    assert not out.exists()


def _texts(tmp_path: Any) -> str:
    """A real corpus of one document, with the path the directory layout deals it by."""
    path = tmp_path / "c.jsonl"
    path.write_text(json.dumps({"text": "a b", "path": "repo/a.md"}) + "\n")
    return str(path)


def test_h2_with_every_argument_is_refused_until_the_build_has_its_needs(
    tmp_path, capsys, monkeypatch
) -> None:
    def no_run(*args: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")

    def unread(path: Any) -> Any:
        raise AssertionError("the build's needs refuse before the corpus is read")

    monkeypatch.setattr(hosted, "rung", no_run)
    monkeypatch.setattr(hosted, "texts", unread)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(gates.Need, "held", lambda self: self is not gates.BACKUPS)
    out = tmp_path / "h2.json"
    model = tmp_path / "model.json"
    model.write_text(json.dumps({"narrowest_draws": 40, "peak_rate": 300.0}))
    argv = [
        *("run", "--rung", "H2", "--out", str(out), "--writer", "w:1", "--search", "s:1"),
        *("--approve-spend", "--cloud-org", "o", "--service", "s=9", "--hourly-usd", "9"),
        *("--spend-cap-usd", "500"),
        *("--texts", _texts(tmp_path), "--model", str(model), "--peak-rate", "300"),
    ]

    assert cli.main(argv) == 2

    assert f"rung H2 needs {gates.BACKUPS.label}" in capsys.readouterr().err
    assert not out.exists()


RIG_SPEC = {"seed": 0, "dims": 1024}


def _generator_section() -> dict[str, Any]:
    """A growth file's generator section at `RIG_SPEC`: its rows as heavy as real ones at
    one H1 checkpoint, and every check passed."""

    def passed(names: tuple[str, ...]) -> list[dict[str, str]]:
        return [{"name": name, "verdict": "pass", "detail": ""} for name in names]

    return {
        "spec": RIG_SPEC,
        "tables": [
            *checkpoint_bytes(fits.GENERATOR, 1e5, 100.0),
            *checkpoint_bytes(fits.SELF_HOSTED, 1e5, 100.0),
        ],
        "generator_check": passed((fits.CALIBRATED, *fits.GENERATOR_FIGURES)),
        "filtered_check": passed(fits.FILTERED_FIGURES),
        "slope": {"verdict": "pass", "detail": ""},
    }


FAILED_DETAIL = "predicted 1861, real 2672 (1988 to 3333)"


def _failed(key: str, at: int = 0) -> dict[str, Any]:
    """A growth file whose generator section failed the `at`th check under `key`."""
    section = _generator_section()
    failed = section["slope"] if key == "slope" else section[key][at]
    failed.update(verdict="fail", detail=FAILED_DETAIL)
    return {"generator": section}


def _without(key: str) -> dict[str, Any]:
    """A growth file whose generator section has no checks under `key`."""
    return {"generator": {k: v for k, v in _generator_section().items() if k != key}}


def _lighter(table: str) -> dict[str, Any]:
    """A growth file whose generator's `table` is 2% lighter a row than the real one."""
    section = _generator_section()
    lighter = next(r for r in section["tables"] if r["table"] == table)
    lighter["bytes"] *= 0.98
    return {"generator": section}


ON_THE_RIG = ["--corpus", "generator", "--rig", "RIG"]
PAST_IT = "rung H3's legs are not in this harness yet"  # past the generator's refusal


@pytest.mark.parametrize(
    ("extra", "growth", "why"),
    [
        ([], None, "--corpus generator"),
        (["--corpus", "generator"], None, "the spec the rig calibrated: --rig"),
        (ON_THE_RIG, None, "--growth, H1's growth file"),
        (
            ON_THE_RIG,
            {"vector_growth": {}},
            "lighter load: the generator fails bytes a row: no checkpoint both measured",
        ),
        (
            ON_THE_RIG,
            _lighter("postings"),
            "H3's lines would pass on a lighter load: the generator fails postings: bytes a "
            "chunk at 1e+05 chunks: 98.0 against 99.0, 1% under the real corpus's 100.0",
        ),
        (ON_THE_RIG, _without("tables"), "the generator fails bytes a row"),
        # The rig's checks and H1's slope are recorded beside the gate, not required.
        (ON_THE_RIG, _failed("generator_check", 1), PAST_IT),
        (ON_THE_RIG, _failed("filtered_check", 1), PAST_IT),
        (ON_THE_RIG, _without("filtered_check"), PAST_IT),
        (ON_THE_RIG, _failed("slope"), PAST_IT),
        (
            ON_THE_RIG,
            {"generator": {**_generator_section(), "spec": {**RIG_SPEC, "seed": 1}}},
            "of another spec than --rig's",
        ),
        (ON_THE_RIG, {"generator": _generator_section()}, PAST_IT),
    ],
)
def test_h3_is_refused_on_a_generator_lighter_than_real_rows_or_of_another_spec(
    tmp_path, capsys, monkeypatch, extra, growth, why
) -> None:
    def no_run(*args: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    monkeypatch.setattr(hosted, "rung", no_run)
    out = tmp_path / "h3.json"
    rig = tmp_path / "rig.json"
    rig.write_text(json.dumps({"spec": RIG_SPEC}))
    argv = [
        *("run", "--rung", "H3", "--out", str(out), "--writer", "w:1", "--search", "s:1"),
        *("--approve-spend", *(str(rig) if a == "RIG" else a for a in extra)),
    ]
    if growth is not None:
        path = tmp_path / "h1-growth.json"
        path.write_text(json.dumps(growth))
        argv += ["--growth", str(path)]

    assert cli.main(argv) == 2

    assert why in capsys.readouterr().err
    assert not out.exists()


def test_rung_l_is_refused_without_a_rig(tmp_path, capsys, monkeypatch) -> None:
    def no_run(*args: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    monkeypatch.setattr(run, "rung_l", no_run)
    out = tmp_path / "l.json"

    assert cli.main(["run", "--out", str(out)]) == 2

    assert "rung L draws its corpus from the generator a rig calibrated: --rig" in (
        capsys.readouterr().err
    )
    assert not out.exists()
    # Rung L's rig check names the missing flag itself, whoever calls it.
    args = cli.parser().parse_args(["run", "--out", str(out)])
    assert cli.rig_refusal(args) == (
        "rung L draws its corpus from the generator a rig calibrated: --rig"
    )


def _rig(tmp_path, checks: list[dict[str, str]], seed: int = 3) -> str:
    path = tmp_path / "rig.json"
    spec = corpus.Spec(seed=seed, topics=1024, doc_spread=0.4)
    path.write_text(json.dumps({"spec": asdict(spec), "generator_check": checks}))
    return str(path)


PASSED = [{"name": "calibrated below the held-out size", "verdict": "pass", "detail": ""}]
FAILED = [*PASSED, {"name": "rows for recall 0.95", "verdict": "fail", "detail": "outside"}]
FILTERED = [{"name": fits.FILTERED_FIGURES[0], "verdict": "fail", "detail": "outside"}]


@pytest.mark.parametrize("checks", [[], FAILED], ids=["never ran", "failed"])
def test_rung_l_runs_on_a_generator_whose_check_failed_or_never_ran_as_load(
    tmp_path, monkeypatch, checks
) -> None:
    seen: list[Any] = []

    async def rung_l(args: Any, spec: corpus.Spec, generator: Any, save: Any, earlier: Any) -> Any:
        seen.append((spec, generator))
        return await rung_l_saving(args, spec, generator, save, earlier)

    monkeypatch.setattr(run, "rung_l", rung_l)
    rig_out, out = tmp_path / "rig.json", tmp_path / "l.json"
    spec = corpus.Spec(seed=3, topics=1024, doc_spread=0.4)
    found = {"spec": asdict(spec), "generator_check": checks, "filtered_check": FILTERED}
    rig_out.write_text(json.dumps(found))

    assert cli.main(["run", "--rig", str(rig_out), "--out", str(out)]) == 0

    section = {**found, "load": True}
    assert seen == [(spec, section)]
    assert json.loads(out.read_text())["load_generator"] == section


def test_rung_l_is_refused_on_a_rig_output_that_names_no_spec(tmp_path, capsys, monkeypatch):
    def no_run(*args: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    monkeypatch.setattr(run, "rung_l", no_run)
    rig_out, out = tmp_path / "rig.json", tmp_path / "l.json"
    rig_out.write_text(json.dumps({"generator_check": PASSED}))

    assert cli.main(["run", "--rig", str(rig_out), "--out", str(out)]) == 2

    assert f"refused: {rig_out} names no generator spec: --rig takes the rig's output" in (
        capsys.readouterr().err
    )
    assert not out.exists()


class _Saved(Exception):
    """Stops rung L's run at its first save, before the load."""


async def first_save(monkeypatch, generator: dict[str, Any]) -> dict[str, Any]:
    """The results rung L's run saves before its load, which a resumed run reads back."""

    async def search_client(shard: int) -> Any:
        return None

    async def shard_storage(client: Any, database: str) -> load.Storage:
        return load.Storage(("S3",), None)

    monkeypatch.setattr(run.content_directory, "search_client", search_client)
    monkeypatch.setattr(load, "shard_storage", shard_storage)
    saved: list[dict[str, Any]] = []

    def save(results: dict[str, Any]) -> None:
        saved.append(json.loads(json.dumps(results)))
        raise _Saved

    args = cli.parser().parse_args(["run", "--rig", "rig.json", "--out", "l.json"])
    spec = corpus.Spec(**generator["spec"])
    with pytest.raises(_Saved):
        await run._on_stack(args, spec, generator, 1, None, save, {})
    [found] = saved
    return found


async def test_rung_l_saves_its_generator_as_load_generator_apart_from_the_growth_files(
    monkeypatch,
) -> None:
    generator = {"spec": asdict(corpus.Spec(seed=3)), "generator_check": PASSED, "load": True}

    found = await first_save(monkeypatch, generator)

    assert found["load_generator"] == generator
    # `generator` is the growth file's section, which rung H3's gate reads.
    assert "generator" not in found


async def rung_l_saving(
    args: Any, spec: corpus.Spec, generator: Any, save: Any, earlier: Any
) -> dict[str, Any]:
    """`run.rung_l` up to its first save, which a resumed run reads back."""
    saved = {"rung": "L", "load_generator": generator, "drawn": run.drawn(args), "searches": []}
    save(saved)
    return saved


def test_rung_l_draws_from_the_rigs_generator_and_saves_after_each_row(
    tmp_path, monkeypatch, capsys
):
    out = tmp_path / "l.json"
    seen: list[Any] = []

    async def rung_l(
        args: Any, spec: corpus.Spec, generator: Any, save: Any, earlier: Any
    ) -> dict[str, Any]:
        seen.append((spec, earlier))
        saved = {
            "rung": "L",
            "load_generator": generator,
            "drawn": run.drawn(args),
            "searches": [{"row": 1}],
        }
        save(saved)
        assert json.loads(out.read_text())["searches"] == [{"row": 1}]
        return saved | {
            "searches": [{"row": 1}, {"row": 2}],
            "statements": {"content.search": 6},
            "documents": args.documents,
        }

    monkeypatch.setattr(run, "rung_l", rung_l)
    rig_out = _rig(tmp_path, PASSED)

    first = ["run", "--rig", rig_out, "--out", str(out), "--documents", "10", "--queries", "5"]
    assert cli.main(first) == 0

    assert seen == [(corpus.Spec(seed=3, topics=1024, doc_spread=0.4), {})]
    found = json.loads(out.read_text())
    assert found["documents"] == 10 and len(found["searches"]) == 2
    assert found["drawn"] == {
        "documents": 10,
        "seed": 0,
        "queries": 5,
        "ingest_rate": 0.0,
        "lexical_weight": rig.LEXICAL_WEIGHT,
    }
    assert not (tmp_path / "l.json.part").exists()
    # A resumed run is given the earlier one's results, whose rows and statements it keeps.
    assert cli.main([*first, "--resume"]) == 0
    assert seen[1][1]["searches"] == [{"row": 1}, {"row": 2}]
    assert seen[1][1]["statements"] == {"content.search": 6}
    # One with another rig's generator, or with no saved run, is refused before any load.
    other = tmp_path / "other"
    other.mkdir()
    other_rig = _rig(other, PASSED, seed=4)
    assert cli.main(["run", "--rig", other_rig, "--out", str(out), "--resume"]) == 2
    assert f"refused: {out} holds no run of this rig's generator" in capsys.readouterr().err
    missing = str(tmp_path / "none.json")
    assert cli.main(["run", "--rig", rig_out, "--out", missing, "--resume"]) == 2
    assert len(seen) == 2


SAME_DRAW = ["--documents", "10", "--queries", "5"]


@pytest.mark.parametrize(
    ("changed", "edited", "why"),
    [
        (["--documents", "11", "--queries", "5"], {}, "other documents"),
        (["--documents", "10", "--queries", "6"], {}, "other queries"),
        ([*SAME_DRAW, "--seed", "1"], {}, "other seed"),
        ([*SAME_DRAW, "--ingest-rate", "2"], {}, "other ingest_rate"),
        ([], {}, "other documents, queries"),
        # No flag sets the weight: a run saved at another one, or with none, is refused.
        (SAME_DRAW, {"lexical_weight": rig.LEXICAL_WEIGHT + 0.5}, "other lexical_weight"),
        (SAME_DRAW, {"lexical_weight": None}, "other lexical_weight"),
    ],
)
def test_a_resumed_run_of_another_draw_is_refused(
    tmp_path, capsys, monkeypatch, changed, edited, why
) -> None:
    monkeypatch.setattr(run, "rung_l", rung_l_saving)
    rig_out, out = _rig(tmp_path, PASSED), tmp_path / "l.json"
    base = ["run", "--rig", rig_out, "--out", str(out)]
    assert cli.main([*base, *SAME_DRAW]) == 0
    # `edited` replaces keys of the saved draw, and None drops one.
    found = json.loads(out.read_text())
    for key, value in edited.items():
        if value is None:
            del found["drawn"][key]
        else:
            found["drawn"][key] = value
    out.write_text(json.dumps(found))

    def no_run(*args: Any) -> None:
        raise AssertionError("a refused resume loads nothing")

    monkeypatch.setattr(run, "rung_l", no_run)

    assert cli.main([*base, *changed, "--resume"]) == 2
    assert f"refused: {out} holds a run drawn with {why}" in capsys.readouterr().err


def test_judge_merges_results_files_and_exits_on_the_rungs_verdict(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    results = passing_results()
    first = {k: results[k] for k in ("searches", "ingest")}
    second = {k: v for k, v in results.items() if k not in first}
    second["searches"] = []
    paths = []
    for name, part in (("a", first), ("b", second)):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(part))
        paths += ["--results", str(path)]
    model = tmp_path / "model.json"
    model.write_text(json.dumps(passing_model()))
    empty = tmp_path / "empty.json"
    empty.write_text("{}")

    assert cli.main(["judge", *paths, "--model", str(model)]) == 0
    assert cli.main(["judge", "--results", str(empty), "--model", str(model)]) == 1
    assert cli.main(["judge", *paths]) == 1  # no model: the lines it gives fail


def _cloud_finds(monkeypatch: pytest.MonkeyPatch, found: dict[str, str]) -> list[str]:
    """The Cloud API a run reads its services from, finding those in `found`, each with
    its endpoint's host; the ids it was asked for."""
    read: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        service = request.url.path.rsplit("/", 1)[-1]
        read.append(service)
        if service not in found:
            return httpx.Response(404, json={})
        endpoints = [{"protocol": "https", "host": found[service], "port": 8443}]
        return httpx.Response(200, json={"result": {"endpoints": endpoints}})

    refusal = functools.partial(hosted.service_refusal, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(hosted, "service_refusal", refusal)
    return read


def test_a_hosted_run_is_refused_on_an_id_the_cloud_api_does_not_find_or_of_another_service(
    tmp_path, capsys, monkeypatch
) -> None:
    def no_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(hosted, "rung", no_run)
    read = _cloud_finds(monkeypatch, {"svc-w": "w.cloud", "svc-s": "s.cloud", "svc-p": "p.cloud"})
    out = tmp_path / "h1.json"
    model = tmp_path / "model.json"
    model.write_text(json.dumps({**passing_model(), "narrowest_draws": 40}))
    argv = [
        *("run", "--rung", "H1", "--out", str(out), "--writer", "w:1", "--search", "s:1"),
        *("--approve-spend", "--cloud-org", "o", "--service", "svc-w-typo=5"),
        *("--service", "svc-s=4", "--hourly-usd", "9", "--spend-cap-usd", "500"),
        *("--texts", _texts(tmp_path), "--model", str(model)),
        *("--rung-l", _written(tmp_path, "l.json", passing_results())),
    ]

    # A drop would take the mistyped id for gone, and the service meant would run on.
    assert cli.main(argv) == 2

    assert "the Cloud API finds no service svc-w-typo in o: --service" in capsys.readouterr().err
    assert read == ["svc-w-typo"]
    assert not out.exists()

    # Another service of the org: a drop would delete it, and --writer's would run on.
    other = [a.replace("svc-w-typo", "svc-p") for a in argv]
    assert cli.main(other) == 2

    assert "service svc-p is not --writer w:1's" in capsys.readouterr().err
    assert read == ["svc-w-typo", "svc-p"]
    assert not out.exists()


def test_a_hosted_run_is_refused_off_linux_before_its_services_or_its_corpus_are_read(
    tmp_path, capsys, monkeypatch
) -> None:
    def unread(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("refused before the corpus and the services are read")

    monkeypatch.setattr(hosted, "refusal", unread)
    monkeypatch.setattr(hosted, "service_refusal", unread)
    monkeypatch.setattr(sys, "platform", "darwin")
    argv = [
        *("run", "--rung", "H1", "--out", str(tmp_path / "h1.json")),
        *("--writer", "w:1", "--search", "s:1", "--approve-spend"),
        *("--model", _written(tmp_path, "model.json", passing_model())),
        *("--rung-l", _written(tmp_path, "l.json", passing_results())),
    ]

    # Its loaders would write the whole load, then fail reading /proc.
    assert cli.main(argv) == 2

    assert capsys.readouterr().err == (
        "refused: rung H1 runs on Linux: its loaders read their peak RSS from /proc\n"
    )


def test_a_hosted_rung_saves_its_results_and_its_points_as_it_measures_them(
    tmp_path, monkeypatch, capsys
) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    read = _cloud_finds(monkeypatch, {"svc-w": "w.cloud", "svc-s": "s.cloud"})
    records = np.zeros((2, 2, 3), dtype=np.float32)
    out = tmp_path / "h1.json"
    model = tmp_path / "model.json"
    model.write_text(json.dumps({**passing_model(), "narrowest_draws": 40}))
    rung_l = _written(tmp_path, "l.json", passing_results())

    resumed: list[tuple[dict[str, Any], list[Any]]] = []
    texts = _texts(tmp_path)
    size = Path(texts).stat().st_size
    dealt = {"texts_sha256": loaders.prefix_digest(Path(texts), size), "texts_bytes": size}

    async def rung(args: Any, save: Any, keep: Any, *, earlier: Any, points: Any) -> Any:
        assert gates.Model.read(args.model).narrowest_draws == 40
        assert read == ["svc-w", "svc-s"]  # the services were read before the run
        with cli.run_lock(out) as free:
            assert not free  # held by the run while it lives
        if args.resume:
            resumed.append((earlier, points))
            return earlier
        assert (earlier, points) == ({}, [])
        deal = {**loaders.deal_record(args), **dealt}
        save({"rung": "H1", "loaded": {"documents": 10}})
        assert json.loads(out.read_text())["loaded"] == {"documents": 10}
        keep([(fits.Point(fits.SELF_HOSTED, 1e5, records), {"rows": 99})])
        spend = [{"what": "rung H1", "hours": 1.0, "dollars": 9.0}]
        results = {"rung": "H1", "deal": deal, "spend": spend}
        loaders.deal_folder(args).mkdir()
        save(results)
        return results

    monkeypatch.setattr(hosted, "rung", rung)
    argv = [
        *("run", "--rung", "H1", "--out", str(out), "--writer", "w:1", "--search", "s:1"),
        *("--approve-spend", "--cloud-org", "o", "--service", "svc-w=5", "--service", "svc-s=4"),
        *("--hourly-usd", "9", "--spend-cap-usd", "500"),
        *("--texts", texts, "--model", str(model), "--rung-l", rung_l),
    ]

    assert cli.main(argv) == 0

    assert read == ["svc-w", "svc-s"]
    read.clear()
    assert json.loads(out.read_text())["spend"] == [
        {"what": "rung H1", "hours": 1.0, "dollars": 9.0}
    ]
    [(point, meta)] = cli.load_points(tmp_path / "h1.npz")
    assert (point.source, point.n, meta) == (
        fits.SELF_HOSTED,
        1e5,
        {"rows": 99, "source": fits.SELF_HOSTED, "n": 1e5},
    )
    assert np.array_equal(point.records, records)

    # A resumed run reads its services again, and starts from the results and the points
    # the run it resumes saved.
    assert cli.main([*argv, "--resume"]) == 0
    assert read == ["svc-w", "svc-s"]
    [(earlier, found)] = resumed
    assert earlier == json.loads(out.read_text())
    assert [(p.n, m) for p, m in found] == [(1e5, meta)]

    # Not while another run, a drop or a guard's reading holds the same results, nor after
    # reading its services.
    with cli.run_lock(out) as held:
        assert held
        assert cli.main([*argv, "--resume"]) == 2
    assert f"refused: another run, a drop or a guard holds {out}" in capsys.readouterr().err
    assert len(resumed) == 1
    assert read == ["svc-w", "svc-s"]


def test_drop_stops_the_kept_services_or_one_and_adds_each_ones_hours_to_the_spend(
    tmp_path, monkeypatch, capsys
) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    dropped: list[tuple[str, list[str]]] = []
    left: list[str] = ["svc-s"]

    async def drop_services(org: str, services: list[str]) -> list[str]:
        dropped.append((org, list(services)))
        return [s for s in services if s in left]

    now = [7200.0]
    monkeypatch.setattr(hosted, "drop_services", drop_services)
    monkeypatch.setattr(hosted, "time", SimpleNamespace(time=lambda: now[0]))
    out = tmp_path / "h1.json"
    kept = {
        "cloud_org": "o",
        "services": {"svc-w": 5.0, "svc-s": 4.0, "svc-x": 1.0},
        "at": 0.0,
        "writer": "w:1",
        "search": "s:1",
        "database": "content_ladder",
    }
    out.write_text(json.dumps({"rung": "H1", "spend": [{"hours": 1.0, "dollars": 9.0}]}))

    assert cli.main(["drop", "--results", str(out)]) == 2
    assert "the run kept no services" in capsys.readouterr().err

    out.write_text(json.dumps({"rung": "H1", "spend": [], "kept": kept}))
    # An id the run did not record is refused: a drop takes no name or prefix.
    assert cli.main(["drop", "--results", str(out), "--service", "svc"]) == 2
    assert "the run kept no service svc" in capsys.readouterr().err
    # The first service the run recorded, which Cloud deletes only once the others are gone.
    assert cli.main(["drop", "--results", str(out), "--service", "svc-w"]) == 2
    assert "drop svc-s, svc-x first, or with it" in capsys.readouterr().err
    assert dropped == []

    # One service alone: the others stay kept from then, with the endpoints.
    assert cli.main(["drop", "--results", str(out), "--service", "svc-x"]) == 0
    found = json.loads(out.read_text())
    assert found["kept"] == {**kept, "services": {"svc-w": 5.0, "svc-s": 4.0}, "at": 7200.0}
    every = "services kept until dropped: svc-w, svc-s, svc-x"
    assert found["spend"] == [{"what": every, "hours": 2.0, "dollars": 20.0}]

    now[0] = 3 * 3600.0
    assert cli.main(["drop", "--results", str(out)]) == 1
    assert "kept for the next drop: svc-s" in capsys.readouterr().err
    found = json.loads(out.read_text())
    assert found["kept"]["services"] == {"svc-s": 4.0}
    assert found["spend"][-1]["dollars"] == 9.0

    left.clear()
    assert cli.main(["drop", "--results", str(out)]) == 0
    found = json.loads(out.read_text())
    assert "kept" not in found and len(found["spend"]) == 3
    assert dropped == [("o", ["svc-x"]), ("o", ["svc-w", "svc-s"]), ("o", ["svc-s"])]


def _kept_results(out: Path, **extra: Any) -> None:
    kept = {
        "cloud_org": "o",
        "services": {"svc-w": 5.0, "svc-s": 4.0},
        "at": 0.0,
        "writer": "w:1",
        "search": "s:1",
        "database": "content_ladder",
    }
    spend = [{"what": "rung H1", "hours": 3.0, "dollars": 30.0}]
    out.write_text(json.dumps({"rung": "H1", "spend": spend, "kept": kept, **extra}))


def test_guard_drops_the_kept_services_at_the_cap_with_the_answers_spend_counted(
    tmp_path, monkeypatch, capsys
) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    dropped: list[tuple[str, list[str]]] = []
    left = [["svc-w"], []]  # the first drop leaves the writer standing, the next takes it

    async def drop_services(org: str, services: list[str]) -> list[str]:
        dropped.append((org, list(services)))
        return left.pop(0)

    now = [0.0]

    def sleep(seconds: float) -> None:
        assert seconds == hosted.METER_S
        now[0] += 3600.0  # an hour a reading

    clock = SimpleNamespace(time=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(hosted, "drop_services", drop_services)
    monkeypatch.setattr(hosted, "time", clock)
    monkeypatch.setattr(cli, "time", clock)
    out = tmp_path / "h1.json"
    _kept_results(out)
    argv = ["guard", "--results", str(out)]

    assert cli.main(argv) == 2
    assert "the run recorded no spend cap" in capsys.readouterr().err

    _kept_results(out, spend_cap={"usd": 100.0})
    answers = tmp_path / "h1-answers.json"
    model_calls = {"what": "the agents' model calls", "hours": 0.0, "dollars": 20.0}
    answers.write_text(json.dumps({"answers": {}, "spend": [model_calls]}))
    # The answers' spend counts, and a file not written yet holds none.
    spend_files = ["--spend-file", str(answers), "--spend-file", str(tmp_path / "later.json")]

    assert cli.main([*argv, *spend_files]) == 1

    # $30 run, $20 model calls and $9 an hour kept: the meter reaches $100 at hour six. The
    # writer that drop left standing is dropped at the next reading.
    assert dropped == [("o", ["svc-w", "svc-s"]), ("o", ["svc-w"])]
    found = json.loads(out.read_text())
    assert "kept" not in found
    assert found["spend_cap"] == {"usd": 100.0, "reached": 104.0}
    assert found["spend"][1:] == [
        {
            "what": "services kept until dropped: svc-w, svc-s",
            "hours": 6.0,
            "dollars": 54.0,
        },
        {"what": "services kept until dropped: svc-w", "hours": 1.0, "dollars": 5.0},
    ]
    err = capsys.readouterr().err
    assert f"spend files not written yet, counted as none: {tmp_path / 'later.json'}" in err
    assert "stopped at the spend cap: its spend, $104.00, reached --spend-cap-usd 100.00" in err
    assert "services NOT dropped, tried again in a minute: svc-w" in err


def test_guard_saves_the_cap_it_reached_before_its_drop(tmp_path, monkeypatch) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    out = tmp_path / "h1.json"
    _kept_results(out, spend_cap={"usd": 100.0})
    read_by_the_drop: list[dict[str, Any]] = []

    async def drop_kept(results: dict[str, Any], services: Any = ()) -> list[str]:
        # What the answers read while the drop waits on Cloud.
        read_by_the_drop.append(json.loads(out.read_text()))
        del results["kept"]
        return []

    monkeypatch.setattr(hosted, "drop_kept", drop_kept)
    # $30 run and $9 an hour kept: $102 at hour eight.
    monkeypatch.setattr(cli, "time", SimpleNamespace(time=lambda: 8 * 3600.0))

    assert cli.main(["guard", "--results", str(out)]) == 1

    [during] = read_by_the_drop
    assert during["spend_cap"] == {"usd": 100.0, "reached": 102.0}
    assert "kept" in during
    assert json.loads(out.read_text())["spend_cap"] == {"usd": 100.0, "reached": 102.0}


@pytest.mark.parametrize(
    ("cap", "code"),
    [({"usd": 100.0}, 0), ({"usd": 100.0, "reached": 104.0}, 1)],
    ids=["before-the-cap", "past-it"],
)
def test_guard_stops_once_a_drop_took_every_kept_service(
    cap, code, tmp_path, monkeypatch, capsys
) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    out = tmp_path / "h1.json"
    _kept_results(out, spend_cap={"usd": 100.0})

    def dropped_meanwhile(seconds: float) -> None:
        out.write_text(json.dumps({"rung": "H1", "spend": [], "spend_cap": cap}))

    monkeypatch.setattr(cli, "time", SimpleNamespace(time=lambda: 0.0, sleep=dropped_meanwhile))

    assert cli.main(["guard", "--results", str(out)]) == code
    assert "no service is kept" in capsys.readouterr().err


def _killed_results(out: Path, *, running: bool = True) -> None:
    """What a run killed an hour in, before it logged its spend, leaves: its start, what it
    ran on and its cap, beside the spend of the run it resumed. Without `running`: a run
    whose results name no service ids."""
    spend = [{"what": "rung H1", "hours": 3.0, "dollars": 30.0}]
    killed: dict[str, Any] = {"started_at": 0.0, "spend_cap": {"usd": 100.0}}
    if running:
        services = {"svc-w": 5.0, "svc-s": 4.0}
        killed["running"] = {"cloud_org": "o", "services": services, "hourly_usd": 10.0}
    out.write_text(json.dumps({"rung": "H1", "spend": spend, **killed}))


def test_drop_takes_the_services_of_a_run_killed_before_its_spend_with_their_hours(
    tmp_path, monkeypatch, capsys
) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    dropped: list[tuple[str, list[str]]] = []

    out = tmp_path / "h1.json"

    async def drop_services(org: str, services: list[str]) -> list[str]:
        # The drop holds the run's lock: no run resumes on the services it deletes.
        with cli.run_lock(out) as free:
            assert not free
        dropped.append((org, list(services)))
        return []

    monkeypatch.setattr(hosted, "drop_services", drop_services)
    monkeypatch.setattr(hosted, "time", SimpleNamespace(time=lambda: 3600.0))
    # A run whose results name no service ids is refused: a drop takes only recorded ids.
    _killed_results(out, running=False)
    assert cli.main(["drop", "--results", str(out)]) == 2
    assert "the run kept no services" in capsys.readouterr().err

    _killed_results(out)
    assert cli.main(["drop", "--results", str(out)]) == 0

    assert dropped == [("o", ["svc-w", "svc-s"])]
    found = json.loads(out.read_text())
    assert not {"started_at", "running", "kept"} & set(found)
    # The hour since it started at its --hourly-usd, the services' and the embedder's.
    killed = "services of a run killed before its spend, until dropped"
    assert found["spend"][1:] == [
        {"what": killed, "hours": 1.0, "dollars": 10.0},
        {"what": "services kept until dropped: svc-w, svc-s", "hours": 0.0, "dollars": 0.0},
    ]


def test_guard_meters_and_drops_the_services_of_a_run_killed_before_its_spend(
    tmp_path, monkeypatch, capsys
) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    dropped: list[tuple[str, list[str]]] = []
    out = tmp_path / "h1.json"

    async def drop_services(org: str, services: list[str]) -> list[str]:
        # The guard's drop at the cap holds the run's lock, as `drop` does.
        with cli.run_lock(out) as free:
            assert not free
        dropped.append((org, list(services)))
        return []

    now = [3600.0]

    def sleep(seconds: float) -> None:
        now[0] += 3600.0

    clock = SimpleNamespace(time=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(hosted, "drop_services", drop_services)
    monkeypatch.setattr(hosted, "time", clock)
    monkeypatch.setattr(cli, "time", clock)
    _killed_results(out)

    assert cli.main(["guard", "--results", str(out)]) == 1

    # $30 resumed, $10 for the hour before the guard and $9 an hour kept: $103 at hour seven.
    assert dropped == [("o", ["svc-w", "svc-s"])]
    found = json.loads(out.read_text())
    assert found["spend_cap"] == {"usd": 100.0, "reached": 103.0}
    killed = "services of a run killed before its spend, until dropped"
    assert found["spend"][1:] == [
        {"what": killed, "hours": 1.0, "dollars": 10.0},
        {"what": "services kept until dropped: svc-w, svc-s", "hours": 7.0, "dollars": 63.0},
    ]
    assert not {"started_at", "running", "kept"} & set(found)


@pytest.mark.parametrize("command", ["drop", "guard"])
def test_drop_and_guard_leave_the_services_of_a_run_that_still_runs(
    command, tmp_path, monkeypatch, capsys
) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")

    async def drop_services(org: str, services: list[str]) -> list[str]:
        raise AssertionError("a running run's services are its own")

    monkeypatch.setattr(hosted, "drop_services", drop_services)
    out = tmp_path / "h1.json"
    _killed_results(out)
    before = out.read_text()

    with cli.run_lock(out) as held:
        assert held
        assert cli.main([command, "--results", str(out)]) == 2

    assert "refused: the run is still running" in capsys.readouterr().err
    assert out.read_text() == before


def test_guard_skips_its_readings_while_a_resumed_run_writes_and_takes_them_once_it_is_killed(
    tmp_path, monkeypatch, capsys
) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    out = tmp_path / "h1.json"
    _kept_results(out, spend_cap={"usd": 100.0})
    dropped: list[list[str]] = []

    async def drop_services(org: str, services: list[str]) -> list[str]:
        with cli.run_lock(out) as free:
            assert not free
        dropped.append(list(services))
        return []

    now = [0.0]
    resumed = contextlib.ExitStack()
    written: list[str] = []

    def sleep(seconds: float) -> None:
        now[0] += 3600.0
        if now[0] == 3600.0:
            # A run resumes an hour in: it holds the lock, logs the hour the services were
            # kept and records what it runs on.
            assert resumed.enter_context(cli.run_lock(out))
            kept = {"what": "services kept until the run resumed", "hours": 1.0, "dollars": 9.0}
            running = {"cloud_org": "o", "services": {"svc-w": 5.0, "svc-s": 4.0}}
            results = {
                "rung": "H1",
                "spend": [{"what": "rung H1", "hours": 3.0, "dollars": 30.0}, kept],
                "started_at": now[0],
                "running": {**running, "hourly_usd": 10.0},
                "spend_cap": {"usd": 100.0},
            }
            out.write_text(json.dumps(results))
            written.append(out.read_text())
        elif now[0] == 2 * 3600.0:
            # The guard's reading left the run's results alone. Then the run is killed.
            assert out.read_text() == written[0]
            resumed.close()

    clock = SimpleNamespace(time=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(hosted, "drop_services", drop_services)
    monkeypatch.setattr(hosted, "time", clock)
    monkeypatch.setattr(cli, "time", clock)

    with resumed:
        assert cli.main(["guard", "--results", str(out)]) == 1

    # $39 by the resume, $10 for the killed run's hour, then $9 an hour kept: $103 at hour
    # eight.
    assert dropped == [["svc-w", "svc-s"]]
    found = json.loads(out.read_text())
    assert found["spend_cap"] == {"usd": 100.0, "reached": 103.0}
    killed = "services of a run killed before its spend, until dropped"
    assert found["spend"][2:] == [
        {"what": killed, "hours": 1.0, "dollars": 10.0},
        {"what": "services kept until dropped: svc-w, svc-s", "hours": 6.0, "dollars": 54.0},
    ]
    assert not {"started_at", "running", "kept"} & set(found)
    assert "no service is kept" not in capsys.readouterr().err


def _hosted_argv(tmp_path: Path, out: Path) -> list[str]:
    """A fresh rung H1 run to `out` that passes every check on the Cloud API `_cloud_finds`
    finds svc-w and svc-s in."""
    model = _written(tmp_path, "model.json", {**passing_model(), "narrowest_draws": 40})
    return [
        *("run", "--rung", "H1", "--out", str(out), "--writer", "w:1", "--search", "s:1"),
        *("--approve-spend", "--cloud-org", "o", "--service", "svc-w=5", "--service", "svc-s=4"),
        *("--hourly-usd", "9", "--spend-cap-usd", "500"),
        *("--texts", _texts(tmp_path), "--model", model),
        *("--rung-l", _written(tmp_path, "l.json", passing_results())),
    ]


def test_a_fresh_hosted_run_refuses_results_that_record_services_still_billing(
    tmp_path, monkeypatch, capsys
) -> None:
    def no_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(hosted, "rung", no_run)
    read = _cloud_finds(monkeypatch, {"svc-w": "w.cloud", "svc-s": "s.cloud"})
    out = tmp_path / "h1.json"
    argv = _hosted_argv(tmp_path, out)

    # Services a run kept, and a killed run's, which drop and guard find only in its
    # results: a fresh run would replace them, and they would bill on.
    for record in (_kept_results, _killed_results):
        record(out)
        before = out.read_bytes()

        assert cli.main(argv) == 2

        err = capsys.readouterr().err
        assert err.startswith(f"refused: {out} records services still billing")
        assert f"`content_scale.py drop --results {out}`" in err and "--resume" in err
        assert out.read_bytes() == before
        assert read == []

    out.write_text("[]")
    assert cli.main(argv) == 2
    assert capsys.readouterr().err == f"refused: {out}: not a JSON object\n"
    assert read == []

    # An ended run's results, its spend logged and its services dropped, are replaced.
    async def rung(args: Any, save: Any, keep: Any, *, earlier: Any, points: Any) -> Any:
        assert (earlier, points) == ({}, [])
        save({"rung": "H1"})
        return {"rung": "H1"}

    monkeypatch.setattr(hosted, "rung", rung)
    spend = [{"what": "rung H1", "hours": 1.0, "dollars": 9.0}]
    out.write_text(json.dumps({"rung": "H1", "spend": spend}))
    assert cli.main(argv) == 0
    assert json.loads(out.read_text()) == {"rung": "H1"}
    assert read == ["svc-w", "svc-s"]


def test_a_lock_held_in_another_process_refuses_run_drop_and_guard_before_any_check(
    tmp_path, monkeypatch, capsys
) -> None:
    def no_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, "key")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(hosted, "rung", no_run)
    read = _cloud_finds(monkeypatch, {"svc-w": "w.cloud", "svc-s": "s.cloud"})
    out = tmp_path / "h1.json"
    _killed_results(out)
    before = out.read_text()
    # A process of its own holds the lock, as a run, a drop or a guard's reading does.
    holder = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from bench import content_scale as cli\n"
        "with cli.run_lock(Path(sys.argv[1])) as held:\n"
        "    print('held' if held else 'free', flush=True)\n"
        "    time.sleep(600)\n"
    )
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(root)}
    argv = [sys.executable, "-c", holder, str(out)]
    # Leaving the block closes the child's pipe and waits for it.
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, env=env) as child:
        try:
            assert child.stdout is not None
            # A child that hangs before it prints fails the test rather than hanging it.
            ready, _, _ = select.select([child.stdout], [], [], 120)
            assert ready, "the process holding the lock printed nothing in 120 s"
            assert child.stdout.readline() == "held\n"

            # Refused before any check: the billing record and the Cloud API go unread.
            assert cli.main(_hosted_argv(tmp_path, out)) == 2
            refusal = f"refused: another run, a drop or a guard holds {out}\n"
            assert capsys.readouterr().err == refusal
            assert read == []
            for command in ("drop", "guard"):
                assert cli.main([command, "--results", str(out)]) == 2
                assert capsys.readouterr().err == f"refused: {cli.RUN_LIVE}\n"
            assert out.read_text() == before
        finally:
            child.kill()

    # The kernel let go of the lock of the process killed while it held it.
    with cli.run_lock(out) as held:
        assert held


def _points(
    source: str, sizes: tuple[float, ...], slope: float, rung: str, spec: Any = None
) -> list[Any]:
    """Points whose rows for recall 0.95 grow as n ** slope, each query alike, a
    generator's at `spec`."""
    out = []
    for n in sizes:
        rows = 10 * n**slope
        records = np.asarray([[[0.5, 1.0], [rows / 2, rows]]] * 6, dtype=np.float32)
        meta: dict[str, Any] = {"rung": rung}
        if rung != "rig":
            bytes_a_row = 110 if source == fits.GENERATOR else 100
            meta["parts"] = int(n) % 7
            meta["tables"] = {
                t: {"bytes": int(n) * bytes_a_row, "rows": int(n)} for t in gates.BYTES_TABLES
            }
        if spec is not None:
            meta["spec"] = spec
        out.append((fits.Point(source, n, records), meta))
    return out


def test_growth_fits_every_files_points_and_the_generators_slope_on_the_hosted_runs(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(cli.fits, "RESAMPLES", 50)
    checkpoints = (1e5, 1e6, 1e7, 1e8)
    real = tmp_path / "real.npz"
    generated = tmp_path / "generated.npz"
    rig_points = tmp_path / "rig.npz"
    cli.save_points(real, _points(fits.SELF_HOSTED, checkpoints, 0.5, "H1"))
    cli.save_points(generated, _points(fits.GENERATOR, checkpoints, 0.52, "H1", RIG_SPEC))
    cli.save_points(rig_points, _points(fits.GENERATOR, (1e6, 3e6, 8.6e6), 0.7, "rig", RIG_SPEC))
    rig = tmp_path / "rig.json"
    checked = _generator_section()
    del checked["slope"]
    rig.write_text(json.dumps(checked))
    out = tmp_path / "growth.json"

    argv = [
        *("growth", "--points", str(real), "--points", str(generated)),
        *("--points", str(rig_points), "--rig", str(rig), "--out", str(out)),
    ]
    assert cli.main(argv) == 0

    found = json.loads(out.read_text())
    section = found["vector_growth"]
    assert {p[0] for p in section["fit"]["points"]} == {fits.SELF_HOSTED, fits.GENERATOR}
    assert section["generator_slope"]["verdict"] == "pass"
    # The section rung H3's generator gate reads: each hosted checkpoint's rows and bytes by
    # table, and beside them the rig's spec and checks and the slope check.
    assert found["generator"] == {
        **checked,
        "tables": [
            {"rung": "H1", "source": s, "n": n, "table": t, "bytes": int(n) * a, "rows": int(n)}
            for s, a in ((fits.GENERATOR, 110), (fits.SELF_HOSTED, 100))
            for n in checkpoints
            for t in sorted(gates.BYTES_TABLES)
        ],
        "slope": section["generator_slope"],
    }
    assert gates.generator_bytes(found, gates.Model()).verdict == "pass"
    # Each hosted checkpoint's parts, recorded beside the slope; the rig's points have none.
    assert section["parts"] == [
        {"source": source, "n": n, "parts": int(n) % 7}
        for source in sorted((fits.GENERATOR, fits.SELF_HOSTED))
        for n in checkpoints
    ]

    cli.save_points(generated, _points(fits.GENERATOR, checkpoints, 0.7, "H1", RIG_SPEC))
    assert cli.main([*argv[:-4], "--out", str(out)]) == 0
    section = json.loads(out.read_text())["vector_growth"]
    assert section["generator_slope"]["verdict"] == "fail"
    assert {p[0] for p in section["fit"]["points"]} == {fits.SELF_HOSTED}  # no rig check
    # With no rig, no spec ties the slope check to a generator: no generator section.
    assert "generator" not in json.loads(out.read_text())
    assert cli.main(["growth", "--points", str(real), "--out", str(out)]) == 0
    assert "generator_slope" not in json.loads(out.read_text())["vector_growth"]
    assert "generator" not in json.loads(out.read_text())


@pytest.mark.parametrize(
    ("rung", "spec"),
    [("H1", {**RIG_SPEC, "seed": 1}), ("H1", None), ("rig", {**RIG_SPEC, "topics": 1024})],
)
def test_growth_refuses_generator_points_of_another_spec_than_the_rigs(
    tmp_path, rung, spec
) -> None:
    points = tmp_path / "points.npz"
    cli.save_points(points, _points(fits.GENERATOR, (1e5, 1e6), 0.5, rung, spec))
    rig = tmp_path / "rig.json"
    rig.write_text(json.dumps(_generator_section()))
    out = tmp_path / "growth.json"

    with pytest.raises(SystemExit, match="generator points of another spec than"):
        cli.main(["growth", "--points", str(points), "--rig", str(rig), "--out", str(out)])

    assert not out.exists()


def test_judge_reads_a_section_whole_from_its_own_file(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    results = passing_h1()
    embedder = results.pop("embedder")
    paths = {"results": tmp_path / "h1.json", "embedder": tmp_path / "cost.json"}
    paths["results"].write_text(json.dumps(results))
    paths["embedder"].write_text(json.dumps(embedder))
    model = tmp_path / "model.json"
    model.write_text(json.dumps(passing_model()))
    argv = ["judge", "--rung", "H1", "--results", str(paths["results"]), "--model", str(model)]

    assert cli.main(argv) == 1
    assert cli.main([*argv, "--section", f"embedder={paths['embedder']}"]) == 0
    assert "spend: recorded" in capsys.readouterr().out


def _written(tmp_path: Any, name: str, content: dict[str, Any]) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(content))
    return str(path)


def test_merged_joins_list_sections_and_refuses_two_values_of_any_other(tmp_path) -> None:
    a = _written(tmp_path, "a.json", {"searches": [1], "cost": {"x": 1}})
    b = _written(tmp_path, "b.json", {"searches": [2], "cost": {"x": 1}, "get": [3]})

    assert cli.merged([a, b]) == {"searches": [1, 2], "cost": {"x": 1}, "get": [3]}

    growth = _written(tmp_path, "growth.json", {"generator": {"tables": [1]}})
    other = _written(tmp_path, "other.json", {"searches": [4], "generator": {"spec": {}}})
    with pytest.raises(ValueError, match=r"growth\.json and .*other\.json hold different "):
        cli.merged([growth, other])
    with pytest.raises(ValueError, match="different generator sections$"):
        cli.merged([other, a, growth])


def test_merged_leaves_out_each_runs_own_record(tmp_path) -> None:
    # H1's runs on the real corpus and on the generator, each its own load.
    real = {"rung": "H1", "corpus": "real", "loaded": {"documents": 9}, "spend": [1]}
    generated = {"rung": "H1", "corpus": "generator", "loaded": {"documents": 7}, "spend": [2]}
    paths = [
        _written(tmp_path, f"{name}.json", found) for name, found in (("r", real), ("g", generated))
    ]

    assert cli.merged(paths) == {"spend": [1, 2]}


def test_a_section_read_whole_is_not_merged_from_the_results_files(tmp_path) -> None:
    a = _written(tmp_path, "a.json", {"embedder": {"correct": False}, "searches": [1]})
    b = _written(tmp_path, "b.json", {"embedder": {"correct": True}, "searches": [2]})
    embedder = _written(tmp_path, "embedder.json", {"correct": True})
    searches = _written(tmp_path, "searches.json", [9])

    with pytest.raises(ValueError, match="different embedder sections"):
        cli.read_results([a, b])
    found = cli.read_results([a, b], [f"embedder={embedder}"])
    assert found == {"embedder": {"correct": True}, "searches": [1, 2]}
    # A section read whole is another harness's report, a JSON object; list sections are
    # the run's own rows, joined across its results files.
    with pytest.raises(ValueError, match=f"^{re.escape(searches)}: not a JSON object$"):
        cli.read_results([a, b], [f"searches={searches}"])


def test_judge_refuses_results_files_that_hold_one_section_twice(tmp_path, capsys) -> None:
    a = _written(tmp_path, "a.json", {"cost": {"x": 1}})
    b = _written(tmp_path, "b.json", {"cost": {"x": 2}})

    assert cli.main(["judge", "--results", a, "--results", b]) == 2

    assert capsys.readouterr().err == f"refused: {a} and {b} hold different cost sections\n"


@pytest.mark.parametrize("flag", ["--results", "--model", "--section"])
@pytest.mark.parametrize("content", [None, b"{", b"\xff", b"[]"])
def test_judge_refuses_a_file_missing_or_malformed_and_names_it(
    tmp_path, capsys, flag, content
) -> None:
    broken = tmp_path / "broken.json"
    if content is not None:
        broken.write_bytes(content)
    a = _written(tmp_path, "a.json", {"cost": {"x": 1}})
    named = f"cost={broken}" if flag == "--section" else str(broken)

    # Exit 2, not the 1 of a failing gate.
    assert cli.main(["judge", "--results", a, flag, named]) == 2

    err = capsys.readouterr().err
    assert err.startswith("refused: ") and str(broken) in err


async def test_judge_h3_reads_the_growth_files_generator_beside_rung_ls_results_either_way(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    section = {"spec": asdict(corpus.Spec(seed=3)), "generator_check": PASSED, "load": True}
    rung_l = _written(tmp_path, "l.json", await first_save(monkeypatch, section))
    results = passing_results()
    found = {k: results[k] for k in ("vector_growth", "generator")}
    growth = _written(tmp_path, "growth.json", found)
    model = _written(tmp_path, "model.json", passing_model())

    for first, last in ((growth, rung_l), (rung_l, growth)):
        argv = ["judge", "--rung", "H3", "--results", first, "--results", last]
        # The rung fails on its other gates, whose sections no file holds.
        assert cli.main([*argv, "--model", model]) == 1
        assert "generator: pass" in capsys.readouterr().out.splitlines()


def _rung_l_args(
    tmp_path: Any, results: dict[str, Any] | None, *argv: str, model: bool = True
) -> Any:
    """Rung H1's run, with rung L's `results` in two files as its run and the answers
    harness write them apart, and none when None, and with a model file when `model`."""
    files: list[str] = []
    if results is not None:
        answers = _written(tmp_path, "answers.json", {"answers": results.pop("answers")})
        files = ["--rung-l", _written(tmp_path, "l.json", results), "--rung-l", answers]
    if model:
        files += ["--model", _written(tmp_path, "model.json", passing_model())]
    base = ["run", "--rung", "H1", "--out", "h1.json"]
    return cli.parser().parse_args([*base, *files, *argv])


# The load gates rung L records and the hosted rungs judge.
HOSTED_FIGURES = ("exhaustive", "latency", "lexical", "cost")


def _rung_l_as_run() -> dict[str, Any]:
    """Rung L's results whose judged gates pass, with none of the hosted rungs' figures."""
    results = passing_results()
    for name in HOSTED_FIGURES:
        del results[name]
    return results


def test_h1_starts_only_on_rung_l_results_that_pass(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: True)

    assert cli.rung_l_refusal(_rung_l_args(tmp_path, None)) == (
        "rung H1 starts once rung L passes: --rung-l names rung L's results files"
    )
    assert cli.rung_l_refusal(_rung_l_args(tmp_path, _rung_l_as_run(), model=False)) == (
        "rung H1 starts once rung L passes, judged on the model file's lines: --model"
    )
    assert cli.rung_l_refusal(_rung_l_args(tmp_path, _rung_l_as_run())) is None

    no_transitions = _rung_l_as_run()
    del no_transitions["transitions"]
    assert cli.rung_l_refusal(_rung_l_args(tmp_path, no_transitions)) == (
        "rung H1 starts once rung L passes: it fails transitions ("
        + "; ".join(f"{name}: not measured" for name in gates.TRANSITIONS)
        + ")"
    )
    slow = _rung_l_as_run()
    slow["write_chain"]["p99_ms"] = 900.0
    slow["get"][0]["p99_ms"] = 1e6
    # Each failing check with its detail, as the judge prints it.
    assert re.fullmatch(
        r"rung H1 starts once rung L passes: it fails "
        r"write_chain \(chain p99: 900 ms against \d+ over \d+ writes\), "
        r"get \(get p99 at f = 1: 1000000 ms against \d+, p50 \d+ ms over \d+\)",
        cli.rung_l_refusal(_rung_l_args(tmp_path, slow)) or "",
    )
    # A section read whole, as judge's --section reads one.
    transitions = _written(tmp_path, "transitions.json", passing_results()["transitions"])
    no_transitions = _rung_l_as_run()
    del no_transitions["transitions"]
    section = ["--rung-l-section", f"transitions={transitions}"]
    assert cli.rung_l_refusal(_rung_l_args(tmp_path, no_transitions, *section)) is None
    # The files are merged as `judge` merges them, a section read whole aside; two that
    # differ raise, which `run` refuses on.
    extra = ["--rung-l", _written(tmp_path, "extra.json", {"transitions": {}})]
    why = f"{tmp_path / 'l.json'} and {extra[1]} hold different transitions sections"
    with pytest.raises(ValueError, match=f"^{re.escape(why)}$"):
        cli.rung_l_refusal(_rung_l_args(tmp_path, _rung_l_as_run(), *extra))
    assert cli.rung_l_refusal(_rung_l_args(tmp_path, _rung_l_as_run(), *extra, *section)) is None


@pytest.mark.parametrize("flag", ["--model", "--rung-l"])
@pytest.mark.parametrize("content", [None, b"{", b"\xff", b"[]"])
def test_h1_is_refused_on_a_file_missing_or_malformed_and_names_it(
    tmp_path, capsys, flag, content
) -> None:
    path = tmp_path / "broken.json"
    if content is not None:
        path.write_bytes(content)
    files = {
        "--model": _written(tmp_path, "model.json", passing_model()),
        "--rung-l": _written(tmp_path, "l.json", _rung_l_as_run()),
    }
    files[flag] = str(path)
    argv = ["run", "--rung", "H1", "--out", str(tmp_path / "h1.json")]
    argv += ["--writer", "w:1", "--search", "s:1", "--approve-spend"]
    argv += ["--rung-l", files["--rung-l"], "--model", files["--model"]]

    assert cli.main(argv) == 2

    err = capsys.readouterr().err
    assert err.startswith("refused: ") and str(path) in err


@pytest.mark.parametrize("content", [None, b"[]"], ids=["missing", "a list"])
@pytest.mark.parametrize(
    ("rung", "flag"),
    [("H2", "--model"), ("H3", "--growth"), ("H3", "--rig"), ("L", "--rig"), ("L", "--out")],
)
def test_run_is_refused_on_an_input_file_missing_or_not_an_object_and_names_it(
    tmp_path, capsys, monkeypatch, rung, flag, content
) -> None:
    def no_run(*args: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    monkeypatch.setattr(run, "rung_l", no_run)
    monkeypatch.setattr(gates.Need, "held", lambda self: True)
    broken = tmp_path / "broken.json"
    if content is not None:
        broken.write_bytes(content)
    files = {
        "--model": _written(tmp_path, "model.json", {"peak_rate": 300.0}),
        "--growth": _written(tmp_path, "growth.json", {"generator": _generator_section()}),
        "--rig": _written(tmp_path, "rig.json", {"spec": RIG_SPEC}),
        "--out": str(tmp_path / "out.json"),
    }
    files[flag] = str(broken)
    spends = ["--writer", "w:1", "--search", "s:1", "--approve-spend"]
    by_rung = {
        "H2": [*spends, "--leg", "latency", "--model", files["--model"]],
        "H3": [*spends, "--corpus", "generator", "--rig", files["--rig"]],
        # A resumed rung L reads the results it resumes.
        "L": ["--rig", files["--rig"], "--resume"],
    }
    argv = ["run", "--rung", rung, "--out", files["--out"], *by_rung[rung]]
    if rung == "H3":
        argv += ["--growth", files["--growth"]]

    # Exit 2, not the 1 of a traceback.
    assert cli.main(argv) == 2

    err = capsys.readouterr().err
    assert err.startswith("refused: ") and str(broken) in err


def test_rung_ls_results_are_judged_before_h1_starts_and_never_before_h2(
    tmp_path, monkeypatch
) -> None:
    async def found(*_: Any) -> None:
        return None

    monkeypatch.setattr(gates.Need, "held", lambda self: True)
    monkeypatch.setattr(hosted, "refusal", lambda args: None)
    monkeypatch.setattr(hosted, "service_refusal", found)
    services = ["--service", "svc-w=1", "--service", "svc-s=1"]
    ready = ["--writer", "w:1", "--search", "s:1", "--approve-spend", *services]

    assert "--rung-l" in cli._refused(_rung_l_args(tmp_path, None, *ready))
    assert cli._refused(_rung_l_args(tmp_path, _rung_l_as_run(), *ready)) is None
    h2 = ["run", "--rung", "H2", "--out", "h2.json", *ready]
    assert cli._refused(cli.parser().parse_args(h2)) is None


def test_the_saver_makes_its_files_directory_when_made(tmp_path) -> None:
    out = tmp_path / "out" / "content_scale" / "results.json"

    save = cli.saver(out)

    assert out.parent.is_dir()
    save({"searches": [1]})
    assert json.loads(out.read_text()) == {"searches": [1]}


def _small_grid(monkeypatch) -> None:
    """The rig's grid cut to one spec of today's queries and one anchored."""
    monkeypatch.setattr(cli, "GRID_TOPICS", (32,))
    monkeypatch.setattr(cli, "GRID_DOC_SPREADS", (0.6,))
    monkeypatch.setattr(cli, "GRID_CHUNK_SPREADS", (0.4,))
    monkeypatch.setattr(cli, "GRID_ANCHORS", (2,))
    monkeypatch.setattr(cli, "GRID_QUERY_SPREADS", (0.5,))


def test_the_calibration_grid_holds_todays_queries_and_the_anchored_ones() -> None:
    # The grid is fixed: changing it after reading the held-out results would fit the
    # generator to the size it is checked on.
    assert cli.GRID_TOPICS == (1024, 2048, 4096, 8192)
    assert cli.GRID_DOC_SPREADS == (1.0, 0.8, 0.6, 0.4)
    assert cli.GRID_CHUNK_SPREADS == (0.3, 0.4, 0.5)
    assert cli.GRID_ANCHORS == (2, 4, 6)
    assert cli.GRID_QUERY_SPREADS == (0.3, 0.4, 0.5, 0.6, 0.8, 1.0)
    grid = cli.calibration_grid(3, 64)
    queries = [(0, 0.0), *((a, q) for a in (2, 4, 6) for q in (0.3, 0.4, 0.5, 0.6, 0.8, 1.0))]

    assert len(grid) == len(set(grid)) == 912
    assert {(s.seed, s.dims) for s in grid} == {(3, 64)}
    # The document axes outermost, topics first, and each document spec's query models
    # together, today's first.
    assert grid[:19] == [
        corpus.Spec(
            seed=3,
            dims=64,
            topics=1024,
            doc_spread=1.0,
            chunk_spread=0.3,
            query_anchors=a,
            query_spread=q,
        )
        for a, q in queries
    ]
    assert [(s.topics, s.doc_spread, s.chunk_spread) for s in grid[::19]] == [
        (t, d, c)
        for t in (1024, 2048, 4096, 8192)
        for d in (1.0, 0.8, 0.6, 0.4)
        for c in (0.3, 0.4, 0.5)
    ]
    assert [(s.query_anchors, s.query_spread) for s in grid] == queries * 48


def test_a_measurement_is_kept_beside_the_output_and_read_back(tmp_path) -> None:
    path = cli.measured_path(str(tmp_path / "rig.json"))
    specs = [corpus.Spec(topics=t, query_anchors=a) for t in (8, 16) for a in (0, 4)]
    asked: list[tuple[corpus.Spec, float]] = []

    def measure(spec: corpus.Spec, n: float) -> dict[str, float]:
        asked.append((spec, n))
        return {"rows": n * spec.topics + spec.query_anchors, "never": float("inf")}

    made_under = {"queries": 8, "seed": 1, "settings": {"content_list_rows": 355}}
    first = cli.cached(path, measure, made_under)
    got = {(spec, n): dict(first(spec, n)) for spec in specs for n in (100, 200)}
    assert first(specs[0], 100) == got[specs[0], 100]
    assert len(asked) == 8

    assert path == tmp_path / "rig.measured.jsonl"
    again = cli.cached(path, measure, made_under)
    assert {(spec, n): dict(again(spec, n)) for spec in specs for n in (100, 200)} == got
    assert len(asked) == 8  # a second pass measures nothing
    # Figures made under other values are not read, and those values' own are measured and
    # kept apart.
    other = {**made_under, "settings": {"content_list_rows": 200}}
    cli.cached(path, measure, {**made_under, "queries": 9})(specs[0], 100)
    cli.cached(path, measure, {**made_under, "seed": 2})(specs[0], 100)
    cli.cached(path, measure, other)(specs[0], 100)
    assert len(asked) == 11
    cli.cached(path, measure, other)(specs[0], 100)
    cli.cached(path, measure, made_under)(specs[0], 100)
    assert len(asked) == 11


def test_the_rigs_check_alone_writes_no_growth_and_a_rerun_without_it_adds_the_growth(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "REAL_SIZES", (100, 200, 400, 1000))
    monkeypatch.setattr(cli, "HELD_OUT", 1500)
    monkeypatch.setattr(cli, "GENERATOR_SIZES", (1500, 3000))
    monkeypatch.setattr(cli.fits, "RESAMPLES", 50)
    _small_grid(monkeypatch)
    drawn: list[tuple[int, bool]] = []
    real_records = cli._generator_records

    def records(spec: corpus.Spec, n: int, count: int, seed: int, *, codes: bool = True):
        drawn.append((n, codes))
        return real_records(spec, n, count, seed, codes=codes)

    monkeypatch.setattr(cli, "_generator_records", records)
    spec = corpus.Spec(seed=9, dims=24, topics=32)
    vectors, queries = tmp_path / "v.npy", tmp_path / "q.npy"
    np.save(vectors, np.concatenate([corpus.document_vectors(spec, d) for d in range(250)]))
    np.save(queries, np.asarray([q.vector for q in corpus.queries(spec, 8)]))
    out = tmp_path / "rig.json"
    argv = [
        *("rig", "--vectors", str(vectors), "--real-queries", str(queries)),
        *("--queries", "8", "--check-only", "--out", str(out)),
    ]

    assert cli.main(argv) == 0

    found = json.loads(out.read_text())
    assert sorted(found) == ["generator_check", "real_figures", "spec"]
    assert list(found["real_figures"]) == ["100", "200", "400", "1000", "1500"]
    assert sorted(found["real_figures"]["1500"]) == sorted(cli.FIGURES)
    assert found["spec"] in [asdict(s) for s in cli.calibration_grid(0, 24)]
    assert [c["name"] for c in found["generator_check"]] == [
        fits.CALIBRATED,
        *fits.GENERATOR_FIGURES,
    ]
    assert not cli.points_path(str(out)).exists()
    # Each spec at each calibration size it reached, and the pick at the held-out size with
    # its codes: no growth size.
    assert drawn[-1] == (1500, True)
    assert {n for n, _ in drawn} <= {100, 200, 400, 1000, 1500}
    lines = cli.measured_path(str(out)).read_text().splitlines()
    assert len(lines) == len(drawn)

    drawn.clear()
    assert cli.main(argv) == 0
    assert drawn == []  # a rerun reads every generator measurement back
    assert json.loads(out.read_text()) == found
    # A rerun without --check-only reads the calibration and the held-out prediction back
    # and draws the generator at the growth sizes alone.
    assert cli.main([a for a in argv if a != "--check-only"]) == 0
    assert drawn == [(n, False) for n in cli.GENERATOR_SIZES]
    grown = json.loads(out.read_text())
    assert grown["spec"] == found["spec"]
    assert grown["generator_check"] == found["generator_check"]
    assert "vector_growth" in grown
    assert cli.points_path(str(out)).exists()
    assert len(cli.measured_path(str(out)).read_text().splitlines()) == len(lines)
    # Lists of another size give other records: a rerun under them measures again, and the
    # points the full run measured under the old size are not left for `growth` to read.
    drawn.clear()
    monkeypatch.setattr(rig.settings, "content_list_rows", 40)
    assert cli.main(argv) == 0
    assert drawn[-1] == (1500, True)
    assert len(cli.measured_path(str(out)).read_text().splitlines()) == len(lines) + len(drawn)
    assert not cli.points_path(str(out)).exists()


def test_the_rig_fits_real_and_generated_vectors(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "REAL_SIZES", (100, 200, 400, 1000))
    monkeypatch.setattr(cli, "HELD_OUT", 1500)
    monkeypatch.setattr(cli, "GENERATOR_SIZES", (200, 600, 2000))
    monkeypatch.setattr(cli.fits, "RESAMPLES", 50)
    _small_grid(monkeypatch)
    spec = corpus.Spec(seed=9, dims=24, topics=32)
    real = np.concatenate([corpus.document_vectors(spec, d) for d in range(250)])[:1600]
    vectors, queries = tmp_path / "v.npy", tmp_path / "q.npy"
    np.save(vectors, real)
    np.save(queries, np.asarray([q.vector for q in corpus.queries(spec, 8)]))
    model = tmp_path / "model.json"
    model.write_text(json.dumps({"ingest_docs_per_s": 0.0001}))
    out = tmp_path / "rig.json"

    assert (
        cli.main(
            ["rig", "--vectors", str(vectors), "--real-queries", str(queries), "--queries", "8",
             "--model", str(model), "--out", str(out)]
        )
        == 0
    )  # fmt: skip

    found = json.loads(out.read_text())
    assert found["spec"]["dims"] == 24
    [calibrated, *figures] = found["generator_check"]
    assert calibrated["name"] == "calibrated below the held-out size"
    assert calibrated["detail"] == "calibrated on [100, 200, 400, 1000]; held out 1500"
    assert [f["name"] for f in figures] == list(cli.fits.GENERATOR_FIGURES)
    growth = found["vector_growth"]
    assert sorted(growth) == ["across_shards", "drift", "fit", "fit at recall 0.9"]
    assert sorted(growth["across_shards"]) == ["interval", "lone", "recall"]
    assert sorted(growth["drift"]) == ["after_30_days", "fresh"]
    # The gate reads both figures, and the parts from the run's layout.
    checks = {c.name: c for c in gates.vector_growth(found, gates.Model()).checks}
    assert checks["recall across shards"].detail != "not measured"
    assert checks["recall after 30 days"].detail != "not measured"
    assert checks["parts a partition"].detail == "not measured"
    # Without a model the drift, which inserts at its reference rate, is left out.
    argv = ["rig", "--vectors", str(vectors), "--real-queries", str(queries), "--queries", "8"]
    assert cli.main([*argv, "--out", str(out)]) == 0
    assert "drift" not in json.loads(out.read_text())["vector_growth"]
    fit = growth["fit"]
    assert fit["figure"] == "rows for recall 0.95"
    assert growth["fit at recall 0.9"]["figure"] == "rows for recall 0.9"
    sources = {p[0] for p in fit["points"]}
    passed = all(c["verdict"] == "pass" for c in found["generator_check"])
    assert sources == ({"real", "generator"} if passed else {"real"})
    assert sorted(p[1] for p in fit["points"] if p[0] == "real") == [100, 200, 400, 1000, 1500]


def test_the_rig_draws_each_generator_size_once_and_its_codes_only_where_predicted(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "GENERATOR_SIZES", (300, 600, 3000))
    monkeypatch.setattr(cli.fits, "RESAMPLES", 20)
    drawn: list[tuple[int, bool]] = []
    real = cli._generator_records

    def records(spec: corpus.Spec, n: int, count: int, seed: int, *, codes: bool = True):
        drawn.append((n, codes))
        return real(spec, n, count, seed, codes=codes)

    monkeypatch.setattr(cli, "_generator_records", records)
    monkeypatch.setattr(cli.corpus.Spec, "dims", 16)

    assert cli.main(["rig", "--queries", "6", "--out", str(tmp_path / "rig.json")]) == 0

    # With no real vectors nothing is predicted: no code records, and no check.
    assert drawn == [(300, False), (600, False), (3000, False)]
    found = json.loads((tmp_path / "rig.json").read_text())
    assert found["generator_check"] == []
    assert found["vector_growth"]["fit"]["proven"] is False


def test_the_rig_needs_the_real_queries_with_the_real_vectors(tmp_path) -> None:
    with pytest.raises(SystemExit, match="go together"):
        cli.main(["rig", "--vectors", str(tmp_path / "v.npy"), "--out", str(tmp_path / "o")])
    with pytest.raises(SystemExit, match="--real-documents goes with --vectors"):
        cli.main(["rig", "--real-documents", str(tmp_path / "d.npy"), "--out", str(tmp_path / "o")])
    with pytest.raises(SystemExit, match="--check-only checks the generator against --vectors"):
        cli.main(["rig", "--check-only", "--out", str(tmp_path / "o")])


def test_the_rigs_generated_vectors_are_the_corpuss() -> None:
    spec = corpus.Spec(seed=2, dims=12, topics=4, words=3)

    values, scales, documents = cli._generated(spec, 30)

    docs = list(corpus.documents(spec, 0, 10))
    rows = np.concatenate([d.vectors for d in docs])[:30]
    want_values, want_scales = corpus.int8_rows(rows)
    assert np.array_equal(values, want_values)
    assert np.array_equal(scales, want_scales)
    want_documents = [d.index for d in docs for _ in d.vectors][:30]
    assert documents.tolist() == want_documents


def test_the_rig_writes_the_generators_filtered_check_with_the_real_documents(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "REAL_SIZES", (500, 1000, 2000, 4000))
    monkeypatch.setattr(cli, "HELD_OUT", 8000)
    monkeypatch.setattr(cli, "GENERATOR_SIZES", (1000, 3000, 10_000))
    monkeypatch.setattr(cli.fits, "RESAMPLES", 50)
    _small_grid(monkeypatch)
    spec = corpus.Spec(seed=9, dims=24, topics=32)
    real, _, documents = cli._generated(spec, 8000)
    paths = {name: tmp_path / f"{name}.npy" for name in ("v", "q", "d")}
    np.save(paths["v"], real.astype(np.float32))
    np.save(paths["q"], np.asarray([q.vector for q in corpus.queries(spec, 8)]))
    # A real corpus keys its documents by any id, a string here.
    np.save(paths["d"], np.asarray([f"doc/{d:x}" for d in documents]))
    out = tmp_path / "rig.json"
    argv = [
        *("rig", "--vectors", str(paths["v"]), "--real-queries", str(paths["q"])),
        *("--queries", "8", "--real-documents", str(paths["d"]), "--out", str(out)),
    ]

    assert cli.main(argv) == 0

    found = json.loads(out.read_text())
    assert [c["name"] for c in found["filtered_check"]] == list(fits.FILTERED_FIGURES)
    assert all(c["detail"].startswith("predicted ") for c in found["filtered_check"])
    # The generator's points carry the spec `growth` ties them to; the real ones none.
    points = cli.load_points(tmp_path / "rig.npz")
    assert {p.source for p, _ in points} == {fits.REAL, fits.GENERATOR}
    for p, m in points:
        assert m.get("spec") == (found["spec"] if p.source == fits.GENERATOR else None)
    # The check alone stops after the filtered check.
    alone = tmp_path / "check.json"
    assert cli.main([*argv[:-2], "--check-only", "--out", str(alone)]) == 0
    checked = json.loads(alone.read_text())
    kept = ("spec", "generator_check", "real_figures", "filtered_check")
    assert checked == {k: found[k] for k in kept}
    assert not cli.points_path(str(alone)).exists()


@pytest.mark.parametrize(
    ("rows", "documents", "why"),
    [
        (8, 9, "8 rows and 9 documents"),
        # A held-out slice of a longer file would split the documents the check deals.
        (10, 10, "the held-out vectors whole: 8 rows, not 10"),
    ],
)
def test_the_rig_checks_the_real_documents_before_it_measures(
    tmp_path, monkeypatch, rows, documents, why
) -> None:
    def no_records(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the rig measured before it checked its inputs")

    monkeypatch.setattr(cli, "HELD_OUT", 8)
    monkeypatch.setattr(cli, "_records", no_records)
    paths = {name: tmp_path / f"{name}.npy" for name in ("v", "q", "d")}
    np.save(paths["v"], np.ones((rows, 4), dtype=np.float32))
    np.save(paths["q"], np.ones((2, 4), dtype=np.float32))
    np.save(paths["d"], np.arange(documents))
    argv = ["rig", "--out", str(tmp_path / "o")]
    for flag, name in (("--vectors", "v"), ("--real-queries", "q"), ("--real-documents", "d")):
        argv += [flag, str(paths[name])]

    with pytest.raises(SystemExit, match=why):
        cli.main(argv)


def _filtered_inputs(spec: corpus.Spec, n: int) -> tuple[Any, np.ndarray]:
    values, scales, documents = cli._generated(spec, n)
    return (values, scales, documents), np.asarray([q.vector for q in corpus.queries(spec, 40)])


def test_the_filtered_check_passes_the_real_corpus_and_fails_one_unlike_it(monkeypatch) -> None:
    monkeypatch.setattr(cli.fits, "RESAMPLES", 50)
    spec = corpus.Spec(seed=3, dims=24, topics=64)
    real, queries = _filtered_inputs(spec, 6000)

    # A generator at the real corpus's own spec predicts its filtered rows exactly.
    same = cli.filtered_check(spec, real, queries, seed=0)
    assert [(c.name, c.verdict) for c in same] == [(n, "pass") for n in fits.FILTERED_FIGURES]

    # One whose topics scatter far wider spreads a reader's top 10 over more lists.
    wide = corpus.Spec(seed=3, dims=24, topics=4096, doc_spread=1.5, chunk_spread=1.5)
    other = cli.filtered_check(wide, real, queries, seed=0)
    assert [c.name for c in other if c.verdict == "fail"] == list(fits.FILTERED_FIGURES)


def test_grants_read_their_share_of_each_classs_namespaces() -> None:
    spec = corpus.Spec(seed=4, dims=8, topics=16, words=2)
    total = 40_000
    layout = corpus.Layout(total, wide_every=4000)
    counts = [len(corpus.document_vectors(spec, d)) for d in range(total)]

    grants = run.draw_grants(layout, counts, seed=1)

    for cls, namespaces in run.SCOPES.items():
        inside = sum(n for d, n in enumerate(counts) if load.namespace_of(d) in namespaces)
        assert grants[cls][1.0] is None
        for share in gates.SHARES[1:]:
            groups = set(grants[cls][share])
            # Every reader reads the namespace-wide documents beside its groups'.
            held = sum(
                n
                for d, n in enumerate(counts)
                if load.namespace_of(d) in namespaces
                and (layout.group_of(d) is None or layout.group_of(d) in groups)
            )
            assert abs(held - share * inside) <= corpus.SHARE_TOLERANCE * share * inside
    names = [c.name for c in run.cases(grants)]
    assert len(names) == len(run.SCOPES) * len(gates.SHARES)
    assert "org@0.001" in names


def test_the_truths_chunks_are_the_loaders() -> None:
    spec = corpus.Spec(seed=4, dims=8, topics=16, words=2)
    layout = corpus.Layout(40, wide_every=7)

    entries = {n: SimpleNamespace(ns_id=100 + i) for i, n in enumerate(load.NAMESPACES)}

    chunks = [c for batch in run.chunks(spec, layout, 40, entries) for c in batch]

    docs = list(corpus.documents(spec, 0, 40))
    assert [c.id for c in chunks] == [
        load.chunk_id(d.index, i) for d in docs for i in range(len(d.texts))
    ]
    assert [c.key for c in chunks] == [
        (entries[load.namespace_of(d.index)].ns_id, doc_address(d.uri), 0, i)
        for d in docs
        for i in range(len(d.texts))
    ]
    assert all(c.namespace == load.namespace_of(c.id // load.CHUNK_IDS) for c in chunks)
    assert all(c.group == layout.group_of(c.id // load.CHUNK_IDS) for c in chunks)
    # The namespace-wide documents' chunks, alone, are what the statistics pass draws.
    wide = [c for c in chunks if c.group is None]
    assert wide
    alone = [c for batch in run.wide_chunks(spec, layout, 40, entries) for c in batch]
    assert [c.id for c in alone] == [c.id for c in wide]


def _searched(page: list[int], ms: float, n: int) -> load.Searched:
    return load.Searched(page, ms, 0, load.Reads(n, 10 * n, 4 * n, 6 * n, 0.1 * n, n))


async def test_a_search_cell_times_early_and_complete_pages_in_passes_of_their_own(
    monkeypatch,
) -> None:
    pages = iter(
        [
            # The early pass: query 0's page differs from its complete one.
            _searched(list(range(9, -1, -1)), 30.0, 1),
            _searched([1, 2], 40.0, 1),
            # The complete pass: query 1 short, with no coverage note.
            _searched(list(range(10)), 100.0, 2),
            _searched([1, 2], 200.0, 4),
        ]
    )
    calls: list[tuple[str, bool, load.Cache | None]] = []

    async def measured(search: Any, servers: Any, cache: load.Cache) -> load.Searched:
        calls.append(search.what + (cache,))
        return next(pages)

    def search_of(namespaces, text, groups, *, whole_org, early):
        async def search() -> None:
            calls.append((text, early, None))

        search.what = (text, early)
        return search

    monkeypatch.setattr(load, "measured", measured)
    monkeypatch.setattr(load, "search_of", search_of)
    monkeypatch.setattr(run, "_last_ms", lambda shape, stage: 10.0)
    queries = corpus.queries(corpus.Spec(dims=8, words=2), 2)
    truth = [list(range(10)), list(range(10))]
    a, b = (q.text for q in queries)

    row = await run.search_cell("one", 0.1, [1, 2], load.Cache.COLD, queries, truth, [])

    assert calls == [
        (a, True, load.Cache.COLD),
        (b, True, load.Cache.COLD),
        (a, False, load.Cache.COLD),
        (b, False, load.Cache.COLD),
    ]
    assert row["recall"] == pytest.approx(0.6)
    assert row["first_page_recall"] == pytest.approx(0.6)
    assert row["late_change_share"] == 0.5
    assert row["unmarked_short"] == 1
    assert (row["read_bytes"], row["fetched_bytes"], row["cached_bytes"]) == (30, 12, 18)
    assert row["gets"] == 3 and row["statements"] == 3
    assert row["p50_ms"] == pytest.approx(150.0)
    assert row["first_result_ms"] == pytest.approx(130.0)
    assert row["first_page_ms"] == pytest.approx(35.0)
    assert (row["class"], row["share"], row["cache"]) == ("one", 0.1, "cold")
    assert "complete_ms" not in row and "complete_recall" not in row
    # The row is what the gates read.
    results = {"searches": [row]}
    assert gates._rows(results, "one", 0.1, "cold") == [row]

    # A warm cell first runs every complete search once, untimed.
    pages = iter([_searched(list(range(10)), 1.0, 1)] * 4)
    calls.clear()
    await run.search_cell("one", 0.1, [1, 2], load.Cache.WARM, queries, truth, [])
    assert calls[:2] == [(a, False, None), (b, False, None)]
    assert [c[1] for c in calls[2:]] == [True, True, False, False]


async def test_the_writer_keeps_its_schedule_and_tells_each_landed_batch(monkeypatch) -> None:
    clock = [0.0]
    starts: list[tuple[float, int]] = []
    landed: list[run.BatchLanded] = []

    async def sleep(s: float) -> None:
        clock[0] += s

    async def write_batch(entry, docs, layout, group_index=None) -> load.Loaded:
        assert group_index == layout.groups  # a group no reader is granted
        assert not run._TIMED.get()  # nor is a batch's write timed
        starts.append((clock[0], docs[0].index))
        clock[0] += 3.0 if len(starts) < 3 else 7.0  # then longer than the schedule's step
        if len(starts) == 5:
            raise RuntimeError("the shard went away")
        return load.Loaded(documents=len(docs) - 1)

    monkeypatch.setattr(run.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(run.asyncio, "sleep", sleep)
    monkeypatch.setattr(load, "write_batch", write_batch)
    spec = corpus.Spec(seed=1, dims=8, topics=4, words=2)
    job = run.Ingest(spec, corpus.Layout(100), 100, 2.0, 10, 1)

    with pytest.raises(RuntimeError, match="the shard went away"):
        await run.ingest(SimpleNamespace(), job, landed.append)

    # Batch k of 10 documents at 2 a second is due at 5k s, or starts as soon as the one
    # before it ends.
    assert [d for _, d in starts] == [100, 110, 120, 130, 140]
    assert [t for t, _ in starts] == [0.0, 5.0, 10.0, 17.0, 24.0]
    assert landed == [
        run.BatchLanded(0, 0.0, 9),
        run.BatchLanded(1, 5.0, 9),
        run.BatchLanded(2, 10.0, 9),
        run.BatchLanded(3, 17.0, 9),
    ]


async def test_a_timed_pair_adds_one_document_then_writes_it_again_both_timed(
    monkeypatch,
) -> None:
    writes: list[tuple[list[corpus.Document], bool, bool]] = []

    async def write_batch(entry, docs, layout, group_index=None, *, upserts=False) -> load.Loaded:
        assert group_index == layout.groups  # the batches' group
        writes.append((docs, upserts, run._TIMED.get()))
        return load.Loaded(documents=len(docs))

    monkeypatch.setattr(load, "write_batch", write_batch)
    spec = corpus.Spec(seed=1, dims=8, topics=4, words=2)
    job = run.Ingest(spec, corpus.Layout(100), 100, 2.0, 10, 1)

    await run.timed_pair(SimpleNamespace(), job, 3)

    # Pair 3's document, past the batches', written alone, then alone again over its head
    # with the next document's content; both timed, and nothing after them.
    first = 100 + run.TIMED_PAST + 6
    assert [([d.index for d in docs], upserts, timed) for docs, upserts, timed in writes] == [
        ([first], False, True),
        ([first], True, True),
    ]
    assert writes[0][0][0].texts == corpus.document(spec, first).texts
    assert writes[1][0][0].texts == corpus.document(spec, first + 1).texts
    assert not run._TIMED.get()


async def test_a_timed_pair_whose_add_is_refused_sends_no_upsert(monkeypatch) -> None:
    writes: list[tuple[list[corpus.Document], bool, bool]] = []

    async def write_batch(entry, docs, layout, group_index=None, *, upserts=False) -> load.Loaded:
        writes.append((docs, upserts, run._TIMED.get()))
        return load.Loaded(refused=len(docs))

    monkeypatch.setattr(load, "write_batch", write_batch)
    spec = corpus.Spec(seed=1, dims=8, topics=4, words=2)
    job = run.Ingest(spec, corpus.Layout(100), 100, 2.0, 10, 1)

    await run.timed_pair(SimpleNamespace(), job, 0)

    # The upsert reads the add's head, and none landed.
    first = 100 + run.TIMED_PAST
    assert [([d.index for d in docs], upserts, timed) for docs, upserts, timed in writes] == [
        ([first], False, True),
    ]
    assert not run._TIMED.get()


async def test_the_writer_draws_its_documents_off_the_loop(monkeypatch) -> None:
    drawn_on: list[int] = []
    documents = corpus.documents

    def recorded(spec: corpus.Spec, start: int, count: int) -> Iterator[corpus.Document]:
        for d in documents(spec, start, count):
            drawn_on.append(threading.get_ident())
            yield d

    async def write_batch(entry, docs, layout, group_index=None, *, upserts=False) -> load.Loaded:
        if len(docs) > 1:
            raise RuntimeError("one batch is enough")
        return load.Loaded(documents=len(docs))

    monkeypatch.setattr(corpus, "documents", recorded)
    monkeypatch.setattr(load, "write_batch", write_batch)
    spec = corpus.Spec(seed=1, dims=8, topics=4, words=2)
    job = run.Ingest(spec, corpus.Layout(100), 100, 2.0, 10, 1)

    await run.timed_pair(SimpleNamespace(), job, 0)
    with pytest.raises(RuntimeError, match="one batch is enough"):
        await run.ingest(SimpleNamespace(), job, lambda _: None)

    # The writer's loop times its writes (`timed_chain`): a pair's two documents and a
    # batch's ten are drawn in threads.
    assert len(drawn_on) == 12
    assert threading.get_ident() not in drawn_on


async def test_the_timed_pairs_keep_their_schedule(monkeypatch) -> None:
    clock = [0.0]
    starts: list[tuple[float, int]] = []

    async def sleep(s: float) -> None:
        clock[0] += s

    async def timed_pair(entry, job, j: int) -> None:
        starts.append((clock[0], j))
        clock[0] += 3.0 if j == 1 else 0.5  # the second longer than the schedule's step
        if j == 3:
            raise RuntimeError("the shard went away")

    monkeypatch.setattr(run.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(run.asyncio, "sleep", sleep)
    monkeypatch.setattr(run, "timed_pair", timed_pair)
    monkeypatch.setattr(run, "TIMED_IN_FLIGHT", 1)
    job = run.Ingest(corpus.Spec(seed=1, dims=8), corpus.Layout(100), 100, 2.0, 10, 1)

    with pytest.raises(RuntimeError, match="the shard went away"):
        await run.timed_writes(SimpleNamespace(), job)

    # Pair j is due at j * TIMED_EVERY_S, or starts once a slot frees.
    assert run.TIMED_EVERY_S == 2.0
    assert starts == [(0.0, 0), (2.0, 1), (5.0, 2), (6.0, 3)]


def _entries(*over: Any) -> list[Any]:
    return [SimpleNamespace(over=o) for o in over]


@pytest.fixture
def steps(monkeypatch) -> list[float]:
    """The content writer's steps as fakes that each take their ms on a clock of the test's,
    and a batch that runs them in the writer's order: the clock."""
    clock = [0.0]
    monkeypatch.setattr(run.time, "monotonic", lambda: clock[0])

    def step(ms: float) -> Any:
        async def call(*args: Any, **kwargs: Any) -> None:
            clock[0] += ms / 1000

        return call

    for name, ms in zip(run.STEP_CALLS.values(), (5, 20, 30, 40, 10, 5), strict=True):
        monkeypatch.setattr(run.cw, name, step(ms))

    async def batch(b: Any, entries: list[Any]) -> list[Any]:
        if not entries:
            raise RuntimeError("no entries")
        clock[0] += 0.1 if any(e.over for e in entries) else 0.002  # an upsert's build
        for name in run.STEP_CALLS.values():
            await getattr(run.cw, name)()
        return [None] * len(entries)

    monkeypatch.setattr(run.cw, "run", batch)
    return clock


@contextlib.contextmanager
def _timed() -> Iterator[None]:
    """A timed write's task, as `timed_pair` marks it."""
    token = run._TIMED.set(True)
    try:
        yield
    finally:
        run._TIMED.reset(token)


def test_each_writer_step_is_timed_around_a_function_the_content_writer_has() -> None:
    assert tuple(run.STEP_CALLS) == gates.WRITE_STEPS
    for name in run.STEP_CALLS.values():
        assert inspect.iscoroutinefunction(getattr(cw, name)), name
    assert inspect.iscoroutinefunction(cw.run)


async def test_the_writer_times_each_timed_write_and_its_steps_as_the_chain_gate_reads(
    steps,
) -> None:
    told: list[run.Told] = []

    with run.timed_chain(told.append):
        # A batch's write is not timed.
        await run.cw.run(None, _entries(None))
        with _timed():
            for over in (None, None, Read(4, 9)):
                await run.cw.run(None, _entries(over))
            # A step outside a write is not timed, and a write that raises is not told.
            await run.cw._heads()
            with pytest.raises(RuntimeError, match="no entries"):
                await run.cw.run(None, [])
    # Once out, nothing is timed.
    with _timed():
        await run.cw.run(None, _entries(None))
    assert len(told) == 3

    assert [t.kind for t in told] == ["add", "add", "upsert"]
    assert [t.ms for t in told] == pytest.approx([112.0, 112.0, 210.0])
    assert [s.step for s in told[0].steps] == list(gates.WRITE_STEPS)
    assert [s.ms for s in told[0].steps] == pytest.approx([5, 20, 30, 40, 10, 5])
    assert [s.start_ms for s in told[2].steps] == pytest.approx([100, 105, 125, 155, 195, 205])
    section = run.chain_section(told)
    assert section is not None
    assert [s["step"] for s in section["steps"]] == list(gates.WRITE_STEPS)
    assert section["steps"][3] == {
        "step": "rows",
        "p50_ms": pytest.approx(40),
        "p99_ms": pytest.approx(40),
    }
    assert section["count"] == 3
    assert section["p50_ms"] == pytest.approx(112.0)
    assert section["kinds"]["add"] == {"p99_ms": pytest.approx(112.0), "count": 2}
    assert section["kinds"]["upsert"] == {"p99_ms": pytest.approx(210.0), "count": 1}
    line = gates.write_chain({"write_chain": section}, gates.Model())
    assert line.verdict == "pass", line.checks
    assert run.chain_section([]) is None


async def test_a_timed_write_whose_every_entry_is_refused_is_not_told(steps, monkeypatch) -> None:
    async def batch(b: Any, entries: list[Any]) -> list[Any]:
        # Refused after the heads read and the keys, with nothing committed, as a quota
        # refuses a lone add.
        await run.cw._heads()
        await run.cw._keys()
        return [Refusal.QUOTA_DOCUMENTS if e.refused else None for e in entries]

    monkeypatch.setattr(run.cw, "run", batch)
    told: list[run.Told] = []

    with run.timed_chain(told.append), _timed():
        assert await run.cw.run(None, [SimpleNamespace(over=None, refused=True)]) == [
            Refusal.QUOTA_DOCUMENTS
        ]
        # A batch with an entry written is told. It is an upsert, so the kind below
        # shows which of the two batches was told.
        entries = [SimpleNamespace(over=Read(4, 9), refused=r) for r in (True, False)]
        assert await run.cw.run(None, entries) == [Refusal.QUOTA_DOCUMENTS, None]

    [timed] = told
    assert timed.kind == "upsert"
    assert timed.ms == pytest.approx(25.0)
    assert [s.step for s in timed.steps] == ["heads read", "keys and holds"]


async def test_the_chains_steps_are_ordered_as_they_ran(steps, monkeypatch) -> None:
    async def batch(b: Any, entries: list[Any]) -> list[Any]:
        # The heads read twice, as a close of an unclosed batch reads them before the
        # batch's own read, and the log after the heads.
        await run.cw._heads()
        for name in ("_heads", "_keys", "_send_before_heads", "_insert_heads", "_write_log"):
            await getattr(run.cw, name)()
        return [None] * len(entries)

    monkeypatch.setattr(run.cw, "run", batch)
    told: list[run.Told] = []

    with run.timed_chain(told.append), _timed():
        await run.cw.run(None, _entries(None))

    [timed] = told
    assert [s.step for s in timed.steps] == [
        "heads read",
        "keys and holds",
        "rows",
        "heads",
        "batch log",
    ]
    assert timed.steps[0] == run.StepTimed("heads read", pytest.approx(0.0), pytest.approx(10.0))
    section = run.chain_section(told)
    checks = {c.name: c for c in gates.write_chain({"write_chain": section}, gates.Model()).checks}
    assert checks["the log first"].verdict == "fail"
    assert checks["step lease re-check"].detail == "not timed"


def test_get_documents_are_ones_the_reader_reads_in_the_first_namespace() -> None:
    layout = corpus.Layout(2000, fixed_groups=16, wide_every=50)
    first = run.SCOPES["one"][0]

    docs = run.get_documents(layout, [1, 2], 30, seed=3)

    assert len(set(docs)) == 30
    for d in docs:
        assert load.namespace_of(d) == first
        assert layout.group_of(d) in (None, 1, 2)
    assert run.get_documents(layout, [1, 2], 30, seed=3) == docs
    readable = [
        d for d in range(2000) if load.namespace_of(d) == first and layout.group_of(d) in (None, 1)
    ]
    assert any(layout.group_of(d) is None for d in readable)
    assert sorted(run.get_documents(layout, [1], 10**6, seed=3)) == readable


async def test_each_reader_gets_its_documents_warm_then_timed(monkeypatch) -> None:
    clock = [0.0]
    calls: list[tuple[str, str, frozenset[bytes]]] = []

    async def get(org: str, namespace: str, source_uri: str, principals: frozenset[bytes]):
        assert org == load.ORG
        # A document's first get is slow, a warm one 10 ms.
        clock[0] += 1.0 if (namespace, source_uri, principals) not in calls else 0.010
        calls.append((namespace, source_uri, principals))
        return SimpleNamespace(document=None if source_uri.endswith("/missing") else object())

    monkeypatch.setattr(run.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(run.shard_reads, "get", get)
    monkeypatch.setattr(run, "GETS", 5)
    layout = corpus.Layout(400, fixed_groups=8, wide_every=10)
    grants = {1.0: None, 0.3: [0, 1, 2], 0.01: [3]}

    rows = await run.timed_gets(layout, grants, seed=0)

    assert rows == [
        {"share": share, "p50_ms": pytest.approx(10.0), "p99_ms": pytest.approx(10.0), "count": 5}
        for share in gates.GET_SHARES
    ]
    assert len(calls) == 20
    for share, part in zip(gates.GET_SHARES, (calls[:10], calls[10:]), strict=True):
        assert part[:5] == part[5:]  # the warm-up pass, then the timed one
        groups = range(8) if grants[share] is None else grants[share]
        assert {c[0] for c in part} == {run.SCOPES["one"][0]}
        assert {c[2] for c in part} == {load.reader(groups)}
        uris = [c[1] for c in part[:5]]
        assert uris == [corpus.uri_of(d) for d in run.get_documents(layout, groups, 5, 0)]
    assert gates.get({"get": rows}, gates.Model()).verdict == "pass"

    # A get that finds nothing the reader reads stops the run.
    monkeypatch.setattr(run.corpus, "uri_of", lambda d: "ladder://doc/missing")
    with pytest.raises(SystemExit, match="found nothing"):
        await run.timed_gets(layout, grants, seed=0)


def test_the_writer_reaches_its_rate_only_while_its_batches_keep_their_schedule() -> None:
    on_time = {k: run.BatchLanded(k, 5.0 * k, 10) for k in range(4)}

    # A batch lands its writer's batch timers after it starts: no matter, it kept its slot.
    assert run.reached_rate(on_time, 10, 2.0) == 2.0
    # A late batch stretches the time; a refused document is not counted.
    late = {**on_time, 3: run.BatchLanded(3, 17.0, 10)}
    assert run.reached_rate(late, 10, 2.0) == pytest.approx(40 / 22)
    refused = {**on_time, 3: run.BatchLanded(3, 15.0, 9)}
    assert run.reached_rate(refused, 10, 2.0) == pytest.approx(39 / 20)
    # Only the batches landed in order from the first: one still in flight ends the count.
    gap = {0: run.BatchLanded(0, 0.0, 10), 2: run.BatchLanded(2, 10.0, 10)}
    assert run.reached_rate(gap, 10, 2.0) == 2.0
    assert run.reached_rate({1: run.BatchLanded(1, 5.0, 10)}, 10, 2.0) == 0.0


@pytest.mark.parametrize("rate", [3.0, 7.0, 12.0, 15.0, 30.0])
def test_a_writer_on_schedule_reaches_its_rate_exactly(rate: float) -> None:
    # Due times as `ingest` computes them: dividing the documents by the end of the last
    # one's slot would round below the rate at dozens of these counts.
    on_time: dict[int, run.BatchLanded] = {}
    for k in range(300):
        on_time[k] = run.BatchLanded(k, k * 200 / rate, 200)
        assert run.reached_rate(on_time, 200, rate) == rate
    short = {0: run.BatchLanded(0, 0.0, 200), 1: run.BatchLanded(1, 200 / rate, 199)}
    assert run.reached_rate(short, 200, rate) == pytest.approx(rate * 399 / 400)
    # So the end-to-end line takes it at the reference rate.
    results = passing_results()
    results["ingest"]["docs_per_s"] = run.reached_rate(on_time, 200, rate)
    model = passing_model() | {"ingest_docs_per_s": rate}
    line = gates.end_to_end(results, gates.Model.from_json(model))
    checks = {c.name: c for c in line.checks}
    assert checks["a writer ingests throughout"].verdict == "pass"


class Events:
    def __init__(self, *told: run.Told) -> None:
        self.told = list(told)

    def get_nowait(self) -> run.Told:
        if not self.told:
            raise run.queue.Empty
        return self.told.pop(0)


class Process:
    def __init__(self, alive: bool = True, stops: bool = True) -> None:
        self.running, self.stops, self.exitcode = alive, stops, None
        self.calls: list[str] = []

    def is_alive(self) -> bool:
        return self.running

    def join(self, timeout: float | None = None) -> None:
        self.calls.append(f"join {timeout}")
        if self.stops:
            self.running = False

    def kill(self) -> None:
        self.calls.append("kill")
        self.running, self.stops = False, True


def _writer(process: Process, *told: run.Told) -> run.Writer:
    return run.Writer(process, Events(*told), SimpleNamespace(set=lambda: None), 2.0, 10)


def test_the_writer_process_is_alive_until_it_tells_an_error_or_exits() -> None:
    told = [run.BatchLanded(0, 0.0, 10), run.BatchLanded(1, 5.0, 10)]
    timed = run.ChainTimed("add", 50.0, (run.StepTimed("heads read", 0.0, 5.0),))
    assert pickle.loads(pickle.dumps(timed)) == timed  # as the writer's queue sends it
    writer = _writer(Process(), told[0], timed, told[1])
    assert writer.write_chain() is None

    writer.poll()
    assert writer.alive
    assert writer.landed == {0: told[0], 1: told[1]}
    assert writer.summary() == {"documents": 20, "batches": 2, "docs_per_s": 2.0, "error": ""}
    assert writer.chains == [timed]
    assert writer.write_chain() == run.chain_section([timed])
    writer.events.told.append(run.WriterFailed("RuntimeError: the shard went away"))
    # What it told is read only at a poll.
    assert writer.alive
    writer.poll()
    assert not writer.alive
    assert writer.summary()["error"] == "RuntimeError: the shard went away"

    gone = _writer(Process(alive=False))
    gone.process.exitcode = -9
    assert not gone.alive
    assert gone.summary()["error"] == "the writer process exited with code -9"


def test_a_writer_process_is_asked_to_stop_and_killed_only_when_it_does_not() -> None:
    stopped: list[bool] = []
    writer = _writer(Process())
    writer.stop = SimpleNamespace(set=lambda: stopped.append(True))

    writer.close()

    assert stopped == [True]
    assert writer.process.calls == [f"join {run.STOP_WAIT_S}"]
    stuck = _writer(Process(stops=False))
    stuck.close()
    assert stuck.process.calls == [f"join {run.STOP_WAIT_S}", "kill", "join None"]


@pytest.fixture
def stack(monkeypatch) -> list[str]:
    """The writer process's stores as fakes: what it opened, entered and closed."""
    seen: list[str] = []

    class Cell:
        async def connect(self) -> None:
            seen.append("connect")

        async def disconnect(self) -> None:
            seen.append("disconnect")

    async def opened(name: str) -> None:
        seen.append(name)

    @contextlib.asynccontextmanager
    async def writing():
        seen.append("writing")
        try:
            yield
        finally:
            seen.append("let go")

    async def resolve(org: str, namespaces: list[str]) -> Any:
        assert (org, namespaces) == (load.ORG, [run.INGEST])
        return SimpleNamespace(placed={run.INGEST: SimpleNamespace(namespace=run.INGEST)})

    monkeypatch.setattr(run.pg, "open_pool", lambda: opened("pool"))
    monkeypatch.setattr(run.pg, "close_pool", lambda: opened("pool closed"))
    monkeypatch.setattr(run.ch, "get_client", Cell)
    monkeypatch.setattr(run.ch, "disconnect_content_shard_clients", lambda: opened("shards closed"))
    monkeypatch.setattr(load, "writing", writing)
    monkeypatch.setattr(run.content_directory, "resolve", resolve)
    monkeypatch.setattr(run, "STOP_POLL_S", 0.01)
    return seen


async def test_the_writer_process_writes_until_stopped_then_lets_go(stack, monkeypatch) -> None:
    told: list[run.Told] = []
    timed: list[bool] = []

    async def write_batch(entry, docs, layout, group_index=None, *, upserts=False) -> load.Loaded:
        assert entry.namespace == run.INGEST
        if run._TIMED.get():
            timed.append(upserts)
        return load.Loaded(documents=len(docs))

    monkeypatch.setattr(load, "write_batch", write_batch)
    job = run.Ingest(
        corpus.Spec(seed=1, dims=8, topics=4, words=2), corpus.Layout(10), 10, 1e3, 2, 1
    )

    await run.write_until(job, told.append, lambda: bool(told) and len(timed) >= 2)

    assert told and all(isinstance(t, run.BatchLanded) and t.documents == 2 for t in told)
    # Beside the batches, a timed add, then a timed upsert.
    assert timed[:2] == [False, True]
    assert stack == [
        "pool",
        "connect",
        "writing",
        "let go",
        "shards closed",
        "disconnect",
        "pool closed",
    ]


@pytest.mark.parametrize("timed_fails", [False, True])
async def test_the_writer_process_tells_the_error_that_stopped_it(
    stack, monkeypatch, timed_fails: bool
) -> None:
    told: list[run.Told] = []

    async def write_batch(entry, docs, layout, group_index=None, *, upserts=False) -> load.Loaded:
        if run._TIMED.get() is timed_fails:
            raise RuntimeError("the shard went away")
        await asyncio.Event().wait()  # the other writes never end, and are cancelled
        return load.Loaded(documents=len(docs))

    monkeypatch.setattr(load, "write_batch", write_batch)
    job = run.Ingest(
        corpus.Spec(seed=1, dims=8, topics=4, words=2), corpus.Layout(10), 10, 1e3, 2, 1
    )

    await run.write_until(job, told.append, lambda: False)

    assert told == [run.WriterFailed("RuntimeError: the shard went away")]
    assert stack[-4:] == ["let go", "shards closed", "disconnect", "pool closed"]


def test_the_writer_process_stops_when_asked_or_when_its_run_is_gone(monkeypatch) -> None:
    seen: list[bool] = []
    flags = {"stop": False, "parent": True}

    async def write_until(job: Any, tell: Any, stopped: Any) -> None:
        seen.append(stopped())

    parent = SimpleNamespace(is_alive=lambda: flags["parent"])
    monkeypatch.setattr(run.multiprocessing, "parent_process", lambda: parent)
    monkeypatch.setattr(run, "write_until", write_until)
    stop = SimpleNamespace(is_set=lambda: flags["stop"])

    job = run.Ingest(corpus.Spec(seed=1, dims=8), corpus.Layout(10), 10, 2.0, 10, 1)
    for asked, alive in ((False, True), (True, True), (False, False)):
        flags.update(stop=asked, parent=alive)
        run._writer_main(job, SimpleNamespace(put=None), stop)

    assert seen == [False, True, True]


def test_the_writer_process_is_spawned_with_a_job_it_can_take(monkeypatch) -> None:
    made: list[dict[str, Any]] = []

    class Context:
        Queue = Event = staticmethod(lambda: "made")

        def Process(self, **kwargs: Any) -> Any:
            made.append(kwargs)
            return SimpleNamespace(start=lambda: None)

    monkeypatch.setattr(
        run.multiprocessing, "get_context", lambda how: Context() if how == "spawn" else None
    )
    job = run.Ingest(corpus.Spec(seed=1, dims=8), corpus.Layout(10), 10, 2.0, 10, 1)

    writer = run.start_writer(job)

    [kwargs] = made
    assert kwargs["target"] is run._writer_main and kwargs["daemon"]
    # A spawned process gets its job pickled.
    assert pickle.loads(pickle.dumps(kwargs["args"][0])) == job
    assert (writer.rate, writer.batch) == (2.0, 10)


def test_a_rigs_output_gives_its_spec_and_section_whatever_its_check_and_refuses_none(
    tmp_path,
) -> None:
    path = tmp_path / "rig.json"
    path.write_text(json.dumps({"spec": {"seed": 2, "topics": 1024}, "generator_check": FAILED}))

    spec, section = run.rig_generator(str(path))

    assert spec == corpus.Spec(seed=2, topics=1024)
    assert section == {
        "spec": asdict(spec),
        "generator_check": FAILED,
        "filtered_check": [],
        "load": True,
    }
    path.write_text(json.dumps({"spec": {}, "generator_check": PASSED}))
    with pytest.raises(ValueError, match="names no generator spec"):
        run.rig_generator(str(path))


class Client:
    def __init__(self, server: str) -> None:
        self.server = server

    async def query_all(self, sql: str) -> list[dict[str, str]]:
        assert "serverUUID()" in sql
        return [{"id": self.server}]


async def test_a_searchs_reads_are_summed_on_every_server_once(monkeypatch) -> None:
    clients = {"search": Client("a"), "writer": Client("a")}

    async def search_client(shard: int) -> Client:
        return clients["search"]

    async def writer_client(shard: int) -> Client:
        return clients["writer"]

    monkeypatch.setattr(run.content_directory, "search_client", search_client)
    monkeypatch.setattr(run.content_directory, "writer_client", writer_client)
    cell = Client("b")

    # Two endpoints of one server, as the shard's services and a cell may be.
    assert await run.reached(3, cell) == [clients["search"], cell]
    clients["writer"] = Client("c")
    assert await run.reached(3, cell) == [clients["search"], clients["writer"], cell]


# --- rung L's keyed reads, statements, layout and erasure lookup ---------------------------
KEYED_SPEC = corpus.Spec(seed=3, dims=16, topics=8, words=6)


def _statements(cache: load.Cache, *rounds: str) -> list[load.Statement]:
    ms = 10.0 if cache == load.Cache.WARM else 100.0
    return [load.Statement("r1", name, ms, 4, 0) for name in rounds]


async def test_keyed_reads_hold_each_case_and_the_timed_rounds_figures(monkeypatch) -> None:
    monkeypatch.setattr(run, "KEYED_SEARCHES", 2)
    queries = corpus.queries(KEYED_SPEC, 3)
    events: list[tuple[Any, ...]] = []

    def search_of(namespaces, text, groups, *, whole_org, early, limit=rig.TOP):
        async def search() -> Any:
            events.append(("search", tuple(namespaces), limit))
            return SimpleNamespace(hits=[SimpleNamespace(source_uri=f"{text}:{i}") for i in (1, 2)])

        return search

    ended: list[set[str]] = []

    async def end_versions(entry: Any, uris: Any) -> int:
        ended.append(set(uris))
        return len(uris)

    margins: list[float] = []

    async def keyed(search: Any, servers: Any, cache: load.Cache) -> Any:
        events.append(("keyed", str(cache)))
        await search()
        margins.append(settings.content_rescore_margin)
        sent = _statements(cache, "vectors", "heads", "segments")
        return load.Keyed(200, 12, 10, rescore_rounds=2, refill_rounds=1), sent

    monkeypatch.setattr(load, "search_of", search_of)
    monkeypatch.setattr(load, "end_versions", end_versions)
    monkeypatch.setattr(load, "keyed", keyed)

    section = await run.keyed_section(None, range(4), queries, [])

    cases = [r["case"] for r in section["searches"]]
    assert cases == ["normal"] * 6 + ["refill"] * 2 + ["worst"] * 2
    assert section["searches"][0] == {
        "case": "normal",
        "reads": 222,
        "refill_rounds": 1,
        "extra_rounds": 1,
    }
    past = rig.TOP + settings.content_page_margin
    worst = past + settings.content_refill_rounds * settings.content_refill_heads
    one, keyed_ns = ("search", tuple(run.SCOPES["one"]), rig.TOP), (run.KEYED_NAMESPACE,)
    cold, warm = ("keyed", "cold"), ("keyed", "warm")
    # The warm searches run after an untimed pass of every query, as a warm cell's do.
    assert events == [
        *[cold, one] * 3,
        *[one] * 3,
        *[warm, one] * 3,
        *[("search", keyed_ns, past), warm, ("search", keyed_ns, rig.TOP)] * 2,
        *[("search", keyed_ns, worst), warm, ("search", keyed_ns, rig.TOP)] * 2,
    ]
    # The first search's page had its documents' versions ended before each case's search.
    assert ended == [{f"{q.text}:1", f"{q.text}:2"} for q in queries[:2]] * 2
    default = settings.content_rescore_margin
    assert margins == [default] * 8 + [run.WORST_MARGIN] * 2
    # The normal searches' statements give each round that ran both cold and warm.
    assert [r["round"] for r in section["rounds"]] == ["vectors", "heads", "segments"]
    assert section["rounds"][0] == {
        "round": "vectors",
        "gets": 4.0,
        "cold_p50_ms": 100.0,
        "cold_p99_ms": 100.0,
        "warm_p50_ms": 10.0,
        "warm_p99_ms": 10.0,
    }
    judged = gates.keyed_reads({"keyed_reads": section}, gates.Model())
    assert judged.verdict == "pass" and "not measured" not in {c.detail for c in judged.checks}


async def test_the_statements_section_holds_the_most_statements_a_call_of_each_op(
    monkeypatch,
) -> None:
    tags: list[tuple[str, str]] = []
    writes: list[tuple[str, list[int]]] = []
    counts = iter(range(1, 1000))
    ingest = SimpleNamespace(namespace=run.INGEST, writer_buckets=3)

    def search_of(namespaces, text, groups, *, whole_org, early, limit=rig.TOP):
        async def search() -> None:
            tags.append(("content.search", ch.current_query_tag()))

        return search

    async def get(namespace: str, d: int, caller: Any) -> None:
        tags.append(("content.get", ch.current_query_tag()))

    async def write_batch(entry: Any, docs: Any, layout: Any, *, group_index: int) -> None:
        assert entry is ingest and group_index == layout.groups
        writes.append((ch.current_query_tag(), [d.index for d in docs]))
        if ch.current_query_tag():
            tags.append(("content.write", ch.current_query_tag()))

    async def counted(tag: str) -> int:
        return next(counts)

    monkeypatch.setattr(load, "search_of", search_of)
    monkeypatch.setattr(run, "_get", get)
    monkeypatch.setattr(load, "write_batch", write_batch)
    monkeypatch.setattr(run, "STATEMENT_CALLS", 2)
    layout = corpus.Layout(400)
    start = 10**6

    found = await run.statement_counts(
        ingest, KEYED_SPEC, layout, start, corpus.queries(KEYED_SPEC, 3), [7, 9], counted
    )

    # Each call under a tag of its own that names its op first; the most a call sent.
    assert [op for op, _ in tags] == ["content.search"] * 6 + ["content.get"] * 2 + [
        "content.write"
    ] * 2
    assert all(tag.split()[0] == op and "content-ladder:" in tag for op, tag in tags)
    assert len({tag for _, tag in tags}) == len(tags)
    assert found == {"content.search": 6, "content.get": 8, "content.write": 10}
    model = gates.Model(statements=dict.fromkeys(run.STATEMENT_OPS, 10))
    assert gates.statements({"statements": found}, model).verdict == "pass"
    # Each bucket's writer started by an untagged write first, then new documents timed.
    first = run.bucket_firsts(ingest, start)
    timed = [tag for op, tag in tags if op == "content.write"]
    assert writes == [("", first), (timed[0], [first[-1] + 1]), (timed[1], [first[-1] + 2])]


async def test_an_op_with_no_call_is_left_out_of_the_section_as_not_measured(monkeypatch) -> None:
    ingest = SimpleNamespace(namespace=run.INGEST, writer_buckets=3)

    def search_of(namespaces, text, groups, *, whole_org, early, limit=rig.TOP):
        async def search() -> None:
            pass

        return search

    async def write_batch(entry: Any, docs: Any, layout: Any, *, group_index: int) -> None:
        pass

    async def counted(tag: str) -> int:
        return 0

    monkeypatch.setattr(load, "search_of", search_of)
    monkeypatch.setattr(load, "write_batch", write_batch)
    monkeypatch.setattr(run, "STATEMENT_CALLS", 2)
    queries = corpus.queries(KEYED_SPEC, 3)

    found = await run.statement_counts(
        ingest, KEYED_SPEC, corpus.Layout(400), 10**6, queries, [], counted
    )

    # With no document to get, content.get is left out: its gate fails as not measured
    # rather than passing at zero statements.
    assert found == {"content.search": 0, "content.write": 0}
    model = gates.Model(statements=dict.fromkeys(run.STATEMENT_OPS, 10))
    judged = gates.statements({"statements": found}, model)
    assert judged.verdict == "fail"
    assert [c.name for c in judged.checks if c.detail == "not measured"] == ["content.get"]


def test_each_bucket_is_given_the_first_document_it_holds_from_a_start() -> None:
    entry = SimpleNamespace(writer_buckets=4)

    first = run.bucket_firsts(entry, 500)

    bucket_of = [content_directory.doc_bucket(doc_address(corpus.uri_of(d)), 4) for d in first]
    assert sorted(bucket_of) == [0, 1, 2, 3] and first == sorted(first) and first[0] == 500
    for d in range(500, first[-1]):
        bucket = content_directory.doc_bucket(doc_address(corpus.uri_of(d)), 4)
        assert d in first or first[bucket_of.index(bucket)] < d


async def test_the_erasure_section_plans_each_masking_delete_and_reads_what_it_read(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    ended: list[set[str]] = []

    async def end_versions(entry: Any, uris: Any) -> int:
        ended.append(set(uris))
        return len(uris)

    async def mask(c: Any, table: str, run_: int, states: Any, dropping: bool, *, cutoff) -> None:
        return None

    async def planned(c: Any, table: str, run_: int, states: Any, params: Any) -> Any:
        return load.Planned(True, 100 if table == "vectors" else 30)

    passes: list[Any] = []

    async def masking_run(shards: Any) -> Any:
        passes.append(shards)
        ch.set_query_tag(load.MASKING_TAG)
        for table in ("vectors", "chunk_terms"):
            cutoff = datetime(2026, 1, 1, tzinfo=UTC)
            await load.content_passes.mask(None, table, 9, {"deleted"}, False, cutoff=cutoff)
        return SimpleNamespace(shards=1)

    async def now_us(server: Any) -> int:
        return 42

    async def masking_deletes(server: Any, since: int) -> list[load.Deleted]:
        assert since == 42
        return [load.Deleted("vectors", 90), load.Deleted("chunk_terms", 40)]

    monkeypatch.setattr(load, "end_versions", end_versions)
    monkeypatch.setattr(load.content_passes, "mask", mask)
    monkeypatch.setattr(load, "planned", planned)
    monkeypatch.setattr(run.content_masking, "run", masking_run)
    monkeypatch.setattr(load, "server_now_us", now_us)
    monkeypatch.setattr(load, "masking_deletes", masking_deletes)
    monkeypatch.setattr(run, "MASKED_DOCUMENTS", 5)
    layout = corpus.Layout(400)

    section = await run.erasure_section(3, None, layout, ["server"], 0)

    assert passes == [[3]]
    [uris] = ended
    assert len(uris) == 5
    indices = {int(u.rsplit("/", 1)[1]) for u in uris}
    assert uris == {corpus.uri_of(d) for d in indices}
    assert {load.namespace_of(d) for d in indices} == {run.KEYED_NAMESPACE}
    assert section == {
        "deletes": [
            {"table": "vectors", "by_primary_key": True, "rows_read": 90, "rows_priced": 100},
            {"table": "chunk_terms", "by_primary_key": True, "rows_read": 40, "rows_priced": 30},
        ]
    }
    # The pass's tag stayed on its own task.
    assert ch.current_query_tag() != load.MASKING_TAG
    judged = gates.erasure_lookup({"erasure_lookup": section}, gates.Model())
    assert [c.verdict for c in judged.checks] == ["pass", "fail"]

    async def failed(shards: Any) -> Any:
        return SimpleNamespace(shards=0)

    monkeypatch.setattr(run.content_masking, "run", failed)
    with pytest.raises(SystemExit, match="the masking pass failed"):
        await run.erasure_section(3, None, layout, ["server"], 0)


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("ended", [False, True])
async def test_a_resumed_load_starts_once_the_masking_pass_took_the_ended_versions(
    resume: bool, ended: bool, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    steps: list[Any] = []
    readable = {"ns0": "entry0", "ns1": "entry1"}

    async def any_ended(shard: int, entries: Any) -> bool:
        steps.append(("ended?", shard, list(entries)))
        return ended

    async def masking_run(shards: Any) -> Any:
        steps.append(("pass", shards))
        return SimpleNamespace(shards=1)

    async def writer_client(shard: int) -> str:
        return f"shard-{shard}"

    async def now(c: Any) -> str:
        return f"{c} now"

    async def mask_postings(c: Any, shard: int, now: Any) -> int:
        steps.append(("daily step", now, ch.current_query_tag()))
        return 1

    async def loaded(*a: Any, resume: bool, **kw: Any) -> load.Loaded:
        steps.append(("load", resume))
        return load.Loaded()

    async def term_statistics(shard: int) -> None:
        return None

    async def trained(shard: int, entries: Any) -> dict[str, str]:
        return {}

    @contextlib.asynccontextmanager
    async def writing() -> Any:
        yield

    monkeypatch.setattr(load, "any_ended", any_ended)
    monkeypatch.setattr(run.content_masking, "run", masking_run)
    monkeypatch.setattr(run.content_directory, "writer_client", writer_client)
    monkeypatch.setattr(run.content_masking, "mask_postings", mask_postings)
    monkeypatch.setattr(run.content_passes, "now", now)
    monkeypatch.setattr(load, "load", loaded)
    monkeypatch.setattr(load, "term_statistics", term_statistics)
    monkeypatch.setattr(load, "trained", trained)
    monkeypatch.setattr(load, "writing", writing)
    args = SimpleNamespace(resume=resume, batch=10, in_flight=1)

    await run._loaded(args, KEYED_SPEC, 3, readable, corpus.Layout(20))

    # The pass and its daily step, under the pass's tag, run only on a resume that finds an
    # ended version, and before the load.
    daily = ("daily step", "shard-3 now", load.MASKING_TAG)
    masked = [("pass", [3]), daily] if resume and ended else []
    looked = [("ended?", 3, ["entry0", "entry1"])] if resume else []
    assert steps == [*looked, *masked, ("load", resume)]


async def test_a_masking_pass_that_fails_stops_the_resumed_run(monkeypatch) -> None:
    async def any_ended(shard: int, entries: Any) -> bool:
        return True

    async def failed(shards: Any) -> Any:
        return SimpleNamespace(shards=0)

    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    monkeypatch.setattr(load, "any_ended", any_ended)
    monkeypatch.setattr(run.content_masking, "run", failed)

    with pytest.raises(SystemExit, match="the masking pass failed"):
        await run.mask_ended(3, [])


async def test_a_refill_searchs_rounds_pass_0_once_its_pages_versions_are_ended(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "content_page_margin", 2)
    monkeypatch.setattr(settings, "content_refill_heads", 3)
    monkeypatch.setattr(settings, "content_refill_rounds", 2)
    fused = [search_tests._fused(n) for n in range(20)]
    ended: set[int] = set()

    async def check(org_id: int, batch: Any, wanted: int, *a: Any) -> dict[Any, Any]:
        return {
            f.key: content_search._Checked(1, {}, ["s"] if i < wanted else [])
            for i, f in enumerate(batch)
            if int.from_bytes(f.key[1], "big") not in ended
        }

    async def read_segments(*a: Any) -> None:
        return None

    monkeypatch.setattr(content_search, "_check", check)
    monkeypatch.setattr(content_search, "_read_segments", read_segments)
    by_ns = {vector_tests.NS: search_tests._entry("docs", vector_tests.NS, 1)}
    far = asyncio.get_running_loop().time() + 60

    async def rounds() -> int:
        found = load.Keyed()
        with load.counting(found):
            await content_search._page(
                vector_tests.ORG,
                fused,
                3,
                search_tests._scope(vector_tests.ANA),
                HeadCheck(),
                frozenset(),
                by_ns,
                {},
                content_search._Lost(),
                far,
            )
        return found.refill_rounds

    assert await rounds() == 0
    # The page of 3 and its margin of 2: the head check refuses their ended versions, and
    # one refill round of 3 heads fills the page again.
    ended.update(range(5))
    assert await rounds() == 1


@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
async def test_rung_ls_results_hold_the_layout_and_the_sections_counted_last(
    monkeypatch, resumed
) -> None:
    spec = KEYED_SPEC
    names = (*load.NAMESPACES, run.INGEST)
    entries = {n: SimpleNamespace(namespace=n, ns_id=i) for i, n in enumerate(names)}
    order: list[str] = []

    async def search_client(shard: int) -> str:
        return "search"

    async def shard_storage(client: Any, database: str) -> load.Storage:
        return load.Storage(("S3",), None)

    async def place(shard: int, named: Any) -> Any:
        return entries

    async def loaded(args: Any, spec: Any, shard: int, readable: Any, layout: Any) -> Any:
        return load.Loaded(documents=layout.documents), {n: "lists" for n in readable}

    async def parts(client: Any, ns_id: int) -> int:
        return 7 if ns_id == 2 else 3

    async def reached(shard: int, cell: Any) -> list[str]:
        return ["server"]

    async def timed_gets(layout: Any, grants: Any, seed: int) -> list[Any]:
        return []

    @contextlib.asynccontextmanager
    async def writing() -> Any:
        yield

    def section(name: str) -> Any:
        async def counted(*args: Any) -> Any:
            order.append(name)
            return {"counted": name}

        return counted

    monkeypatch.setattr(run.content_directory, "search_client", search_client)
    monkeypatch.setattr(load, "shard_storage", shard_storage)
    monkeypatch.setattr(load, "place", place)
    monkeypatch.setattr(load, "width", lambda entry: spec.dims)
    monkeypatch.setattr(run, "_loaded", loaded)
    monkeypatch.setattr(run.slices, "parts", parts)
    monkeypatch.setattr(run, "draw_grants", lambda *a: {"one": {}})
    monkeypatch.setattr(run.rig, "frequencies", lambda *a: None)
    monkeypatch.setattr(run.rig, "hybrid_truth", lambda *a: {})
    monkeypatch.setattr(run, "reached", reached)
    monkeypatch.setattr(run, "timed_gets", timed_gets)
    monkeypatch.setattr(load, "writing", writing)
    monkeypatch.setattr(run, "keyed_section", section("keyed_reads"))
    monkeypatch.setattr(run, "statement_counts", section("statements"))
    monkeypatch.setattr(run, "erasure_section", section("erasure_lookup"))
    saved: list[dict[str, Any]] = []
    held: list[bool] = []

    def save(results: dict[str, Any]) -> None:
        saved.append(results)
        held.append("statements" in results)

    args = cli.parser().parse_args(["run", "--rig", "r.json", "--out", "l.json", "--queries", "2"])
    args.documents = 50
    earlier = {"searches": [], "statements": {"counted": "statements"}} if resumed else {}

    found = await run._on_stack(args, spec, _generator_section(), 1, None, save, earlier)

    # The statements before the two sections that end versions, and the masking pass before
    # the keyed searches end theirs. A resumed run keeps the earlier run's statements from
    # its first save on: they were counted before any masking pass, which leaves a deleted
    # version's org list rows.
    last = ["erasure_lookup", "keyed_reads"]
    assert order == (last if resumed else ["statements", *last])
    assert held[0] is resumed
    for name in ("statements", "erasure_lookup", "keyed_reads"):
        assert found[name] == {"counted": name}
    # The most parts a code partition of the run's namespaces holds, read after the load,
    # and recorded whatever the merges left.
    assert found["vector_layout"] == {"parts_per_partition": 7}
    assert saved[-1] is found
    checks = {c.name: c for c in gates.vector_growth(found, gates.Model()).checks}
    assert (checks["parts a partition"].verdict, checks["parts a partition"].detail) == (
        "recorded",
        "7 after the load",
    )
