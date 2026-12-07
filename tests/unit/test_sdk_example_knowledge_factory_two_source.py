"""Unit tests of the two-source reporting case of the knowledge factory example: the
committed fixture, and the loader that refuses a fixture whose questions cannot be answered
from their audience. No ClickHouse and no server."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.knowledge_factory_example import load_example

GLOSSARY, PROCEDURES, PRIVATE = "metrics-glossary", "reporting-procedures", "hr-private"
Change = Callable[[dict[str, Any], Path], None]
Holder = Callable[[dict[str, Any]], dict[str, Any]]


@pytest.fixture
def two_source() -> ModuleType:
    return load_example("knowledge_factory_two_source.py")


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
    files = ["case.json", *(held["file"] for _, held in documents.values())]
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
