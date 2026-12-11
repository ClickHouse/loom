"""The two-source reporting case of the knowledge factory example: a question whose answer
needs the metric definition of one collection and the rule of another, and a third
collection that is outside the first question's audience. `load_case` reads the case and
refuses one whose questions cannot be answered from their audience.

The case is `knowledge_factory_fixture/two-source/case.json` and the documents beside it.
Another harness can read `case.json` as it stands.

`knowledge_factory.py run --case two-source` loads this module and runs `setup`: the
reviewer creates one collection per collection of the case, loads its document and grants
the reader `viewer`, and the reader then lists the three and reads each document. The
module imports the standard library and the SDK only, and takes everything else from the
run it is given.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CASE_FOLDER = Path(__file__).resolve().parent / "knowledge_factory_fixture" / "two-source"
# Relative to `knowledge_factory_fixture/`, as the entry lists its own files. The case
# file is first: a run keeps what `load_case` returns under that name in its fixture.
FIXTURE_FILES = (
    "two-source/case.json",
    "two-source/metrics-glossary.md",
    "two-source/reporting-procedures.md",
    "two-source/hr-private.md",
    "two-source/expected.json",
)
# Every op the case's stages call beside the ones every case sends, with the request
# fields they send beside the identity. Preflight asks the deployment for each.
NEEDS: dict[str, list[str]] = {
    "collection.create": ["description"],
    "collection.list": ["cursor"],
    "collection.delete": [],
    "grants.create": ["subject", "role"],
    "knowledge.upsert": ["source_uri", "title", "content"],
    "knowledge.get": ["source_uri"],
}
# The roles of the run that act here: the reviewer creates, and the reader is the
# reporter's token, which reaches a collection through its grant alone.
REVIEWER, READER = "reviewer", "reporter"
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


async def create(run: Any, name: str) -> str:
    """Create the collection of the fixture's `name` as the reviewer, and return its
    name once the reviewer's list shows it with the run's marker. The name is in the
    result file before the create is sent, so `cleanup` finds a collection whose create
    got no usable answer. A name that was used before fails the stage and leaves the
    list: the run never adopts a collection it did not create."""
    namespace, check = run.collection(name)
    marker = run.result["run"]["marker"]
    held = run.result["run"].setdefault("collections", [])
    held.append(namespace)
    run.save()
    about = f"Knowledge factory example run {marker}"
    answer = await run.send(REVIEWER, "collection.create", namespace=namespace, description=about)
    taken = answer.status == 409 and answer.code == "COLLECTION_NAME_TAKEN"
    if taken or (answer.status == 200 and answer.data.get("created") is not True):
        held.remove(namespace)
        run.save()
        run.check(check, False, "collection_name_in_use", answer.request_id)
        raise run.Stop("failed", f"collection_name_in_use: {name}", answer.request_id)
    run.accepted(answer, "collection.create as reviewer")

    def marked(listed: dict[str, Any]) -> bool:
        shown = listed.get(namespace) or {}
        return shown.get("role") == "admin" and marker in str(shown.get("description") or "")

    listed = await run.shown(lambda: run.collection_list(REVIEWER), marked)
    if not run.check(check, marked(listed)):
        detail = f"not_visible_in_time: the collection {name} as the reviewer lists it"
        raise run.Stop("failed", detail)
    return str(namespace)


async def setup(run: Any) -> None:
    """Register both namespaces with the run's marker, then build the three sources:
    for each collection of the case the reviewer creates a collection, loads its
    document and grants the reader `viewer`. The reader then lists the three and reads
    each document, the third included: it is readable by the requester and outside the
    first question's audience."""
    await run.register_namespaces()
    reader = run.subjects[READER]
    sources: list[dict[str, Any]] = []
    for collection in run.fixture[FIXTURE_FILES[0]]["collections"]:
        name, document = collection["name"], collection["documents"][0]
        label = name.replace("-", "_")
        held = {"namespace": await create(run, name), "source_uri": document["source_uri"]}
        text = {"title": document["title"], "content": document["text"]}
        loaded = await run.call(REVIEWER, "knowledge.upsert", **held, **text)
        run.check(f"{label}_document_loaded", bool(loaded.get("doc_id")))
        grant = {"namespace": held["namespace"], "subject": reader, "role": "viewer"}
        granted = await run.call(REVIEWER, "grants.create", **grant)
        run.check(f"{label}_reader_granted_viewer", granted.get("role") == "viewer")
        sources.append({"name": name, **held, "doc_id": loaded.get("doc_id")})

    def viewer_of_each(listed: dict[str, Any]) -> bool:
        roles = [(listed.get(source["namespace"]) or {}).get("role") for source in sources]
        return roles == ["viewer"] * len(sources)

    listed = await run.shown(lambda: run.collection_list(READER), viewer_of_each)
    if not run.check("reader_lists_the_three_collections", viewer_of_each(listed)):
        detail = "not_visible_in_time: the three collections as the reader lists them"
        raise run.Stop("failed", detail)
    read = True
    for source in sources:
        named = {"namespace": source["namespace"], "source_uri": source.pop("source_uri")}

        def loaded_one(got: dict[str, Any], doc_id: Any = source["doc_id"]) -> bool:
            return bool(got.get("found")) and got.get("doc_id") == doc_id

        got = await run.shown(
            lambda named=named: run.call(READER, "knowledge.get", **named), loaded_one
        )
        source["revision"] = got.get("revision")
        read = read and loaded_one(got) and source["revision"] is not None
    run.check("reader_reads_each_document", read)
    run.entry()["sources"] = sources
