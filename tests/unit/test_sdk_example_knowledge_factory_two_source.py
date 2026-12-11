"""Unit tests of the two-source reporting case of the knowledge factory example: the
committed fixture, the loader that refuses a fixture whose questions cannot be answered
from their audience, and `run --case two-source` with its cleanup on a scripted server.
No ClickHouse and no server."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import EXPECTED, comparable, load_example
from tests.knowledge_factory_scripted import (
    CURATOR,
    MODEL_WRITTEN,
    ORG,
    OWN,
    READS,
    REPORTER,
    REVIEWER,
    TEAM,
    ScriptedLoom,
    arguments,
    checks,
    cleanup,
    coded,
    follow_stages,
    garbled,
    lost,
    misses,
    not_routed,
    patched_example,
    read,
    run,
    scripted_server,
    stage,
    tokens,
)

GLOSSARY, PROCEDURES, PRIVATE = "metrics-glossary", "reporting-procedures", "hr-private"
NAMES = (GLOSSARY, PROCEDURES, PRIVATE)
CASE = "two-source"
MODULE = "knowledge_factory_two_source.py"
Change = Callable[[dict[str, Any], Path], None]
Holder = Callable[[dict[str, Any]], dict[str, Any]]


@pytest.fixture
def two_source() -> ModuleType:
    return load_example(MODULE)


def changed(two_source: ModuleType, tmp_path: Path, change: Change) -> Path:
    """The folder of a copy of the committed fixture with `change` applied."""
    folder = tmp_path / "two-source"
    shutil.copytree(two_source.CASE_FOLDER, folder)
    case = json.loads((folder / "case.json").read_text())
    change(case, folder)
    (folder / "case.json").write_text(json.dumps(case))
    return folder


def refused(two_source: ModuleType, tmp_path: Path, change: Change, named: str) -> None:
    """The fixture with `change` applied does not load, and the message holds `named`."""
    with pytest.raises(two_source.CaseError, match=re.escape(named)):
        two_source.load_case(changed(two_source, tmp_path, change))


def document(case: dict[str, Any], collection: int) -> dict[str, Any]:
    found: dict[str, Any] = case["collections"][collection]["documents"][0]
    return found


def requires(case: dict[str, Any], question: int = 0, part: int = 0) -> dict[str, Any]:
    found: dict[str, Any] = case["questions"][question]["parts"][part]["requires"]
    return found


def test_the_case_fixture_loads_and_names_its_required_citations(two_source: ModuleType) -> None:
    case = two_source.load_case(two_source.CASE_FOLDER)
    assert [c["name"] for c in case["collections"]] == [GLOSSARY, PROCEDURES, PRIVATE]
    documents = {d["id"]: (c["name"], d) for c in case["collections"] for d in c["documents"]}
    assert len(documents) == 3
    for _, held in documents.values():
        assert set(held) == {"id", "source_uri", "title", "file", "text"}
        assert held["text"] == (two_source.CASE_FOLDER / held["file"]).read_text()
        assert len(held["text"]) <= 2000
    files = ["case.json", "expected.json", *(held["file"] for _, held in documents.values())]
    assert sorted(f"two-source/{name}" for name in files) == sorted(two_source.FIXTURE_FILES)

    first, wider = case["questions"]
    assert (first["id"], first["audience"]) == ("weekly-report", [GLOSSARY, PROCEDURES])
    assert (wider["id"], wider["audience"]) == (
        "weekly-report-wider",
        [GLOSSARY, PROCEDURES, PRIVATE],
    )
    assert wider["parts"][:2] == first["parts"]
    needed = [(p["part"], p["requires"]["collection"]) for p in wider["parts"]]
    assert needed == [("definition", GLOSSARY), ("threshold", PROCEDURES), ("staffing", PRIVATE)]
    assert "who prepares" in wider["text"] and "who prepares" not in first["text"]
    for part in wider["parts"]:
        collection, held = documents[part["requires"]["document"]]
        assert collection == part["requires"]["collection"]
        # One whole line: a formatter that keeps line breaks never splits the quote.
        assert part["requires"]["quote"] in held["text"].splitlines()
        assert len(part["requires"]["quote"]) <= 300


def test_a_fixture_that_requires_a_document_outside_the_audience_is_refused(
    two_source: ModuleType, tmp_path: Path
) -> None:
    def outside(case: dict[str, Any], _: Path) -> None:
        requires(case).update(requires(case, question=1, part=2))

    refused(
        two_source,
        tmp_path,
        outside,
        "question 'weekly-report' requires the document 'staffing-note', "
        "which is outside its audience",
    )


@pytest.mark.parametrize("audience", [[GLOSSARY], [GLOSSARY, GLOSSARY]], ids=["one", "one twice"])
def test_a_fixture_with_one_audience_collection_is_refused(
    two_source: ModuleType, tmp_path: Path, audience: list[str]
) -> None:
    def narrowed(case: dict[str, Any], _: Path) -> None:
        case["questions"][0].update(audience=audience, parts=case["questions"][0]["parts"][:1])

    refused(two_source, tmp_path, narrowed, "question 'weekly-report' has fewer than two")


def test_a_fixture_without_a_collection_outside_the_audience_is_refused(
    two_source: ModuleType, tmp_path: Path
) -> None:
    def everyone(case: dict[str, Any], _: Path) -> None:
        case["questions"][0]["audience"] = [GLOSSARY, PROCEDURES, PRIVATE]

    refused(two_source, tmp_path, everyone, "no collection is outside the audience of the question")


def name_twice(case: dict[str, Any], _: Path) -> None:
    case["collections"][2]["name"] = GLOSSARY


def id_twice(case: dict[str, Any], _: Path) -> None:
    document(case, 2)["id"] = document(case, 0)["id"]


def no_file(_: dict[str, Any], folder: Path) -> None:
    (folder / "reporting-procedures.md").unlink()


def long_document(_: dict[str, Any], folder: Path) -> None:
    text = (folder / "reporting-procedures.md").read_text()
    (folder / "reporting-procedures.md").write_text(text.ljust(2001, "."))


def file_outside_the_folder(case: dict[str, Any], folder: Path) -> None:
    (folder.parent / "data-dictionary.md").write_text("The report counts accounts.\n")
    document(case, 1)["file"] = "../data-dictionary.md"


def file_by_full_path(case: dict[str, Any], folder: Path) -> None:
    document(case, 1)["file"] = str(folder / "reporting-procedures.md")


def two_documents(case: dict[str, Any], _: Path) -> None:
    case["collections"][2]["documents"].append({**document(case, 2), "id": "second-note"})


def long_quote(case: dict[str, Any], folder: Path) -> None:
    requires(case, part=1)["quote"] = "The report counts accounts. " * 11
    (folder / "reporting-procedures.md").write_text(requires(case, part=1)["quote"])


def absent_quote(case: dict[str, Any], _: Path) -> None:
    requires(case, part=1)["quote"] = requires(case, question=1, part=2)["quote"]


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (name_twice, "collection name 'metrics-glossary'"),
        (id_twice, "document id 'active-account-definition'"),
        (no_file, "the document 'weekly-report-rule' cannot be read"),
        (long_document, "the document 'weekly-report-rule' is longer than 2000 characters"),
        (
            file_outside_the_folder,
            "the document 'weekly-report-rule' names the file '../data-dictionary.md'",
        ),
        (file_by_full_path, "the document 'weekly-report-rule' names the file"),
        (two_documents, "the collection 'hr-private' holds 2 documents, not one"),
        (long_quote, "part 'threshold' of the question 'weekly-report' is longer than 300"),
        (absent_quote, "part 'threshold' of the question 'weekly-report' is not in the document"),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_a_collection_document_or_quote_that_breaks_a_rule_is_refused_by_name(
    two_source: ModuleType, tmp_path: Path, change: Change, named: str
) -> None:
    refused(two_source, tmp_path, change, named)


def unknown_audience(case: dict[str, Any], _: Path) -> None:
    case["questions"][1]["audience"].append("finance")


def unknown_collection(case: dict[str, Any], _: Path) -> None:
    requires(case)["collection"] = "finance"


def unknown_document(case: dict[str, Any], _: Path) -> None:
    requires(case)["document"] = "revenue-definition"


def another_collections_document(case: dict[str, Any], _: Path) -> None:
    requires(case)["document"] = document(case, 1)["id"]


def empty_quote(case: dict[str, Any], _: Path) -> None:
    requires(case)["quote"] = ""


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (unknown_audience, "question 'weekly-report-wider' names the audience 'finance'"),
        (unknown_collection, "question 'weekly-report' requires the collection 'finance'"),
        (unknown_document, "requires the document 'revenue-definition', which the case lacks"),
        (another_collections_document, "which the collection 'metrics-glossary' does not hold"),
        (empty_quote, "part 'definition' of the question 'weekly-report' lacks the field 'quote'"),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_a_requirement_the_case_cannot_meet_is_refused_by_name(
    two_source: ModuleType, tmp_path: Path, change: Change, named: str
) -> None:
    refused(two_source, tmp_path, change, named)


def test_a_document_and_a_quote_at_their_bounds_load(
    two_source: ModuleType, tmp_path: Path
) -> None:
    quote = "The report counts accounts. ".ljust(two_source.QUOTE_CHARS, "x")

    def at_the_bounds(case: dict[str, Any], folder: Path) -> None:
        for question in case["questions"]:
            question["parts"][1]["requires"]["quote"] = quote
        text = quote.ljust(two_source.DOCUMENT_CHARS, ".")
        (folder / "reporting-procedures.md").write_text(text)

    loaded = two_source.load_case(changed(two_source, tmp_path, at_the_bounds))
    assert len(document(loaded, 1)["text"]) == 2000 and len(quote) == 300


FIELDS: list[tuple[str, Holder]] = [
    *((name, lambda case: case) for name in ("collections", "questions")),
    *((name, lambda case: case["collections"][1]) for name in ("name", "documents")),
    *((name, lambda case: document(case, 1)) for name in ("id", "source_uri", "title", "file")),
    *((name, lambda case: case["questions"][1]) for name in ("id", "text", "audience", "parts")),
    *((name, lambda case: case["questions"][1]["parts"][2]) for name in ("part", "requires")),
    *((name, lambda case: requires(case, 1, 2)) for name in ("collection", "document", "quote")),
]


@pytest.mark.parametrize(
    ("name", "holder"), FIELDS, ids=[f"{i}-{n}" for i, (n, _) in enumerate(FIELDS)]
)
def test_a_case_that_lacks_a_field_is_refused_by_the_fields_name(
    two_source: ModuleType, tmp_path: Path, name: str, holder: Holder
) -> None:
    def without(case: dict[str, Any], _: Path) -> None:
        del holder(case)[name]

    refused(two_source, tmp_path, without, f"lacks the field '{name}'")


WRONG: list[tuple[str, Holder, Any]] = [
    ("quote", requires, 5),
    ("documents", lambda case: case["collections"][1], {"id": "weekly-report-rule"}),
    ("documents", lambda case: case["collections"][1], []),
    ("audience", lambda case: case["questions"][1], GLOSSARY),
    ("audience", lambda case: case["questions"][1], []),
    ("parts", lambda case: case["questions"][1], []),
    ("requires", lambda case: case["questions"][1]["parts"][2], [GLOSSARY]),
]


@pytest.mark.parametrize(
    ("name", "holder", "value"), WRONG, ids=[f"{i}-{n}" for i, (n, _, _) in enumerate(WRONG)]
)
def test_a_field_of_another_type_or_an_empty_list_is_refused_by_the_fields_name(
    two_source: ModuleType, tmp_path: Path, name: str, holder: Holder, value: Any
) -> None:
    def replaced(case: dict[str, Any], _: Path) -> None:
        holder(case)[name] = value

    refused(two_source, tmp_path, replaced, f"lacks the field '{name}'")


@pytest.mark.parametrize(
    ("text", "named"),
    [
        (None, "case.json: cannot be read (FileNotFoundError)"),
        ("{", "case.json: cannot be read (JSONDecodeError)"),
        ("[]", "case.json: the case lacks the field 'collections'"),
    ],
    ids=["missing", "not JSON", "not an object"],
)
def test_a_case_file_that_is_missing_or_malformed_is_refused(
    two_source: ModuleType, tmp_path: Path, text: str | None, named: str
) -> None:
    if text is not None:
        (tmp_path / "case.json").write_text(text)
    with pytest.raises(two_source.CaseError, match=re.escape(named)):
        two_source.load_case(tmp_path)


def test_each_required_quote_is_in_one_document_only(two_source: ModuleType) -> None:
    case = two_source.load_case(two_source.CASE_FOLDER)
    texts = {c["name"]: c["documents"][0]["text"] for c in case["collections"]}
    for part in case["questions"][1]["parts"]:
        holders = [name for name, text in texts.items() if part["requires"]["quote"] in text]
        assert holders == [part["requires"]["collection"]], part["part"]


def test_each_document_of_the_audience_reads_as_relevant_on_its_own(two_source: ModuleType) -> None:
    case = two_source.load_case(two_source.CASE_FOLDER)
    texts = {c["name"]: c["documents"][0]["text"].lower() for c in case["collections"]}
    for name in case["questions"][0]["audience"]:
        assert "active account" in texts[name] and "weekly account report" in texts[name], name


# ---- `run --case two-source` on a scripted server ------------------------------------------

SETUP, CLEANUP = "setup", "cleanup"
CREATE, LIST, DELETE = "collection.create", "collection.list", "collection.delete"
LOAD, GRANT, GET = "knowledge.upsert", "grants.create", "knowledge.get"
WRITES = (CREATE, LOAD, GRANT)
Fault = Callable[[ScriptedLoom], Any]


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


@pytest.fixture
def server(kf: ModuleType, monkeypatch: pytest.MonkeyPatch) -> ScriptedLoom:
    loom = scripted_server(monkeypatch)
    follow_stages(kf, loom, monkeypatch)
    return loom


async def run_case(kf: ModuleType, path: Path) -> tuple[int, dict[str, Any]]:
    return await run(kf, path, case=CASE)


async def clean(kf: ModuleType, loom: ScriptedLoom, path: Path) -> int:
    """`cleanup`, whose calls the script names under the stage `cleanup`."""
    loom.stage = CLEANUP
    return await cleanup(kf, path)


def named(result: dict[str, Any]) -> list[str]:
    """The collections a run of `result`'s id creates for the fixture, in order."""
    return [f"col-kf-{result['run']['id']}-{name}" for name in NAMES]


