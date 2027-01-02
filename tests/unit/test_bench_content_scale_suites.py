"""The suites rung H1 runs on its kept services (`bench/content_scale_suites.py`): the stub
Drive change list the permissions suite drains, refusing an expired token and every token of
an earlier sequence, its unchanged files sharing one list; main's chunks the migration suite
writes, which lie end to end over the text and hold no vector; the leakage suite's run with
its section's plugin and the left-out cases deselected; each suite refused without the kept
services, the Postgres authority or what it needs itself, or when its estimated spend passes
what the run's cap leaves; and the suite command naming a spend file not written yet and
wiring the process before a suite runs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bench import content_scale as cli
from bench import content_scale_gates as gates
from bench import content_scale_load as load
from bench import content_scale_suites as suites
from server.clients import gdrive
from server.core import pg, retention_stamps
from server.identity.app import retention_stamp
from server.settings import settings

pytest_plugins = ("pytester",)

ENDPOINTS = {"writer": "w.invalid:8443", "search": "s.invalid:8443", "database": "ladder"}
SERVICES = {"services": {"svc-w": 5.0, "svc-s": 4.0}, "at": 0.0}
# Kept since the epoch, a spend the cap leaves room for.
KEPT = {"kept": {**ENDPOINTS, **SERVICES}, "spend": [], "spend_cap": {"usd": 1e9}}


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


@pytest.mark.parametrize("n", [1, 3, 7])
def test_main_s_chunks_lie_end_to_end_over_the_text(n: int) -> None:
    text = "the minutes of the meeting, word by word"
    found = suites.pieces(text, n)
    assert len(found) == n and "".join(found) == text
    assert max(map(len, found)) - min(map(len, found)) <= 1


def test_main_s_rows_of_a_document_hold_its_text_and_leave_the_vectors_to_the_copy() -> None:
    main = suites.Main("org-m", "served", 4, 12, 100, 1, "ladder")
    text = "the minutes of the meeting, word by word"
    document, chunks, head = suites.main_rows(main, "ns1", "ladder://doc/7", 107, text, 3)
    assert (document["source_uri"], document["version"], document["content"]) == (
        "ladder://doc/7",
        107,
        text,
    )
    assert "".join(c["content"] for c in chunks) == text
    assert [c["chunk_idx"] for c in chunks] == [0, 1, 2]
    starts = [json.loads(c["chunk_metadata"])["char_start"] for c in chunks]
    assert starts == [
        0,
        len(chunks[0]["content"]),
        len(chunks[0]["content"] + chunks[1]["content"]),
    ]
    assert {(c["embedding_model"], c["embedding_dim"], len(c["embedding"])) for c in chunks} == {
        ("served", 12, 0)
    }
    assert (head["version"], head["title"]) == (107, "ladder://doc/7")


def _args(tmp_path: Path, name: str, results: dict[str, Any], **extra: Any) -> Any:
    path = tmp_path / "h1.json"
    path.write_text(json.dumps(results))
    return SimpleNamespace(
        name=name, results=str(path), texts="", **{"hours": 1.0, "spend_file": None, **extra}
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
    args = _args(tmp_path, "migration", KEPT)
    args.texts = "corpus.jsonl"
    monkeypatch.setattr(settings, "ch_host", "127.0.0.1")
    monkeypatch.setattr(settings, "ch_port", 8123)
    assert "name the kept writer service, w.invalid:8443" in str(suites.refusal(args))
    monkeypatch.setattr(settings, "ch_host", "w.invalid")
    monkeypatch.setattr(settings, "ch_port", 8443)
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
