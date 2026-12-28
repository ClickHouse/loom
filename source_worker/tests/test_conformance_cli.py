"""`loom-source-sync qualify`: its exit codes, its report, that it prints no fixture
text, and the MCP conformance suite check it runs through the relay."""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import stat
import sys
import tempfile
from collections.abc import AsyncIterator, Iterator
from functools import partial
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from conformance_fakes import PAIRS, TABLE_PAIRS, profile_document
from loom_source_worker import sync_main
from loom_source_worker.conformance import cli, mcp_relay
from loom_source_worker.conformance.fixtures import fixtures_digest
from loom_source_worker.conformance.harness import CheckResult
from loom_source_worker.conformance.mcp_suite import LIVE_SCENARIOS
from loom_source_worker.mapping import digest, load
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.readers.table_contract import ACCESS_COLUMNS
from loom_source_worker.service_backend import ServiceBackend
from loom_source_worker.spec_check import BUDGET
from loom_source_worker.sync_types import SyncDocument
from mapped_fakes import HTTP_MAPPING, ORIGIN, Origin, PagesApi
from table_fakes import secret
from test_host_backend import _EXAMPLE, _PAGE_COUNT, _claiming, _recording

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
    # Its table holds an id twice, which the turn's check refuses before the listing.
    assert f"{'listing':<22} failed reader:protocol  (fixtures)" in capsys.readouterr().out


def test_a_per_document_table_profile_is_qualified_as_a_mirrored_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a table profile whose rows carry their own access lists is qualified
    as a namespace source, which its reader refuses before any request, or one without
    them as a mirrored source."""
    password = secret(tmp_path / "password", "table-password")
    bound: list[Any] = []

    def plan(backend: Any, binding: Any) -> None:
        bound.append(binding)

    monkeypatch.setattr(cli.ServiceBackend, "qualification_plan", plan)
    for access in ("namespace", "per_document"):
        document = profile_document(TABLE_PAIRS / "meets", password_file=password)
        if access == "per_document":
            columns = {**document["columns"], **{name: name for name in ACCESS_COLUMNS}}
            document.update(access=access, permission_lag_s=3600, columns=columns)
        path = tmp_path / f"{access}.json"
        path.write_text(json.dumps(document))
        assert _qualify(monkeypatch, "--offline", "--profile", str(path), "--namespace", "team")
    assert [binding.access for binding in bound] == ["namespace", "mirrored"]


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

    # A profile first passes the checks of `spec-check`, and each finding is printed.
    inline = tmp_path / "inline.json"
    inline.write_text(json.dumps({**document, "token": _CANARY, "reader": "feeds"}))
    assert _qualify(monkeypatch, "--offline", "--profile", str(inline)) == 2
    err = capsys.readouterr().err
    assert f"error: {inline}: $.token: " in err and f"error: {inline}: $.reader: " in err
    assert _CANARY not in err
    twice = tmp_path / "twice.json"
    pages = '"max_pages"'
    twice.write_text(json.dumps(document).replace(pages, f'{pages}: "{_CANARY}", {pages}'))
    assert _qualify(monkeypatch, "--offline", "--profile", str(twice)) == 2
    finding = "$.max_pages: a key written twice (invalid)"
    assert capsys.readouterr().err == f"loom-source-sync qualify: error: {twice}: {finding}\n"


def test_the_fixtures_digest_is_the_one_a_spec_pins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixtures = PAIRS / "listing" / "meets" / "fixtures"
    assert _qualify(monkeypatch, "--fixtures-digest", str(fixtures)) == 0
    assert capsys.readouterr().out == fixtures_digest(fixtures) + "\n"
    assert _qualify(monkeypatch, "--fixtures-digest", str(tmp_path / "absent")) == 2
    assert "fixtures refused: missing" in capsys.readouterr().err


def _mapping_file(tmp_path: Path, raw: dict[str, Any]) -> Path:
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps(raw))
    return path


def test_a_mapping_is_qualified_on_its_recording(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--offline --mapping` does not prove a read mapping's claimed words on
    the recording its block pins, its live operations included, under its digest."""
    ids = [f"doc-000{n}" for n in range(1, 5)]
    fixtures = _recording(tmp_path, {"ids": ids, "live_ops": ["page_count"]})
    raw = _claiming(fixtures, ["listing", "live_ops"], live_ops=[_PAGE_COUNT])
    path = _mapping_file(tmp_path, raw)
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 0
    head, *words = capsys.readouterr().out.splitlines()
    assert head == f"spec {digest(load(path.read_bytes()))}  stage offline"
    assert words == [
        f"{'listing':<22} proven  (fixtures)",
        f"{'live_ops':<22} proven  (fixtures)",
    ]


