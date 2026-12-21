"""`loom-source-sync qualify`: its exit codes, its report, and that it prints no
fixture text."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from conformance_fakes import PAIRS, TABLE_PAIRS, profile_document
from loom_source_worker import sync_main
from loom_source_worker.conformance.fixtures import fixtures_digest
from table_fakes import secret

_CANARY = "cnry-7d1f"


@pytest.fixture(autouse=True)
def _process(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No settings file is named, and what `main` sets for its process is put back."""
    monkeypatch.delenv(sync_main.CONFIG_VARIABLE, raising=False)
    package = logging.getLogger("loom_source_worker")
    level, umask = package.level, os.umask(0)
    os.umask(umask)
    yield
    os.umask(umask)
    package.setLevel(level)


def _qualify(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> int:
    monkeypatch.setattr(sys, "argv", ["loom-source-sync", "qualify", *arguments])
    with pytest.raises(SystemExit) as exited:
        sync_main.main()
    code = exited.value.code
    assert isinstance(code, int)
    return code


def _profile(tmp_path: Path, word: str, kind: str) -> Path:
    path = tmp_path / f"{word}-{kind}.json"
    path.write_text(json.dumps(profile_document(PAIRS / word / kind)))
    return path


def test_a_profile_whose_claimed_words_are_proven_exits_0(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = _profile(tmp_path, "listing", "meets")
    assert _qualify(monkeypatch, "--offline", "--profile", str(profile)) == 0
    out, err = capsys.readouterr()
    head, *words = out.splitlines()
    assert head.startswith("spec ") and head.endswith("  stage offline")
    assert words == [f"{'listing':<22} proven  (fixtures)"]
    assert _CANARY not in out + err

    assert _qualify(monkeypatch, "--offline", "--profile", str(profile), "--json") == 0
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["stage"] == "offline"
    assert {r["word"]: r["outcome"] for r in report["results"]}["listing"] == "proven"
    assert _CANARY not in out + err


def test_a_profile_with_a_failed_word_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = _profile(tmp_path, "complete_enumeration", "breaks")
    assert _qualify(monkeypatch, "--offline", "--profile", str(profile)) == 1
    out, _ = capsys.readouterr()
    assert f"{'complete_enumeration':<22} failed not_complete  (fixtures)" in out.splitlines()


def test_a_table_profile_is_qualified_as_the_source_its_assignment_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a `table` profile cannot be qualified for a namespace it serves, or when
    one is proven for a namespace its profile does not name."""
    password = secret(tmp_path / "password", "table-password")
    profiles = {}
    for kind in ("meets", "breaks"):
        profiles[kind] = tmp_path / f"table-{kind}.json"
        document = profile_document(TABLE_PAIRS / kind, password_file=password)
        profiles[kind].write_text(json.dumps(document))
    meets = str(profiles["meets"])
    assert _qualify(monkeypatch, "--offline", "--profile", meets, "--namespace", "team") == 0
    assert capsys.readouterr().out.splitlines()[1:] == [
        f"{'listing':<22} proven  (fixtures)",
        f"{'complete_enumeration':<22} proven  (fixtures)",
    ]
    # The profile serves `team` alone: read for no namespace, it lists nothing.
    assert _qualify(monkeypatch, "--offline", "--profile", meets) == 1
    assert f"{'listing':<22} failed reader:tool_not_allowed  (fixtures)" in (
        capsys.readouterr().out.splitlines()
    )
    breaks = str(profiles["breaks"])
    assert _qualify(monkeypatch, "--offline", "--profile", breaks, "--namespace", "team") == 1
    assert f"{'listing':<22} failed duplicate_id  (fixtures)" in capsys.readouterr().out


def test_a_spec_that_cannot_be_qualified_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _qualify(monkeypatch, "--offline") == 2
    plain = tmp_path / "plain.json"
    document = profile_document(PAIRS / "listing" / "meets")
    del document["conformance"]
    plain.write_text(json.dumps(document))
    assert _qualify(monkeypatch, "--offline", "--profile", str(plain)) == 2
    assert _qualify(monkeypatch, "--offline", "--profile", str(tmp_path / "absent.json")) == 2
    err = capsys.readouterr().err
    assert "no conformance block" in err and "cannot be read" in err


def test_the_fixtures_digest_is_the_one_a_spec_pins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixtures = PAIRS / "listing" / "meets" / "fixtures"
    assert _qualify(monkeypatch, "--fixtures-digest", str(fixtures)) == 0
    assert capsys.readouterr().out == fixtures_digest(fixtures) + "\n"
    assert _qualify(monkeypatch, "--fixtures-digest", str(tmp_path / "absent")) == 2
    assert "fixtures refused: missing" in capsys.readouterr().err
