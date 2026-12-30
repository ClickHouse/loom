"""The batch file lookup keeps questions local unless the caller opts into search."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli_lookup_batch

from tests.unit.git_repo import git
from tests.unit.test_cli_curator import _wired
from tests.unit.test_sdk_cli_lookup import _run
from tests.unit.test_sdk_file_catalog import _reply, _symbol
from tests.unit.test_sdk_file_linked_preview import _FILES, _ORIGIN, _TARGET, _row

_QUERY = (
    "A parcel has a weight and a tax. Where does checkout add the weight, "
    "and how does the tariff calculation round the amount?"
)
_NAME = "Where is submit defined?"
_MISSING = "Which file declares MissingShipment?"


def _commit(root: Path, files: dict[str, str]) -> str:
    git(root, "init", "-q")
    for name, source in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(source.encode())
    git(root, "add", "--", *files)
    git(root, "commit", "-qm", "Add sources")
    return git(root, "rev-parse", "HEAD").strip()


class _Index:
    def __init__(self, commit: str) -> None:
        entries = []
        for path, source in _FILES.items():
            name = source.split("(", 1)[0].split()[-1]
            owner = path.removesuffix(".py").replace("/", ".")
            lines = source.count("\n")
            entries.append(
                dict(
                    path=path,
                    loc=lines + 1,
                    indexed_commit=commit,
                    size_bytes=len(source.encode()),
                    declarations=[_symbol(name, owner + "::" + name, start_line=1, end_line=lines)],
                    links=[[0, 1, 0, "calls"]] if path == _ORIGIN else [],
                )
            )
        self.catalog = _reply(*entries)
        self.catalog["as_of"]["commit"] = commit
        self.preview: dict[str, Any] = dict(
            as_of={"status": "fresh", "commit": commit},
            retrieval_risk="low",
            results=[
                dict(_row(p), next=f"code.read expected_commit={commit}")
                for p in (_ORIGIN, _TARGET)
            ],
        )
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.first_preview: dict[str, Any] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.calls.append((op, json.loads(request.content)))
        if op == "code.search" and self.first_preview and "path_globs" not in self.calls[-1][1]:
            return httpx.Response(200, json=self.first_preview)
        return httpx.Response(
            200, json={"code.files": self.catalog, "code.search": self.preview}[op]
        )


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Index:
    monkeypatch.chdir(tmp_path)
    return _wired(monkeypatch, tmp_path, _Index(_commit(tmp_path, _FILES)))


def test_committed_files_only(catalog: _Index, capsys: pytest.CaptureFixture[str]) -> None:
    Path(_ORIGIN).write_text("local edits")
    Path(_TARGET).unlink()
    status, out, err = _run(
        capsys, "batch", "--extension", ".py", "--json", _NAME, "src.collect::tariff", _MISSING
    )
    assert status == 4 and not err
    result = json.loads(out)
    assert result["commit"] == catalog.catalog["as_of"]["commit"]
    assert result["namespace"] == "code-api" and result["extension"] == ".py"
    assert [r["files"] for r in result["results"]] == [[_ORIGIN], [_TARGET], []]
    assert [r["basis"] for r in result["results"]] == ["catalog", "catalog", "open"]
    assert not any(r["searched"] for r in result["results"])
    ((op, body),) = catalog.calls
    assert op == "code.files" and body["include_links"]
    assert body["namespace"] == "code-api" and body["org"] == "acme"
    assert _MISSING not in out + json.dumps(body)
    assert "return tariff" not in out


def test_ordered_human_output(catalog: _Index, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(capsys, "batch", _NAME, "src.collect::tariff", _NAME)
    assert code == 0 and not err
    assert out.splitlines() == [
        "commit " + catalog.catalog["as_of"]["commit"],
        "1\tcatalog",
        "\t" + _ORIGIN,
        "2\tcatalog",
        "\t" + _TARGET,
        "3\tcatalog",
        "\t" + _ORIGIN,
    ]
    assert len(catalog.calls) == 1


def test_explicit_search_sends_only_unresolved_prose(
    catalog: _Index, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(
        capsys, "batch", "--json", "--search-misses", _NAME, _QUERY, "MissingShipment"
    )
    assert code == 4 and not err
    a, b, c = json.loads(out)["results"]
    assert a["basis"] == "catalog" and not a["searched"]
    assert b["basis"] == "indexed_call" and b["files"] == [_ORIGIN, _TARGET] and b["searched"]
    assert c["basis"] == "open" and not c["searched"]
    assert [op for op, _ in catalog.calls] == ["code.files", "code.search"]
    request = catalog.calls[-1][1]
    assert request["query"] == _QUERY and request["bodies"] == "preview"
    assert "path_globs" not in request
    assert request["llm_legs"] == request["rerank"] == "none"
    assert "def submit" not in out + json.dumps(catalog.calls)


@pytest.mark.parametrize("outside", [False, True])
def test_search_misses_retries_only_for_hits_outside_the_catalog_extension(
    catalog: _Index, capsys: pytest.CaptureFixture[str], outside: bool
) -> None:
    if outside:
        row = dict(catalog.preview["results"][0], path="src/locales.json", kind="other")
        catalog.first_preview = dict(catalog.preview, results=[row])
    status, out, err = _run(
        capsys, "batch", "--extension", ".py", "--search-misses", "--json", _QUERY, _QUERY
    )
    assert status == 0 and not err
    assert json.loads(out)["results"][0]["files"] == [_ORIGIN, _TARGET]
    (_, files), (op, first), *rest = catalog.calls
    assert op == "code.search" and "path_globs" not in first
    if outside:
        assert rest == [("code.search", {**first, "path_globs": [files["glob"]]})]
    else:
        assert not rest


def test_definition_and_path_requests_keep_the_repository_search(
    catalog: _Index, capsys: pytest.CaptureFixture[str]
) -> None:
    row = dict(catalog.preview["results"][0], path="src/messages.json", kind="other")
    catalog.first_preview = dict(catalog.preview, results=[row])
    questions = (
        "Where is the Reader class defined?",
        "Which file contains the definition of Reader?",
        "Which path contains the invoice service?",
        "Where is the path to the invoice service?",
        "Where is the file that handles invoices?",
        "Where can I find the file that handles invoices?",
        "What is the repository path for the invoice service?",
        "Where is the Reader class?",
        "Please locate Reader.",
        "Where can I find Reader?",
        "Where is  Reader?",
        "Where does the source file for checkout live?",
        "Where does the source file for checkout live relative to the repository root?",
        "What does the full repository path to the invoice service look like?",
        "A receipt shows two totals. How does checkout add the charge? Which directory contains checkout?",
        "Where is the source file for checkout stored?",
        "Where does the project store the source file for checkout?",
        "Where does the project save the source file for checkout?",
        "Where does the build write the checkout module?",
        "Where is the checkout module written?",
        "Where does the invoice service live?",
        "Where does checkout apply the tariff and show me the file path?",
        "How does checkout apply tax and can you locate the source file?",
        "How does checkout apply tax and could you please locate the source file?",
        "How does checkout apply tax and can you find the source file?",
        "I need the source path. How does checkout add tax? Which rates qualify?",
        "Review the invoice service. How does checkout add tax? Which rates qualify?",
        "Fix the invoice service. How does checkout add tax? Which rates qualify?",
        "A receipt shows two totals. Find the source path, how does checkout add tax? Which rates qualify?",
    )
    status, out, err = _run(
        capsys, "batch", "--extension", ".py", "--search-misses", "--json", *questions
    )
    assert status == 4 and not err
    assert [r["files"] for r in json.loads(out)["results"]] == [[] for _ in questions]
    searches = [body for op, body in catalog.calls if op == "code.search"]
    assert [body["query"] for body in searches] == list(questions)
    assert all("path_globs" not in body for body in searches)


@pytest.mark.parametrize("bad", ["revision", "namespace", "stale", "truncated", "size"])
def test_a_bad_catalog_never_triggers_search(
    catalog: _Index, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    if bad == "revision":
        catalog.catalog["as_of"]["commit"] = "e" * 40
    elif bad == "namespace":
        catalog.catalog["namespace"] = "elsewhere"
    elif bad == "size":
        catalog.catalog["files"][0]["size_bytes"] += 1
    elif bad == "truncated":
        catalog.catalog["truncated"] = True
    else:
        catalog.catalog["as_of"]["stale"] = True
    code, out, err = _run(capsys, "batch", "--search-misses", _QUERY)
    assert (code, out) == (4, "") and "loom lookup batch" in err
    assert len(catalog.calls) == 1


@pytest.mark.parametrize("bad", ["revision", "org", "namespace", "partial"])
def test_mismatched_preview_stays_open(
    catalog: _Index, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    if bad == "revision":
        catalog.preview["as_of"]["commit"] = "f" * 40
    elif bad == "partial":
        catalog.preview["partial"] = True
    else:
        catalog.preview[bad] = "unrelated"
    code, out, _ = _run(capsys, "batch", "--search-misses", "--json", _QUERY)
    assert code == 4 and json.loads(out)["results"] == [
        dict(basis="open", searched=True, lines=[], files=[])
    ]


@pytest.mark.parametrize(
    "args", [["a"] * 33, ["a" * 257], ["two\nlines"], ["--extension", "*", "x"]]
)
def test_invalid_batch_does_not_fetch_catalog(
    catalog: _Index, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    assert _run(capsys, "batch", *args)[0] == 2
    assert not catalog.calls


def test_blob_reader_keeps_line_endings_and_ignores_path_patterns(tmp_path: Path) -> None:
    files = {"src/a[1].py": "# café\r\n", "src/a1.py": "abc\n"}
    sha = _commit(tmp_path, files)
    assert cli_lookup_batch._sources(str(tmp_path), sha, ("src/a[1].py",)) == {
        "src/a[1].py": "# café\r\n"
    }
    assert not cli_lookup_batch._sources(str(tmp_path), sha, ("../src/a1.py",))
    assert not cli_lookup_batch._sources(str(tmp_path), sha, ("missing.py",))


def test_blob_reader_rejects_links_and_large_files(tmp_path: Path) -> None:
    sha = _commit(tmp_path, {"huge.py": "X" * (256 * 1024 + 1)})
    assert not cli_lookup_batch._sources(str(tmp_path), sha, ("huge.py",))
    (tmp_path / "other.py").symlink_to("huge.py")
    git(tmp_path, "add", "other.py")
    git(tmp_path, "commit", "-qm", "Add a link")
    head = git(tmp_path, "rev-parse", "HEAD").strip()
    assert not cli_lookup_batch._sources(str(tmp_path), head, ("other.py",))


def test_keep_unranked_choices_and_reuse_identical_lookups(
    catalog: _Index, capsys: pytest.CaptureFixture[str]
) -> None:
    query = "Where do we add a parcel's charge?"
    code, out, err = _run(capsys, "batch", "--search-misses", "--json", query, query)
    assert code == 0 and not err
    a, b = json.loads(out)["results"]
    assert a == b == dict(basis="hits", files=[_ORIGIN, _TARGET], lines=[], searched=True)
    assert [op for op, _ in catalog.calls] == ["code.files", "code.search"]


def test_preview_names_must_match_the_catalog(
    catalog: _Index, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog.preview["results"][1]["path"] = "src/moved.py"
    code, out, _ = _run(capsys, "batch", "--search-misses", "--json", _QUERY)
    assert code == 4 and json.loads(out)["results"][0]["files"] == []


def test_no_batch_without_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    mock = _wired(monkeypatch, tmp_path, _Index("f" * 40))
    monkeypatch.setattr("loom._checkout.find", lambda: None)
    code, out, err = _run(capsys, "batch", "query")
    assert code == 2 and not out and "checkout" in err and not mock.calls


@pytest.mark.parametrize(
    "name", ["submit", "missinghandler", "missing_handler", "src.handler", "src/handlers.py"]
)
def test_search_misses_keeps_single_terms_local(
    catalog: _Index, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    status, out, err = _run(capsys, "batch", "--search-misses", "--json", name)
    assert status in (0, 4) and not err
    assert not json.loads(out)["results"][0]["searched"]
    assert [op for op, _ in catalog.calls] == ["code.files"]


def test_an_older_per_file_revision_leaves_the_search_open(
    catalog: _Index, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog.preview["results"][1]["next"] = "code.read expected_commit=" + "e" * 40
    code, out, _ = _run(capsys, "batch", "--search-misses", "--json", _QUERY)
    assert code == 4 and json.loads(out)["results"][0]["basis"] == "open"


def test_unresolved_questions_print_function_names_and_line_numbers(
    catalog: _Index, capsys: pytest.CaptureFixture[str]
) -> None:
    question = (
        "A parcel amount turned negative. Where is the value checked? Which operation returns zero?"
    )
    status, out, err = _run(capsys, "batch", "--json", "--search-misses", question)
    assert status == 0 and not err
    row = json.loads(out)["results"][0]
    assert row["basis"] == "compare"
    assert row["files"] == [_ORIGIN, _TARGET]
    assert row["symbols"] == [["submit"], ["tariff"]]
    assert row["lines"] == [[1, 3, 4], [1, 2, 4]]
    assert question not in out and "return round" not in out
    assert [op for op, _ in catalog.calls] == ["code.files", "code.search"]
    status, out, err = _run(capsys, "batch", "--search-misses", question)
    assert status == 0 and not err
    assert out.splitlines()[-2:] == [f"\t{_ORIGIN}:1,3,4\tsubmit", f"\t{_TARGET}:1,2,4\ttariff"]


def test_a_restricted_answer_does_not_print_names(
    catalog: _Index, capsys: pytest.CaptureFixture[str]
) -> None:
    question = "A parcel amount turned negative, output only line numbers. Where is the amount checked? Which operation returns zero?"
    _, out, err = _run(capsys, "batch", "--json", "--search-misses", question)
    assert not err
    row = json.loads(out)["results"][0]
    assert "symbols" not in row and row["basis"] != "compare"