@pytest.mark.parametrize(
    ("name", "words"),
    [("meets", "enumeration incomplete"), ("meets_complete", "enumeration complete")],
)
def test_a_proven_person_listing_line_says_whether_enumeration_is_complete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    words: str,
) -> None:
    fixtures = PAIRS / "person_listing" / name / "fixtures"
    path = _mapping_file(tmp_path, _claiming(fixtures.resolve(), ["person_listing"]))
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 0
    _, *lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"{'person_listing':<22} proven · {words}  (fixtures)"


def test_a_mapping_that_cannot_be_qualified_here_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a mapping over the complexity budget or refused by the format is
    qualified, or its refusal is not the finding `spec-check` prints or echoes a value of
    the file; or when a mapping is qualified live here, with an HTTP request, which a
    host's channel does not send, or with tool calls and HTTP requests, which no reader
    runs."""
    raw = _claiming(_recording(tmp_path, {"ids": ["doc-0001"]}), ["listing"])
    path = _mapping_file(tmp_path, raw)
    error = "loom-source-sync qualify: error: "
    refused = f"{error}{path}: "
    path.write_text(json.dumps({**raw, "list": {**raw["list"], "id_path": f"$..{_CANARY}"}}))
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 2
    expressions = f"$.list.id_path: {BUDGET['expressions']} (budget:expressions)"
    assert capsys.readouterr().err == f"{refused}{expressions}\n"

    text = json.dumps(raw)
    path.write_text(text[:-1] + " " * (66_560 - len(text)) + "}")
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 2
    assert capsys.readouterr().err == f"{refused}$: {BUDGET['size']} (too_large)\n"

    path.write_text(json.dumps(raw)[:-1] + f', "version": "{_CANARY}"}}')
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 2
    assert capsys.readouterr().err == f"{refused}$.version: a key written twice (invalid)\n"
    path.write_text(json.dumps({**raw, "list": {**raw["list"], "lag_s": _CANARY}}))
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 2
    err = capsys.readouterr().err
    assert err == f"{refused}$.list.lag_s: Input should be a valid integer (invalid)\n"
    assert _CANARY not in err

    path = _mapping_file(tmp_path, raw)
    assert _qualify(monkeypatch, "--live", "--mapping", str(path)) == 2
    assert capsys.readouterr().err == f"{error}a read mapping qualifies live on its host's turn\n"

    path = _mapping_file(tmp_path, HTTP_MAPPING)
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 2
    expected = f"{error}a mapping with an HTTP request is qualified through its profile\n"
    assert capsys.readouterr().err == expected

    fetch = {
        key: value
        for key, value in raw["fetch"].items()
        if key not in ("tool", "definition_sha256", "arguments")
    }
    fetch["http"] = {"path": ["pages", {"$value": "document_id"}]}
    path = _mapping_file(tmp_path, {**raw, "version": 2, "fetch": fetch})
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 2
    mixes = "every call of a mapping is a tool call, or every one an HTTP request"
    assert capsys.readouterr().err == f"{refused}$: {mixes} (invalid)\n"


def test_a_mapping_with_no_conformance_block_loads_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a mapping that loads and claims no word, as every version 1 mapping
    does, exits other than 0, or does not print its digest and that it loads on stdout,
    as text and as JSON."""
    path = _EXAMPLE / "mapping.json"
    spec = digest(load(path.read_bytes()))
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 0
    loads = f"spec {spec}  the mapping loads, and holds no conformance block to qualify\n"
    assert capsys.readouterr() == (loads, "")
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path), "--json") == 0
    assert json.loads(capsys.readouterr().out) == {"conformance": None, "spec_digest": spec}


