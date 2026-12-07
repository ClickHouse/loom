"""The two-source reporting case of the knowledge factory example: a question whose answer
needs the metric definition of one collection and the rule of another, and a third
collection that is outside the first question's audience. `load_case` reads the case and
refuses one whose questions cannot be answered from their audience.

The case is `knowledge_factory_fixture/two-source/case.json` and the documents beside it.
Another harness can read `case.json` as it stands.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CASE_FOLDER = Path(__file__).resolve().parent / "knowledge_factory_fixture" / "two-source"
# Relative to `knowledge_factory_fixture/`, as the entry lists its own files.
FIXTURE_FILES = (
    "two-source/case.json",
    "two-source/metrics-glossary.md",
    "two-source/reporting-procedures.md",
    "two-source/hr-private.md",
)
# A document is a few passages and a quote fits in one of them.
DOCUMENT_CHARS = 2000
QUOTE_CHARS = 300


class CaseError(ValueError):
    """A case that breaks a rule of `load_case`. The message names the file, the question
    or the document at fault."""


def field(holder: Any, name: str, kind: type, where: str) -> Any:
    """`holder[name]`, which is of `kind` and not empty; `where` names the holder."""
    value = holder.get(name) if isinstance(holder, dict) else None
    if not isinstance(value, kind) or not value:
        raise CaseError(
            f"case.json: {where} lacks the field {name!r} (a {kind.__name__} that is not empty)"
        )
    return value


def read_documents(case: Any, folder: Path) -> tuple[set[str], dict[str, tuple[str, str]]]:
    """The collection names, and each document id with its collection's name and its text,
    which is also added to the document's entry."""
    names: set[str] = set()
    documents: dict[str, tuple[str, str]] = {}
    for collection in field(case, "collections", list, "the case"):
        name = field(collection, "name", str, "a collection")
        if name in names:
            raise CaseError(f"case.json: the collection name {name!r} is used twice")
        names.add(name)
        held = field(collection, "documents", list, f"the collection {name!r}")
        if len(held) != 1:
            raise CaseError(
                f"case.json: the collection {name!r} holds {len(held)} documents, not one"
            )
        doc_id = field(held[0], "id", str, f"the document of the collection {name!r}")
        for key in ("source_uri", "title", "file"):
            field(held[0], key, str, f"the document {doc_id!r}")
        file = held[0]["file"]
        if doc_id in documents:
            raise CaseError(f"case.json: the document id {doc_id!r} is used twice")
        # A second reader joins `file` to the case folder: a path would name another file.
        if Path(file).name != file:
            raise CaseError(
                f"case.json: the document {doc_id!r} names the file {file!r}, "
                "which is not a file name in the case folder"
            )
        try:
            text = (folder / file).read_text(encoding="utf-8")
        except (OSError, ValueError) as error:
            raise CaseError(
                f"{file}: the document {doc_id!r} cannot be read ({type(error).__name__})"
            ) from error
        if len(text) > DOCUMENT_CHARS:
            raise CaseError(
                f"{file}: the document {doc_id!r} is longer than {DOCUMENT_CHARS} characters"
            )
        held[0]["text"] = text
        documents[doc_id] = (name, text)
    return names, documents


def check_question(question: Any, names: set[str], documents: dict[str, tuple[str, str]]) -> None:
    """Every part of `question` requires a quote that a document of its audience holds."""
    asked = f"the question {field(question, 'id', str, 'a question')!r}"
    field(question, "text", str, asked)
    audience = field(question, "audience", list, asked)
    for name in audience:
        if not isinstance(name, str) or name not in names:
            raise CaseError(
                f"case.json: {asked} names the audience {name!r}, which is no collection"
            )
    if len(set(audience)) < 2:
        raise CaseError(f"case.json: {asked} has fewer than two audience collections")
    for part in field(question, "parts", list, asked):
        at = f"the part {field(part, 'part', str, f'a part of {asked}')!r} of {asked}"
        requires = field(part, "requires", dict, at)
        collection, doc_id, quote = (
            field(requires, key, str, at) for key in ("collection", "document", "quote")
        )
        if collection not in names:
            raise CaseError(
                f"case.json: {at} requires the collection {collection!r}, which the case lacks"
            )
        if doc_id not in documents:
            raise CaseError(
                f"case.json: {at} requires the document {doc_id!r}, which the case lacks"
            )
        if documents[doc_id][0] != collection:
            raise CaseError(
                f"case.json: {at} requires the document {doc_id!r}, "
                f"which the collection {collection!r} does not hold"
            )
        if collection not in audience:
            raise CaseError(
                f"case.json: {at} requires the document {doc_id!r}, which is outside its audience"
            )
        if len(quote) > QUOTE_CHARS:
            raise CaseError(f"case.json: the quote of {at} is longer than {QUOTE_CHARS} characters")
        if quote not in documents[doc_id][1]:
            raise CaseError(f"case.json: the quote of {at} is not in the document {doc_id!r}")


def load_case(folder: Path) -> dict[str, Any]:
    """The case of `folder`, with `text` added to each document. Raises `CaseError` for a
    case that breaks a rule. It makes no call and writes nothing."""
    try:
        case: dict[str, Any] = json.loads((folder / "case.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CaseError(f"case.json: cannot be read ({type(error).__name__})") from error
    names, documents = read_documents(case, folder)
    questions = field(case, "questions", list, "the case")
    for question in questions:
        check_question(question, names, documents)
    # The collection a reply may not use: without one the case cannot show a wrong citation.
    first = questions[0]
    if not names - set(first["audience"]):
        raise CaseError(
            f"case.json: no collection is outside the audience of the question {first['id']!r}"
        )
    return case