def sent(loom: ScriptedLoom, op: str) -> list[str]:
    """The namespace each call of `op` named."""
    return [call["body"]["namespace"] for call in loom.ops(op)]


def answered(**body: Any) -> Fault:
    """Scripted after a call: the server did what it asked and answers `body`."""
    return lambda loom: httpx.Response(200, json=body)


def last(loom: ScriptedLoom) -> str:
    """The namespace the call being answered names."""
    return str(loom.calls[-1]["body"]["namespace"])


async def test_setup_creates_three_collections_with_the_marker_and_grants_the_reader(
    kf: ModuleType, two_source: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    want = named(result)
    assert result["run"]["collections"] == want
    # The reviewer creates each one under the run's own name, with the marker and nothing else.
    creates = server.ops(CREATE)
    assert [(c["subject"], c["body"]["namespace"]) for c in creates] == [
        (REVIEWER, n) for n in want
    ]
    about = f"Knowledge factory example run {result['run']['marker']}"
    for call in creates:
        assert call["body"]["description"] == about
        assert not {"title", "parent", "derive_name"} & set(call["body"])
    # Each document goes into its own collection.
    case = two_source.load_case(two_source.CASE_FOLDER)
    documents = [collection["documents"][0] for collection in case["collections"]]
    loads = server.ops(LOAD)
    assert [call["subject"] for call in loads] == [REVIEWER] * 3
    for call, name, document in zip(loads, want, documents, strict=True):
        body = {field: call["body"][field] for field in ("source_uri", "title", "content")}
        assert call["body"]["namespace"] == name
        assert body == {
            **{f: document[f] for f in ("source_uri", "title")},
            "content": document["text"],
        }
    # The reader is the reporter's subject, and its grant is `viewer`.
    grants = [
        (c["subject"], c["body"]["namespace"], c["body"]["subject"]) for c in server.ops(GRANT)
    ]
    assert grants == [(REVIEWER, name, REPORTER) for name in want]
    assert [c["body"]["role"] for c in server.ops(GRANT)] == ["viewer"] * 3
    for name in want:
        assert server.state["grants"][name] == {REVIEWER: "admin", REPORTER: "viewer"}
    # The reader reads each document, the third collection's included.
    assert sent(server, GET) == want and {c["subject"] for c in server.ops(GET)} == {REPORTER}
    held = server.state["documents"]
    assert stage(result, SETUP)["sources"] == [
        {
            "name": fixture_name,
            "namespace": name,
            "doc_id": held[f"{name}|{document['source_uri']}"]["doc_id"],
            "revision": 1,
        }
        for fixture_name, name, document in zip(NAMES, want, documents, strict=True)
    ]
    expected = json.loads((kf.FIXTURE / EXPECTED[CASE]).read_text())
    assert comparable(result, CASE) == expected["result"]
    assert [entry["stage"] for entry in result["stages"]] == ["preflight", SETUP]
    assert (result["case"], result["stages_selected"]) == (CASE, [])


async def test_a_name_is_in_the_result_file_before_its_create_is_sent(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    seen: list[tuple[str, list[str]]] = []

    def arrived(loom: ScriptedLoom) -> None:
        seen.append((last(loom), read(path)["run"]["collections"]))

    for number in (1, 2, 3):
        server.script[(SETUP, CREATE, number)] = arrived
    _, result = await run_case(kf, path)
    want = named(result)
    assert seen == [(name, want[: index + 1]) for index, name in enumerate(want)]


async def test_a_create_that_answers_created_false_fails_setup_and_is_not_deleted(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    # The collection exists, with the run's marker, and the answer says the run did not
    # create it.
    server.script[(SETUP, CREATE, 2)] = lambda loom: httpx.Response(
        200, json={"namespace": last(loom), "parent": "", "created": False, "title": ""}
    )
    code, result = await run_case(kf, path)
    first, second, _ = named(result)
    setup = stage(result, SETUP)
    assert code == 1 and setup["status"] == "failed"
    assert setup["detail"] == f"collection_name_in_use: {PROCEDURES}"
    failed = [check for check in result["checks"] if not check["passed"]]
    assert [(check["name"], check["detail"]) for check in failed] == [
        ("reporting_procedures_collection_created_with_the_marker", "collection_name_in_use")
    ]
    # The run never adopts it: the name leaves the list, and `cleanup` sends no delete.
    assert result["run"]["collections"] == [first] and len(server.ops(CREATE)) == 2
    assert await clean(kf, server, path) == 0
    assert sent(server, DELETE) == [first] and set(server.state["collections"]) == {second}


async def test_a_name_the_server_says_was_used_fails_setup_with_collection_name_in_use(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[(SETUP, CREATE, 1)] = coded(409, "COLLECTION_NAME_TAKEN")
    code, result = await run_case(kf, tmp_path / "result.json")
    setup = stage(result, SETUP)
    assert code == 1 and setup["status"] == "failed"
    assert setup["detail"].startswith("collection_name_in_use")
    assert setup["request_id"] == server.ops(CREATE)[0]["request_id"]
    assert checks(result)["metrics_glossary_collection_created_with_the_marker"] is False
    assert result["run"]["collections"] == [] and len(server.ops(CREATE)) == 1
    assert not server.ops(LOAD) and not server.ops(GRANT)


@pytest.mark.parametrize("ended", ["passed", "failed"])
async def test_a_run_of_another_case_reads_the_loop_entries_not_exercised_and_qualified_null(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    ended: str,
) -> None:
    if ended == "failed":
        server.script[(SETUP, GRANT, 3)] = coded(503, "BACKEND_UNAVAILABLE")
    code, result = await run_case(kf, tmp_path / "result.json")
    assert (code, result["status"]) == (kf.EXIT[ended], ended)
    assert result["coverage"] == kf.coverage(CASE, []) and list(result["coverage"]) == list(
        kf.COVERAGE
    )
    for name, entry in result["coverage"].items():
        declared = kf.COVERAGE[name]
        needs = "--case correction" if "by" in declared else declared["needs"]
        assert entry == {**entry, "exercised": False, "needs": needs} and "by" not in entry, name
    assert any(entry["needs"] == "--case correction" for entry in result["coverage"].values())
    assert result["qualified"] is None and kf.qualified({**result, "status": "passed"}) is None
    *_, counted, said = capsys.readouterr().err.splitlines()
    assert counted == "0 of 23 coverage entries exercised"
    assert said == f"case two-source: {ended}; qualified is read from a default run"


def test_an_entry_names_a_flag_only_when_the_registry_has_that_case_or_stage(
    kf: ModuleType,
) -> None:
    flags = {f"--case {name}" for name in kf.CASES}
    for name, entry in kf.COVERAGE.items():
        # One of the two: the flag that runs its checks, or the word for what is not built.
        assert ("by" in entry) != ("needs" in entry), name
        assert entry.get("by", "--case correction") in flags, name
        assert entry.get("needs", "a_word") and entry["kind"] and "exercised" not in entry, name
    assert kf.CASES[kf.DEFAULT_CASE].stages == kf.STAGES and not kf.CASES[kf.DEFAULT_CASE].module
    assert kf.CASES[CASE].stages == ("preflight", SETUP) and kf.CASES[CASE].module == MODULE
    # Every stage of a case with a module is a coroutine of that module, preflight aside.
    module = kf.sibling(MODULE)
    assert all(callable(getattr(module, name)) for name in kf.CASES[CASE].stages[1:])


async def test_a_case_that_does_not_exist_is_refused_with_the_valid_names(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    typed = tokens()["curator"]
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", *arguments(path), *names, "--case", typed])
    printed = capsys.readouterr()
    assert stopped.value.code == 2 and not server.calls and not path.exists()
    assert printed.err.splitlines()[-1].endswith(
        "argument --case: not a case; valid: correction, two-source"
    )
    # The word typed may be a token: no stream holds it.
    assert typed not in printed.err + printed.out


async def test_help_lists_each_case_with_its_stages(
    kf: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def loaded(file_name: str) -> ModuleType:
        raise AssertionError(f"the help loaded {file_name}")

    monkeypatch.setattr(kf, "sibling", loaded)
    with pytest.raises(SystemExit) as stopped:
        await kf.main(["run", "--help"])
    printed = capsys.readouterr().out
    assert stopped.value.code == 0 and "--case" in printed
    for name, case in kf.CASES.items():
        assert f"  {name}: {case.line}\n    stages: {', '.join(case.stages)}" in printed
    assert "two-source: a report that needs two collections" in printed
    assert "stages: preflight, setup\n" in printed


@pytest.mark.parametrize("status,code", [("failed", 1), ("not_ready", 3), ("unavailable", 4)])
async def test_a_stop_raised_in_a_sibling_ends_the_run_with_its_status(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    code: int,
) -> None:
    async def stop(run: Any) -> None:
        # The entry's class, taken from the run: the module imports no entry.
        assert run.Stop is kf.Stop and run.Answer is kf.Answer
        raise run.Stop(status, "stopped by the test", "request-1")

    monkeypatch.setattr(kf.sibling(MODULE), SETUP, stop)
    ended, result = await run_case(kf, tmp_path / "result.json")
    setup = stage(result, SETUP)
    assert (ended, result["status"]) == (code, status)
    assert (setup["status"], setup["detail"]) == (status, "stopped by the test")
    assert setup["request_id"] == "request-1"
    # Preflight is the entry's in every case, and it ran.
    assert stage(result, "preflight")["status"] == "passed"


async def test_a_fixture_the_loader_refuses_ends_not_ready_before_any_call_that_writes(
    kf: ModuleType,
    two_source: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def everyone(case: dict[str, Any], _: Path) -> None:
        case["questions"][0]["audience"] = list(NAMES)

    folder = changed(two_source, tmp_path, everyone)
    monkeypatch.setattr(kf.sibling(MODULE), "CASE_FOLDER", folder)
    with pytest.raises(two_source.CaseError) as refused_case:
        two_source.load_case(folder)
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 3 and result["status"] == "not_ready"
    assert stage(result, "preflight")["misses"] == [
        {"kind": "fixture", "what": "two-source/case.json", "detail": str(refused_case.value)}
    ]
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert not server.ops("memory.definitions.list")
    # The default case's files are not read for this case, and its own fixture is not
    # read for the default case.
    assert (await run(kf, tmp_path / "default.json"))[0] == 0


# ---- cleanup of the collections ------------------------------------------------------------


async def test_cleanup_deletes_exactly_the_marked_collections_the_result_names(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    want = named(result)
    marked = f"Knowledge factory example run {result['run']['marker']}"
    # A fourth collection with the run's marker, and one without: the file names neither.
    others = {f"col-kf-{result['run']['id']}-another": marked, "col-kf-unmarked": ""}
    for name, description in others.items():
        server.state["collections"][name] = {"creator": REVIEWER, "description": description}
        server.state["grants"][name] = {REVIEWER: "admin"}
    assert await clean(kf, server, path) == 0
    record = read(path)
    assert sent(server, DELETE) == want and {c["subject"] for c in server.ops(DELETE)} == {REVIEWER}
    assert set(server.state["collections"]) == set(others)
    assert not server.state["documents"]
    deleted = [entry for entry in record["erasures"] if entry.get("kind") == "collection"]
    assert [entry["namespace"] for entry in deleted] == want
    for entry in deleted:
        assert set(entry) == {"namespace", "kind", "erasure_id", "status", "residue_count"}
        assert (entry["status"], entry["residue_count"]) == ("completed", None) and entry[
            "erasure_id"
        ]
    # The namespaces are then erased as after a default run.
    erased = [entry for entry in record["erasures"] if "kind" not in entry]
    assert [entry["namespace"] for entry in erased] == [TEAM, OWN]
    assert record["cleanup"] == "completed"
    remains = record["remains"]
    assert remains[2] == f"the names of the deleted collections {', '.join(want)}: never used again"
    assert all(entry["erasure_id"] in remains[-1] for entry in record["erasures"])
    assert f"{TEAM}, {OWN}" in remains[0] and not any(name in remains[0] for name in want)
    assert "replay cache" in capsys.readouterr().err


async def test_cleanup_refuses_a_collection_without_the_runs_marker(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    second = named(result)[1]
    server.state["collections"][second]["description"] = "Another team's collection"
    capsys.readouterr()
    assert await clean(kf, server, path) == 3
    said = capsys.readouterr().err
    assert f"cleanup: refused: {second} does not carry the marker" in said
    assert not server.ops(DELETE) and not server.ops("erasure.request")
    assert read(path)["cleanup"] == "not_run" and len(server.state["collections"]) == 3


async def test_cleanup_fails_when_a_collection_the_run_created_is_absent(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    first, second, third = named(result)
    # Another caller removed it: no read of the example shows that its content is erased.
    del server.state["collections"][second], server.state["grants"][second]
    capsys.readouterr()
    assert await clean(kf, server, path) == 1
    assert f"{second}: absent, though the run created it: not deleted" in capsys.readouterr().err
    record = read(path)
    assert record["cleanup"] == "failed" and sent(server, DELETE) == [first, third]
    assert second not in [entry["namespace"] for entry in record["erasures"]]


@pytest.mark.parametrize("deleted", [True, False], ids=["the delete ran", "the delete did not run"])
async def test_a_lost_delete_answer_is_settled_by_the_list_and_never_resent(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    deleted: bool,
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    first, second, third = named(result)
    # After the server acted, or before it did: no answer arrives either way.
    error = httpx.ReadError("the connection closed before the response")
    server.script[(CLEANUP, DELETE, 2)] = lost if deleted else error
    capsys.readouterr()
    assert await clean(kf, server, path) == 1
    said = capsys.readouterr().err
    record = read(path)
    entry = next(e for e in record["erasures"] if e["namespace"] == second)
    assert (entry["kind"], entry["erasure_id"], entry["residue_count"]) == ("collection", "", None)
    assert entry["status"] == ("not_read" if deleted else "requested")
    assert (second in server.state["collections"]) != deleted
    gone = f"{second}: gone from collection.list; no token of the example reads its erasure"
    kept = f"{second}: collection.list still shows it and no delete is sent again"
    assert (gone in said) == deleted and (kept in said) != deleted
    assert record["cleanup"] == "failed" and sent(server, DELETE) == [first, second, third]
    # A collection that is gone has spent its name, with or without an erasure id; the
    # ledger rows named are the ones the file holds an id for.
    spent = [first, second, third] if deleted else [first, third]
    line = f"the names of the deleted collections {', '.join(spent)}: never used again"
    assert line in record["remains"]
    ids = [e["erasure_id"] for e in record["erasures"] if e["erasure_id"]]
    assert record["remains"][-1] == f"the erasure ledger rows {', '.join(ids)}"

    # A later pass sends no delete for it, and the pass still does not read as completed.
    assert await clean(kf, server, path) == 1
    assert sent(server, DELETE) == [first, second, third]
    assert next(e for e in read(path)["erasures"] if e["namespace"] == second) == entry
    # With its entry removed, as the message says, the delete is sent again.
    if not deleted:
        record = read(path)
        record["erasures"].remove(entry)
        path.write_text(json.dumps(record))
        assert await clean(kf, server, path) == 0
        assert sent(server, DELETE) == [first, second, third, second]
        assert read(path)["cleanup"] == "completed" and not server.state["collections"]


async def test_remains_names_no_ledger_row_when_no_erasure_holds_an_id(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    first = named(result)[0]
    # The first delete ran and its answer was lost; the second is refused, which ends the pass.
    server.script[(CLEANUP, DELETE, 1)] = lost
    server.script[(CLEANUP, DELETE, 2)] = coded(403, "AUTH_INSUFFICIENT")
    assert await clean(kf, server, path) == 1
    remains = read(path)["remains"]
    assert remains[0] == f"the names of the deleted collections {first}: never used again"
    assert not any("ledger" in line for line in remains)


@pytest.mark.parametrize("status", ["failed", "in_progress"])
async def test_a_failed_or_unfinished_collection_erasure_ends_cleanup_failed_with_its_id(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: str,
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    second = named(result)[1]
    answer = {"namespace": second, "deleted": True, "erasure_id": "erasure-2"}
    server.script[(CLEANUP, DELETE, 2)] = answered(**answer, erasure_status=status)
    capsys.readouterr()
    assert await clean(kf, server, path) == 1
    record = read(path)
    entry = next(e for e in record["erasures"] if e["namespace"] == second)
    assert (entry["erasure_id"], entry["status"]) == ("erasure-2", status)
    assert record["cleanup"] == "failed"
    assert f"{second}: collection erasure erasure-2 {status}" in capsys.readouterr().err
    # The other collections and both namespaces are still removed, and nothing is resent.
    assert len(record["erasures"]) == 5 and len(server.ops(DELETE)) == 3
    assert await clean(kf, server, path) == 1 and len(server.ops(DELETE)) == 3


async def test_a_refused_delete_leaves_no_entry_and_fails_the_pass(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    first = named(result)[0]
    server.script[(CLEANUP, DELETE, 1)] = coded(403, "AUTH_INSUFFICIENT")
    assert await clean(kf, server, path) == 1
    record = read(path)
    assert record["erasures"] == [] and record["cleanup"] == "failed"
    # The server deleted nothing, so a later pass sends the delete again.
    assert await clean(kf, server, path) == 0
    assert sent(server, DELETE)[:2] == [first, first] and not server.state["collections"]


async def test_cleanup_twice_deletes_once(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    assert await clean(kf, server, path) == 0
    first = read(path)
    calls = len(server.calls)
    assert await clean(kf, server, path) == 0
    assert sent(server, DELETE) == named(result) and len(server.ops("erasure.request")) == 2
    assert read(path)["erasures"] == first["erasures"] and read(path)["cleanup"] == "completed"
    # The second pass reads the two namespace erasures and nothing of the collections.
    assert {call["op"] for call in server.calls[calls:]} == {"erasure.status"}


async def test_cleanup_reads_the_collection_list_to_its_end(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.page = 1
    path = tmp_path / "result.json"
    code, result = await run_case(kf, path)
    assert code == 0
    # The reader's list of three takes three pages, each asked for with the cursor before.
    pages = [call["body"].get("cursor") for call in server.ops(LIST, REPORTER)]
    assert pages == [None, *sorted(named(result))[:2]]
    # The cleanup pages the reviewer's list the same way, and finds all three.
    read_before = len(server.ops(LIST, REVIEWER))
    assert await clean(kf, server, path) == 0 and not server.state["collections"]
    cursors = [call["body"].get("cursor") for call in server.ops(LIST, REVIEWER)[read_before:]]
    assert cursors == [None, *sorted(named(result))[:2]]


# ---- what every module of the example keeps --------------------------------------------------


def faults() -> list[tuple[str, tuple[str, str, int], Fault, set[str]]]:
    """What the server gets wrong, as the call it is scripted after, and the checks that
    must fail on it."""

    def untag(namespace: str) -> Fault:
        return lambda loom: loom.state["namespaces"][namespace].update(tags=[])

    def undescribe(loom: ScriptedLoom) -> None:
        loom.state["collections"][last(loom)]["description"] = ""

    def renumber(loom: ScriptedLoom) -> None:
        key = next(key for key in loom.state["documents"] if key.startswith(last(loom) + "|"))
        loom.state["documents"][key]["doc_id"] = "another-document"

    out: list[tuple[str, tuple[str, str, int], Fault, set[str]]] = [
        (
            "a writer's read of the definitions list is admitted",
            ("preflight", "namespace.get", 1),
            lambda loom: loom.wrong.add("memory.definitions.list"),
            {
                "curator_definitions_list_refused",
                "reporter_definitions_list_refused",
                "preflight_found_no_miss",
            },
        ),
        (
            "the reporter's namespace keeps no marker",
            (SETUP, "namespace.register", 1),
            untag(OWN),
            {"reporter_namespace_registered_with_the_marker"},
        ),
        (
            "the curator holds a grant on the reporter's namespace",
            (SETUP, "namespace.register", 1),
            lambda loom: loom.state["grants"][OWN].update({CURATOR: "viewer"}),
            {
                "reporter_holds_the_only_grant_on_its_namespace",
                "curator_reporter_namespace_refused",
            },
        ),
        (
            "the team namespace keeps no marker",
            (SETUP, "namespace.register", 2),
            untag(TEAM),
            {"reviewer_namespace_registered_with_the_marker"},
        ),
        (
            "the reader's last grant is not kept",
            (SETUP, GRANT, 3),
            lambda loom: loom.state["grants"][last(loom)].pop(REPORTER),
            {"reader_lists_the_three_collections"},
        ),
        (
            "the reader is served another document",
            (SETUP, LOAD, 2),
            renumber,
            {"reader_reads_each_document"},
        ),
    ]
    for number, name in enumerate(NAMES, start=1):
        label = name.replace("-", "_")
        out += [
            (
                f"the collection {name} keeps no description",
                (SETUP, CREATE, number),
                undescribe,
                {f"{label}_collection_created_with_the_marker"},
            ),
            (
                f"the load into {name} answers no document id",
                (SETUP, LOAD, number),
                answered(chunks_created=1),
                {f"{label}_document_loaded"},
            ),
            (
                f"the grant on {name} answers another role",
                (SETUP, GRANT, number),
                answered(role="writer"),
                {f"{label}_reader_granted_viewer"},
            ),
        ]
    return out


FAULTS = faults()


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_two_source_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    fault: str,
    after: tuple[str, str, int],
    change: Fault,
    failing: set[str],
) -> None:
    server.script[after] = change
    code, result = await run_case(kf, tmp_path / "result.json")
    failed = {name for name, passed in checks(result).items() if not passed}
    assert failing <= failed, fault
    stages = {check["stage"] for check in result["checks"] if check["name"] in failing}
    # A miss of preflight is the operator's to fix; a check that fails later fails the run.
    ended = ("not_ready", 3) if stages == {"preflight"} else ("failed", 1)
    assert [(stage(result, name)["status"], code) for name in stages] == [ended]


def test_every_check_of_the_two_source_expected_result_has_a_fault(kf: ModuleType) -> None:
    expected = json.loads((kf.FIXTURE / EXPECTED[CASE]).read_text())
    checked = {check["name"] for check in expected["result"]["checks"]}
    assert set().union(*(failing for *_, failing in FAULTS)) == checked
    assert all(check["passed"] for check in expected["result"]["checks"])


async def test_every_op_two_source_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    server.page = 2
    await run_case(kf, path)
    # The cleanup reads the ledger, its one other op, when a request gets no answer.
    server.script[("erasure.request", 1)] = lost
    await clean(kf, server, path)
    needs = {**kf.SHARED_NEEDS, **kf.sibling(MODULE).NEEDS}
    called = {call["op"] for call in server.calls}
    assert called - {"ops.capabilities"} == set(needs)
    identity = set(server.ops("namespace.list_mine")[0]["body"])
    for op, fields in needs.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
        # Every field a call sends beside the identity is one preflight asked for.
        for call in server.ops(op):
            assert set(call["body"]) - identity <= set(fields), op
    # The module names its ops in the form of the entry's, and the probe asked for them.
    probed = server.ops("ops.capabilities")
    assert probed and set(kf.sibling(MODULE).NEEDS) == {CREATE, LIST, DELETE, GRANT, LOAD, GET}


async def test_every_call_of_two_source_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    _, result = await run_case(kf, path)
    await clean(kf, server, path)
    scopes = {TEAM, OWN, *named(result)}
    for call in server.calls:
        body, op = call["body"], call["op"]
        if op == "ops.capabilities":
            continue
        assert (body["org"], body["user_id"], body["session_id"]) == (ORG, "-", "-"), op
        assert body["namespace"] in scopes, op
        # An erasure names its scope apart from the identity.
        assert body.get("scope_value", TEAM) in (TEAM, OWN), op
    # A collection is named only by the reviewer, who created it, and by the reader.
    for name in named(result):
        subjects = {
            call["subject"] for call in server.calls if call["body"].get("namespace") == name
        }
        assert subjects == {REVIEWER, REPORTER}


async def test_two_source_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    await run_case(kf, path)
    await clean(kf, server, path)
    needs = {**kf.SHARED_NEEDS, **kf.sibling(MODULE).NEEDS}
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(needs))
    # The setup searches nothing: a search of this case sends the entry's `SEARCH` fields.
    assert not server.ops("memory.search") and "memory.search" not in needs
    assert (kf.SEARCH["rerank"], kf.SEARCH["retrieval_budget"]) == ("none", "fast")


def lacking() -> list[tuple[str, str]]:
    needs = load_example(MODULE).NEEDS
    return [(op, "") for op in needs] + [
        (op, name) for op, names in needs.items() for name in names
    ]


@pytest.mark.parametrize(
    "op,name", lacking(), ids=[f"{op} {name}".strip() for op, name in lacking()]
)
async def test_an_op_or_field_of_two_source_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str, name: str
) -> None:
    if name:
        server.lacks_fields.add((op, name))
    else:
        server.lacks_ops.add(op)
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 4 and result["status"] == "unavailable"
    assert misses(result) == {("field", f"{op}.{name}") if name else ("op", op)}
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert stage(result, SETUP)["status"] == "not_run" and "collections" not in result["run"]


@pytest.mark.parametrize("op", [CREATE, LIST, LOAD, GRANT, GET])
async def test_an_op_of_two_source_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str
) -> None:
    path = tmp_path / "result.json"
    server.script[(SETUP, op, 2)] = not_routed()
    code, result = await run_case(kf, path)
    setup = stage(result, SETUP)
    assert code == 4 and (result["status"], setup["status"]) == ("unavailable", "unavailable")
    assert setup["detail"].startswith(f"{op} as ") and setup["detail"].endswith("404")
    # The file lists every namespace and collection the run created, for `cleanup`.
    assert set(server.state["collections"]) <= set(result["run"]["collections"])
    assert set(server.state["namespaces"]) == {
        result["run"][f"{n}_namespace"] for n in ("team", "reporter")
    }
    assert server.state["collections"]
    assert await clean(kf, server, path) == 0
    assert not server.state["collections"] and not server.state["documents"]
    assert len(server.ops("erasure.request")) == 2


async def test_the_default_run_passes_when_only_an_op_of_two_source_is_missing(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    only = set(kf.sibling(MODULE).NEEDS) - set(kf.NEEDS)
    assert only == {CREATE, LIST, DELETE, GRANT}
    server.lacks_ops |= only
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_two_source_passes_when_only_an_op_of_the_default_loop_is_missing(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    only = set(kf.NEEDS) - set(kf.SHARED_NEEDS) - set(kf.sibling(MODULE).NEEDS)
    assert {"memory.set", "memory.promote", "run.begin"} <= only
    server.lacks_ops |= only
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_two_source_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def reviewer_lags(loom: ScriptedLoom) -> None:
        loom.lag(REVIEWER, LIST, 1)

    def reader_lags(loom: ScriptedLoom) -> None:
        # The reader's list does not show the last grant yet, and its first read of a
        # document reaches a replica that holds none.
        loom.lag(REPORTER, LIST, 1)
        loom.lagging[(REPORTER, GET)] = [{**loom.state, "documents": {}}, 1]

    for number in (1, 2, 3):
        server.script[(SETUP, CREATE, number)] = reviewer_lags
    # The first call a grant admits reaches a process that does not hold the grant yet
    # and is refused for the caller's role: the load and the grant after the first
    # create, and the reader's first read of a document.
    for op in (LOAD, GRANT, GET):
        server.script[(SETUP, op, 1)] = coded(403, "AUTH_INSUFFICIENT")
    # The third grant is the fourth sent: the first one was refused once.
    server.script[(SETUP, GRANT, 4)] = reader_lags
    code, result = await run_case(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert all(reads == 0 for _, reads in server.lagging.values())
    # One more read than a server without the lag takes, for each write that lagged.
    assert len(server.ops(LIST, REVIEWER)) == 6 and len(server.ops(LIST, REPORTER)) == 2
    # One more call for each refusal, and the reader's read that found no document.
    assert len(server.ops(LOAD)) == 4 and len(server.ops(GRANT)) == 4
    assert len(server.ops(GET)) == 5
    assert len(server.state["documents"]) == 3


@pytest.mark.parametrize("op", [LOAD, GRANT, GET])
async def test_a_refusal_for_the_callers_role_that_stays_fails_setup_when_the_wait_is_spent(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str
) -> None:
    path = tmp_path / "result.json"
    for number in range(1, kf.VISIBILITY_READS + 1):
        server.script[(SETUP, op, number)] = coded(403, "AUTH_INSUFFICIENT")
    code, result = await run_case(kf, path)
    setup = stage(result, SETUP)
    assert code == 1 and setup["status"] == "failed"
    if op == GET:
        # The reader goes on to the other two documents, and the check names the miss.
        assert len(server.ops(op)) == kf.VISIBILITY_READS + 2
        assert checks(result)["reader_reads_each_document"] is False
    else:
        assert len(server.ops(op)) == kf.VISIBILITY_READS
        assert setup["detail"] == f"{op} as reviewer: 403 AUTH_INSUFFICIENT"
    assert await clean(kf, server, path) == 0
    assert not server.state["collections"] and not server.state["documents"]


@pytest.mark.parametrize("op", WRITES)
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_two_source_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, op: str, how: str
) -> None:
    path = tmp_path / "result.json"
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[(SETUP, op, 1)] = ends[how]
    code, result = await run_case(kf, path)
    setup = stage(result, SETUP)
    assert code == 1 and setup["status"] == "failed" and len(server.ops(op)) == 1
    assert setup["detail"].startswith(f"{op} as reviewer")
    # The name stays listed: the collection may exist.
    assert result["run"]["collections"] == named(result)[:1]
    assert await clean(kf, server, path) == 0
    assert not server.state["collections"] and not server.state["documents"]


def fresh(kf: ModuleType, patch: pytest.MonkeyPatch) -> ScriptedLoom:
    loom = scripted_server(patch)
    follow_stages(kf, loom, patch)
    return loom


async def test_a_failure_at_each_call_of_two_source_leaves_a_result_cleanup_can_finish(
    kf: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch)
        code, _ = await run_case(kf, tmp_path / "passing.json")
        assert code == 0
    # Each call of a passing run, as the script names it: its stage, its op and its number.
    each: list[tuple[str, str, int]] = []
    for call in passing.calls:
        key = (call["stage"], call["op"])
        each.append((*key, 1 + sum(1 for found in each if found[:2] == key)))
    assert len(each) == len(set(each)) > 30
    for number, failing in enumerate(each):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch)
            loom.script[failing] = coded(503, "BACKEND_UNAVAILABLE")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_case(kf, path)
            assert code != 0 and result["status"] != "passed", failing
            assert set(loom.state["collections"]) <= set(result["run"].get("collections", []))
            assert await clean(kf, loom, path) == 0, failing
            assert read(path)["cleanup"] == "completed", failing
            assert not loom.state["collections"] and not loom.state["documents"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_two_source(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_case(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err


# ---- stress: a run stopped after each write --------------------------------------------------


@pytest.mark.parametrize("op", WRITES)
@pytest.mark.parametrize("number", [1, 2, 3])
async def test_cleanup_after_a_stop_at_each_create_load_and_grant(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    op: str,
    number: int,
) -> None:
    send = kf.Factory.send
    answered_writes: list[str] = []

    async def stopping(self: Any, role: str, name: str, /, **fields: Any) -> Any:
        # The run stops once the write answered: no later call is sent.
        if answered_writes.count(op) == number:
            raise kf.Stop("failed", "stopped by the test")
        answer = await send(self, role, name, **fields)
        answered_writes.append(name)
        return answer

    monkeypatch.setattr(kf.Factory, "send", stopping)
    path = tmp_path / "result.json"
    code, result = await run_case(kf, path)
    assert code == 1 and stage(result, SETUP)["detail"] == "stopped by the test"
    existing = sorted(server.state["collections"])
    assert len(existing) == number and existing == sorted(named(result)[:number])
    capsys.readouterr()

    assert await clean(kf, server, path) == 0
    record = read(path)
    assert record["cleanup"] == "completed"
    # What exists is removed, and a name whose create was never sent is reported absent.
    assert sorted(sent(server, DELETE)) == existing
    assert not server.state["collections"] and not server.state["documents"]
    never_created = [name for name in result["run"]["collections"] if name not in existing]
    assert len(never_created) == (1 if op == GRANT and number < 3 else 0)
    said = capsys.readouterr().err
    for name in never_created:
        assert f"{name}: absent, nothing to delete" in said