def test_a_profiled_mapping_shows_its_first_record_as_it_leaves_the_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the offline report of a mapping with a field profile does not show the
    first recorded record as the put would carry it, or shows a field the profile keeps
    out or a value it redacts; or when its JSON report reads a record to show."""
    record = {
        "id": "doc-0001",
        "title": "Deploy runbook",
        "contact": {"email": "pat@example.com", "phone": "+1 555 0100"},
        "notes": f"call back {_CANARY}",
    }
    raw = _profiled(tmp_path, record)
    path = _mapping_file(tmp_path, raw)
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[1:] == [
        f"{'listing':<22} proven  (fixtures)",
        "Leaving the worker (fixture record 1):",
        "  title: Deploy runbook",
        "  link: https://docs.example.test/doc-0001",
        "  text:",
        "    id: doc-0001",
        "    title: Deploy runbook",
        "    contact.email: example.com",
        "  dropped fields: 2; redactions: domain=1",
    ]
    shown = "\n".join(out.splitlines()[1:]) + err  # the spec line is a digest
    for left_out in ("pat@", "555", "call back", _CANARY):
        assert left_out not in shown, left_out

    async def _unread(*_: object) -> list[str]:
        raise AssertionError("a JSON report reads no record to show")

    with monkeypatch.context() as json_only:
        json_only.setattr(cli, "_leaving", _unread)
        assert _qualify(monkeypatch, "--offline", "--mapping", str(path), "--json") == 0
    out, _ = capsys.readouterr()
    assert {r["word"]: r["outcome"] for r in json.loads(out)["results"]}["listing"] == "proven"

    raw["fields"]["keep"] = ["id", "title", "contact"]
    raw["fields"]["redact"] = {"contact.email.domain": "mask"}
    path = _mapping_file(tmp_path, raw)
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 0
    out, _ = capsys.readouterr()
    assert out.splitlines()[-2:] == [
        "Leaving the worker (fixture record 1):",
        "  nothing: profile_refused",
    ]


@pytest.mark.parametrize("token", ["NaN", "1e999"])
def test_a_recorded_record_with_a_non_finite_number_is_shown_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    token: str,
) -> None:
    """Fails when NaN or an infinity in a JSON text result, which JSON does not hold,
    fails the offline report when the record is rendered, instead of showing it refused
    `protocol`."""
    text = f'{{"id": "doc-0001", "title": {token}, "contact": {{"email": "x"}}}}'
    path = _mapping_file(tmp_path, _profiled(tmp_path, {}, text=text))
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 0
    out, _ = capsys.readouterr()
    assert out.splitlines()[-2:] == [
        "Leaving the worker (fixture record 1):",
        "  nothing: protocol",
    ]


def test_a_live_report_shows_no_record_leaving_the_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `qualify --live --profile` shows a record leaving the worker after its
    report: that preview follows the offline report alone."""
    real = cli.qualified

    async def recorded(subject: Any, *, stage: Any, **rest: Any) -> Any:
        # The live stage would call the upstream: its recording stands in.
        return await real(subject, stage="offline", **rest)

    async def shown(*_: object) -> list[str]:
        return ["Leaving the worker"]

    monkeypatch.setattr(cli, "qualified", recorded)
    monkeypatch.setattr(cli, "_leaving", shown)
    profile = str(_profile(tmp_path, "listing", "meets"))
    assert _qualify(monkeypatch, "--offline", "--profile", profile) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Leaving the worker"
    assert _qualify(monkeypatch, "--live", "--profile", profile) == 0
    assert "Leaving the worker" not in capsys.readouterr().out


def _paged_recording(tmp_path: Path, api: PagesApi) -> Path:
    """The listing of `api`, two pages, as the one epoch of a fixture set."""
    fixtures = tmp_path / "fixtures"
    epoch = fixtures / "e0"
    epoch.mkdir(parents=True)
    for n, query in enumerate(({}, {"token": "2"})):
        answer = api(httpx.Request("GET", ORIGIN + "/v1/pages", params=query))
        exchange = {
            "request": {"method": "GET", "path": "/v1/pages", "query": query},
            "response": {"status": 200, "body": answer.text},
        }
        (epoch / f"list-{n}.json").write_text(json.dumps(exchange))
    manifest = {
        "version": 1,
        "transport": "http",
        "epochs": ["e0"],
        "expect": {"ids": list(api.pages)},
    }
    (fixtures / "manifest.json").write_text(json.dumps(manifest))
    return fixtures


