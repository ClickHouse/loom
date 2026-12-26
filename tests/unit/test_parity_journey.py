"""The parity journey before a cutover, end to end on the shared fixture with no network or
model: the baseline export reads, `loom parity run` reports coverage, recall and the
identifier decoy under read-only tokens at each query's time, `loom knowledge source
locate` gives the state of each hit the report counts missing, the judged phase writes the
human audit sample and reads people's labels back, and every report rebuilds byte for byte
from the same inputs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom import cli
from loom.parity.recording import read_id_map, read_recording

from bench import baseline_replay
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.judged_fake import Judge, serve_judged
from tests.unit.knowledge_source_cli import answer_every_call, run_source
from tests.unit.login_session import empty_home
from tests.unit.parity_fake import FIXTURES, TOKENS, ParityServer

BASE = "http://loom.example.test"
LOCATE = Path(__file__).parent / "fixtures" / "parity_journey" / "locate.json"
LINK = "https://baseline.example.test/"
MAPPED = [
    "--principal-token",
    "bot=env:BOT_TOKEN",
    "--principal-token",
    "person=env:PERSON_TOKEN",
    "--principal-token",
    "reference=env:REF_TOKEN",
    "--principal-token",
    "default=env:DEFAULT_TOKEN",
]
# Each hit the fixture's report counts missing: its cell, and the report's figure that says
# why.
MISSING = {
    "s2-c": ("bot", "semantic", "excluded"),
    "w2-c": ("bot", "all_words", "deleted_upstream"),
    "f2-c": ("bot", "filter_heavy", "unmapped"),
    "f4-c": ("person", "filter_heavy", "not_readable"),
    "m3-c": ("person", "identifier_with_meaning", "waived"),
}


def inputs(out: Path) -> list[str]:
    recording, id_map = str(FIXTURES / "recording.jsonl"), str(FIXTURES / "idmap.csv")
    return ["--recording", recording, "--map", id_map, "--k", "3", "--out", str(out)]


def parity_run(out: Path) -> int:
    return cli.main(
        ["parity", "run", *inputs(out), *MAPPED, "--identifier-gate", "--json", "--server", BASE]
    )


def judged_run(out: Path, *extra: str) -> int:
    return baseline_replay.main([*inputs(out), *MAPPED, "--server", BASE, *extra])


def report(out: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((out / "parity-report.json").read_text())
    return loaded


def why(cell: dict[str, Any]) -> set[str]:
    """The figures of a coverage cell that name why a hit is missing."""
    named = set(cell["missing"]) | {r.split("/", 1)[0] for r in cell["reasons"]}
    return named | {count for count in ("deleted_upstream", "unmapped") if cell[count]}


def test_parity_is_known_and_every_miss_explained_before_cutover(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_home(monkeypatch, tmp_path)
    monkeypatch.setattr("loom.credentials.CONFIG_FILE", tmp_path / ".loom" / "config.json")
    for var, token in TOKENS.items():
        monkeypatch.setenv(var, token)
    judge = Judge().install(monkeypatch)
    srv = ParityServer().install(monkeypatch)

    # 1. The baseline export: the recording and the id map read.
    recording = read_recording(FIXTURES / "recording.jsonl")
    id_map = read_id_map(FIXTURES / "idmap.csv")
    assert len(recording.queries) == 24 and len(id_map.entries) == 70

    # 2. `loom parity run`: the identifier gate fails on the fixture's decoy; every token is
    # checked read-only before any query, and every read asks for its query's time.
    first = tmp_path / "first"
    assert parity_run(first) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed == report(first)
    decoys = [g for g in printed["gates"] if g["gate"] == "decoys"]
    assert [g["verdict"] for g in decoys] == ["fail"]
    paths = srv.paths()
    checked = [n for n, p in enumerate(paths) if p == "/v1/whoami"]
    assert srv.tokens_checked() == [
        TOKENS["BOT_TOKEN"],
        TOKENS["PERSON_TOKEN"],
        TOKENS["REF_TOKEN"],
    ]
    assert max(checked) < min(n for n, p in enumerate(paths) if p != "/v1/whoami")
    # The queries' own reads: a search of a recorded query, a read of a mapped document.
    recorded_at = {q.query_id: q.recorded_at for q in recording.queries}
    by_text = {q.query: q.query_id for q in recording.queries}
    mapped = {entry.address for entry in id_map.entries.values()}
    read: set[str] = set()
    for path, body, _ in srv.requests:
        if path == "/v1/knowledge.search" and body["query"] in by_text:
            qid = by_text[body["query"]]
        elif path == "/v1/knowledge.get" and body["source_uri"] in mapped:
            qid = body["source_uri"].removeprefix("doc:").split("-", 1)[0]
        else:
            continue
        stamp = recorded_at[qid].isoformat(timespec="milliseconds").replace("+00:00", "Z")
        assert body["known_as_of"] == stamp, (path, body)
        read.add(qid)
    assert read == set(recorded_at)

    # 3. `loom knowledge source locate`: each hit the report counts missing, by its link.
    for cell in printed["phase1"]:
        here = [
            b for b, (p, c, _) in MISSING.items() if (p, c) == (cell["principal"], cell["class"])
        ]
        assert cell["hits"] - cell["present"] == len(here), cell
    fixture = json.loads(LOCATE.read_text())
    validated = OPERATIONS_BY_NAME[fixture["op"]].output_model.model_validate(fixture["answer"])
    assert validated.model_dump(exclude_defaults=True) == fixture["answer"]
    sent = answer_every_call(monkeypatch, 200, fixture["answer"])
    links = [f"{LINK}{b}" for b in MISSING]
    assert run_source(["locate", "--namespace", "docs", "--org", "acme", *links]) == 0
    assert sent[0]["entries"] == links
    lines = capsys.readouterr().out.splitlines()
    located: dict[str, tuple[str, str]] = {}
    for link, match in zip(lines[::2], lines[1::2], strict=True):
        state, _source, address, *_ = match.strip().split("\t")
        located[link.removeprefix(LINK)] = (state, address)
    assert located == {
        "s2-c": ("excluded", "doc:s2-c"),
        "w2-c": ("retired", "doc:w2-c"),
        "f2-c": ("indexed", "doc:f2-u"),
        "f4-c": ("not_seen", "doc:f4-c"),
        "m3-c": ("pending", "doc:m3-c"),
    }

    # 4. The judged phase: the judge grades the pool and the audit sample is written; people
    # label every drawn document, and the second step reads their labels back.
    assert judge.requests == []
    serve_judged(srv)
    judged = tmp_path / "judged"
    assert judged_run(judged, "--judge", "--judge-model", "journey-judge") == 1
    assert judge.relevance()
    drawn = [json.loads(line) for line in (judged / "audit.jsonl").read_text().splitlines()]
    labels = tmp_path / "labels.jsonl"
    labels.write_text(
        "".join(
            json.dumps({"audit_id": d["audit_id"], "grade": 2, "labeler": "rater-1"}) + "\n"
            for d in drawn
        )
    )
    reuse = ("--from-judged", str(judged / "judged.jsonl"), "--human-audit-labels", str(labels))
    labelled = tmp_path / "labelled"
    sent_to_judge = len(judge.requests)
    assert judged_run(labelled, *reuse) == 1  # phases 1-2 fail as in step 2
    assert len(judge.requests) == sent_to_judge
    block = report(labelled)["judged"]
    assert block["audit"]["drawn"] == block["audit"]["labelled"] == len(drawn) > 0
    assert block["audit"]["agreement"][0]["labelled"] == len(drawn)
    assert {m["class"] for m in block["metrics"]} == {
        "semantic",
        "identifier_only",
        "identifier_with_meaning",
        "all_words",
        "filter_heavy",
        "chat_history",
    }
    assert block["verdict"] == "advisory"  # no trust snapshot

    # 5. Publish: the same inputs and seed rebuild both reports byte for byte.
    rebuilt = tmp_path / "rebuilt"
    assert parity_run(rebuilt) == 1
    capsys.readouterr()
    relabelled = tmp_path / "relabelled"
    assert judged_run(relabelled, *reuse) == 1
    for a, b in ((first, rebuilt), (labelled, relabelled)):
        for name in ("parity-report.json", "parity-report.md"):
            assert (a / name).read_bytes() == (b / name).read_bytes(), (a, name)

    # 6. Outcome: every row carries its figures, and every missing hit is explained by the
    # report as well as by its state in step 3.
    for cell in printed["phase1"]:
        assert {"hits", "present", "missing", "reasons"} <= set(cell)
    for cell in printed["phase2"]:
        assert {"recall", "overlap", "rbo"} <= set(cell)
    identifier_cells = {g["cell"] for g in printed["gates"] if g["gate"] == "identifier_recall"}
    assert identifier_cells == {
        f"{p}/{c}"
        for p in ("bot", "person")
        for c in ("identifier_only", "identifier_with_meaning")
    }
    cells = {(c["principal"], c["class"]): c for c in printed["phase1"]}
    for baseline_id, (principal, cls, figure) in MISSING.items():
        assert figure in why(cells[principal, cls]), baseline_id
