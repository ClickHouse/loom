"""The check of a spec's link pattern on its recorded fixtures: each fixture document's
link resolves through the pattern to that document's own id, and a failure names its
rule and the fixture file it broke on, never a link or an id. `qualify` prints the check
after the words and exits 1 when it failed; `--json` carries it as `link_pattern_check`,
never among the report's `checks`."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import shutil
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conformance_fakes import PAIRS, block, qualified, spec_of, subject
from loom_source_worker import sync_main
from loom_source_worker.conformance.harness import CheckResult

_PAIR = PAIRS / "document_permissions" / "meets"
_PATTERN = "https://docs.example.test/{id}"
_LINK_CANARY = "cnry-link-5e2a"


@pytest.fixture(autouse=True)
def _process() -> Iterator[None]:
    """What `main` sets for its process is put back: the umask and the log level."""
    package = logging.getLogger("loom_source_worker")
    level, umask = package.level, os.umask(0)
    os.umask(umask)
    yield
    os.umask(umask)
    package.setLevel(level)


def _recording(tmp_path: Path, edit: Callable[[dict[str, Any]], None] | None = None) -> Path:
    """The pair's recording, each listed item passed through `edit`."""
    fixtures = tmp_path / "fixtures"
    shutil.copytree(_PAIR / "fixtures", fixtures)
    if edit is not None:
        listed = fixtures / "e0" / "list-1.json"
        exchange = json.loads(listed.read_text())
        (content,) = exchange["result"]["content"]
        page = json.loads(content["text"])
        for item in page["results"]:
            edit(item)
        content["text"] = json.dumps(page)
        listed.write_text(json.dumps(exchange))
    return fixtures


def _no_link(item: dict[str, Any]) -> None:
    del item["url"]


def _canary_link(item: dict[str, Any]) -> None:
    item["url"] = f"https://docs.example.test/{_LINK_CANARY}/{item['id']}"


async def _check(fixtures: Path, pattern: str) -> CheckResult | None:
    plan = dataclasses.replace(subject(_PAIR, fixtures=fixtures), link_pattern=pattern)
    result = await qualified(plan)
    assert all(check["name"] != "link_pattern" for check in result.wire()["checks"])
    return result.link_pattern()


async def test_a_pattern_that_resolves_each_link_to_its_document_passes(tmp_path: Path) -> None:
    check = await _check(_recording(tmp_path), _PATTERN)
    assert check == CheckResult("link_pattern", "passed")


@pytest.mark.parametrize(
    ("pattern", "reason"),
    [
        # Each link resolves to the id without its prefix: another document's address.
        ("https://docs.example.test/doc-{id}", "link_pattern:other_address"),
        ("https://docs.example.test/pages/{id}", "link_pattern:no_match"),
    ],
)
async def test_a_pattern_that_breaks_names_its_rule_and_the_exchange_file(
    tmp_path: Path, pattern: str, reason: str
) -> None:
    check = await _check(_recording(tmp_path), pattern)
    assert check == CheckResult("link_pattern", "failed", reason, "e0/fetch-doc-0001.json")


async def test_fixtures_with_no_link_fail_naming_the_directory(tmp_path: Path) -> None:
    check = await _check(_recording(tmp_path, _no_link), _PATTERN)
    assert check == CheckResult("link_pattern", "failed", "link_pattern:no_links", "fixtures")


async def test_a_spec_with_no_pattern_carries_no_check(tmp_path: Path) -> None:
    result = await qualified(subject(_PAIR, fixtures=_recording(tmp_path)))
    assert result.checks == ()
    assert result.link_pattern_check() is None


def _qualify(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> int:
    monkeypatch.setattr(sys, "argv", ["loom-source-sync", "qualify", *arguments])
    with pytest.raises(SystemExit) as exited:
        sync_main.main()
    code = exited.value.code
    assert isinstance(code, int)
    return code


def _mapping(tmp_path: Path, fixtures: Path, **keys: Any) -> str:
    """The pair's mapping as version 2, claiming its word on `fixtures`, with `keys`."""
    raw = {
        **spec_of(_PAIR)["mapping"],
        "version": 2,
        "conformance": block(_PAIR, fixtures=fixtures),
    }
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps({**raw, **keys}))
    return str(path)


def test_qualify_prints_the_check_and_exits_1_when_it_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a failed check exits 0, or when a link or an id the fixtures hold is
    printed."""
    path = _mapping(tmp_path, _recording(tmp_path, _canary_link), link_pattern=_PATTERN)
    assert _qualify(monkeypatch, "--offline", "--mapping", path) == 1
    out, err = capsys.readouterr()
    assert out.splitlines()[1:] == [
        f"{'document_permissions':<22} proven  (fixtures)",
        f"{'link_pattern':<22} failed link_pattern:other_address  (e0/fetch-doc-0001.json)",
    ]
    assert _LINK_CANARY not in out + err

    assert _qualify(monkeypatch, "--offline", "--mapping", path, "--json") == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["link_pattern_check"] == {
        "outcome": "failed",
        "reason": "link_pattern:other_address",
        "fixture": "e0/fetch-doc-0001.json",
    }
    assert report["checks"] == []
    assert _LINK_CANARY not in out + err


def test_qualify_json_carries_the_check_only_for_a_declared_pattern(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixtures = _recording(tmp_path)
    path = _mapping(tmp_path, fixtures, link_pattern=_PATTERN)
    assert _qualify(monkeypatch, "--offline", "--mapping", path) == 0
    assert capsys.readouterr().out.splitlines()[-1] == f"{'link_pattern':<22} passed"
    assert _qualify(monkeypatch, "--offline", "--mapping", path, "--json") == 0
    passed = {"outcome": "passed", "reason": "", "fixture": ""}
    assert json.loads(capsys.readouterr().out)["link_pattern_check"] == passed

    path = _mapping(tmp_path, fixtures)
    assert _qualify(monkeypatch, "--offline", "--mapping", path, "--json") == 0
    assert "link_pattern_check" not in json.loads(capsys.readouterr().out)