def test_a_live_check_the_pace_leaves_no_time_fails_by_its_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `qualify --live --profile` fails a live check whose next request the
    profile's pacing allows only past the check's deadline as `reader:timeout`, which
    reads as an upstream that timed out: the upstream was not asked."""
    api = PagesApi(["a", "b", "c"])
    fixtures = _paged_recording(tmp_path, api)
    # One request every 1,000 s, longer than a qualification, and a full listing as the
    # source an assignment names reads.
    mapping = copy.deepcopy(HTTP_MAPPING)
    mapping["pacing"] = {"requests_per_second": 0.001}
    mapping["list"]["changed_since"] = False
    mapping["list"]["http"]["query"] = {"token": {"$value": "cursor"}}
    block = {
        "words": ["listing"],
        "fixtures": str(fixtures),
        "fixtures_sha256": fixtures_digest(fixtures),
    }
    path = tmp_path / "profile.json"
    path.write_text(
        json.dumps(
            {"reader": "http_mapped", "origin": ORIGIN, "mapping": mapping, "conformance": block}
        )
    )
    site = Origin(api)
    sites = {"http_mapped": partial(HttpSite, **site.options())}
    monkeypatch.setattr(cli, "ServiceBackend", partial(ServiceBackend, readers=sites))

    assert _qualify(monkeypatch, "--live", "--profile", str(path), "--item", "space") == 1
    assert capsys.readouterr().out.splitlines()[1:] == [
        f"{'listing':<22} failed live:deadline  (fixtures)"
    ]
    assert site.targets() == ["/v1/pages"]


def test_the_record_leaving_the_worker_is_printed_with_its_controls_escaped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a recorded value prints a control character to the terminal as it is,
    so an escape sequence in the upstream's record could run there."""
    record = {"id": "doc-0001", "title": "Deploy\x1b[2J runbook\x9b", "contact": {"email": "x"}}
    path = _mapping_file(tmp_path, _profiled(tmp_path, record))
    assert _qualify(monkeypatch, "--offline", "--mapping", str(path)) == 0
    out, _ = capsys.readouterr()
    assert "\x1b" not in out and "\x9b" not in out
    leaving = out.splitlines()[out.splitlines().index("Leaving the worker (fixture record 1):") :]
    assert leaving[1] == "  title: Deploy\\x1b[2J runbook\\x9b"
    assert "    title: Deploy\\x1b[2J runbook\\x9b" in leaving


def test_a_value_with_half_a_surrogate_pair_is_printed_escaped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when the record leaving the worker stops `qualify --offline` with an encoding
    error at a value that holds half of a surrogate pair, which UTF-8 cannot write: a
    table's JSON answer may carry one in a title, a link or a tag, which the reader
    passes on as it does any string. Each is printed as `\\uNNNN`, as a control
    character is printed as `\\xNN`."""
    document = SyncDocument(
        id="doc-0001",
        title="Deploy \ud800 runbook\x1b",
        text="text",
        link="https://docs.example.test/\udc80",
        revision="r-1",
        modified_at="",
        tags=("team\udfff",),
    )
    for line in cli._shown(document):
        print(line)
    assert capsys.readouterr().out.splitlines() == [
        "  title: Deploy \\ud800 runbook\\x1b",
        "  link: https://docs.example.test/\\udc80",
        "  tags: team\\udfff",
        "  text:",
        "    text",
    ]


def _profiled(tmp_path: Path, record: dict[str, Any], *, text: str = "") -> dict[str, Any]:
    """A mapping whose recording fetches `record` for the first listed id, or the JSON
    `text` as written, read through a field profile that keeps its id, title and
    contact's email, the domain alone."""
    ids = [f"doc-000{n}" for n in range(1, 5)]
    fixtures = _recording(tmp_path, {"ids": ids})
    fetched = fixtures / "e0" / "fetch.json"
    recorded = json.loads(fetched.read_text())
    recorded["result"]["content"][0]["text"] = text or json.dumps(record)
    fetched.write_text(json.dumps(recorded))
    raw = _claiming(fixtures, ["listing"])
    for key in ("text_frame", "title_regex"):
        del raw["fetch"][key]
    raw["fetch"].update(result="json_text", id_path="$.id", title_path="$.title")
    raw["fields"] = {
        "keep": ["id", "title", "contact.email"],
        "redact": {"contact.email": "domain"},
    }
    return raw


_Outcome = Literal["passed", "failed", "not_run"]


class _Suite:
    """`run_suite` and `relay` stand-ins: the relay yields a loopback URL and keeps the
    endpoint and token it was given; the suite answers `outcome` and keeps its call."""

    RELAYED = "http://127.0.0.1:9/mcp"

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, outcome: _Outcome, reason: str = ""
    ) -> None:
        self.result = CheckResult("mcp_conformance", outcome, reason)
        self.relayed: list[tuple[str, str]] = []
        self.runs: list[dict[str, Any]] = []
        monkeypatch.setattr(cli, "run_suite", self.run_suite)
        monkeypatch.setattr(mcp_relay, "relay", self.relay)

    @contextlib.asynccontextmanager
    async def relay(self, url: str, token: str = "") -> AsyncIterator[str]:
        self.relayed.append((url, token))
        yield self.RELAYED

    async def run_suite(self, url: str, **chosen: Any) -> CheckResult:
        self.runs.append({"url": url, **chosen})
        return self.result


def test_the_suite_runs_its_live_scenarios_through_the_relay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite = _Suite(monkeypatch, "passed")
    token = secret(tmp_path / "token", f"{_CANARY}\n")
    arguments = ["--mcp-conformance", str(tmp_path), "--url", "https://mcp.example.com/mcp"]
    assert _qualify(monkeypatch, *arguments, "--credential-file", str(token)) == 0
    assert suite.relayed == [("https://mcp.example.com/mcp", _CANARY)]
    assert suite.runs == [
        {
            "url": _Suite.RELAYED,
            "suite_dir": tmp_path,
            "scenarios": LIVE_SCENARIOS,
            "baseline": None,
            "output": None,
        }
    ]
    assert capsys.readouterr().out == "mcp_conformance passed\n"

    # With --json, what the suite prints is kept in a new file only its owner reads.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    assert _qualify(monkeypatch, *arguments, "--json") == 0
    assert suite.relayed[-1] == ("https://mcp.example.com/mcp", "")
    out = capsys.readouterr().out
    printed = json.loads(out)
    output = Path(printed.pop("output"))
    assert printed == {"name": "mcp_conformance", "outcome": "passed", "reason": ""}
    assert suite.runs[-1]["output"] == output
    assert output.parent == tmp_path and stat.S_IMODE(output.stat().st_mode) == 0o600
    assert _CANARY not in out


@pytest.mark.parametrize(
    ("outcome", "reason", "code"), [("failed", "exit_1", 1), ("not_run", "node_missing", 2)]
)
def test_a_suite_that_fails_or_cannot_run_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    outcome: _Outcome,
    reason: str,
    code: int,
) -> None:
    _Suite(monkeypatch, outcome, reason)
    arguments = ["--mcp-conformance", str(tmp_path), "--url", "https://mcp.example.com/mcp"]
    assert _qualify(monkeypatch, *arguments) == code
    assert capsys.readouterr().out == f"mcp_conformance {outcome} {reason}\n"


def test_a_relay_that_cannot_listen_leaves_the_suite_not_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite = _Suite(monkeypatch, "passed")

    @contextlib.asynccontextmanager
    async def unbound(url: str, token: str = "") -> AsyncIterator[str]:
        raise OSError("no address to listen on")
        yield url

    monkeypatch.setattr(mcp_relay, "relay", unbound)
    arguments = ["--mcp-conformance", str(tmp_path), "--url", "https://mcp.example.com/mcp"]
    assert _qualify(monkeypatch, *arguments) == 2
    assert capsys.readouterr().out == "mcp_conformance not_run not_started\n"
    assert suite.runs == []


def test_the_suite_check_refuses_what_it_cannot_run_against(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite = _Suite(monkeypatch, "passed")
    profile = _profile(tmp_path, "listing", "meets")
    suite_dir = str(tmp_path)
    for arguments in (
        ["--mcp-conformance", suite_dir],
        ["--mcp-conformance", suite_dir, "--url", "http://mcp.example.com/mcp"],
        ["--mcp-conformance", suite_dir, "--url", "https://user@mcp.example.com/mcp"],
        [
            "--mcp-conformance",
            suite_dir,
            "--url",
            "https://mcp.example.com/mcp",
            "--profile",
            str(profile),
        ],
        [
            "--mcp-conformance",
            suite_dir,
            "--url",
            "https://mcp.example.com/mcp",
            "--credential-file",
            str(tmp_path / "absent"),
        ],
        ["--mcp-conformance", suite_dir, "--url", "https://mcp.example.com/mcp", "--item", "a"],
        [
            "--mcp-conformance",
            suite_dir,
            "--url",
            "https://mcp.example.com/mcp",
            "--namespace",
            "acme",
        ],
        ["--offline", "--profile", str(profile), "--url", "https://mcp.example.com/mcp"],
    ):
        assert _qualify(monkeypatch, *arguments) == 2, arguments
    assert suite.relayed == [] and suite.runs == []
    assert capsys.readouterr().out == ""
