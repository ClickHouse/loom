"""Record a mapped server's tool definitions and results as test fixtures.

A person runs this where the connection lives, through that place's `ToolCaller`. It is
never run in CI:

    python source_worker/qualification/record_mapped.py \
        --caller package.module:factory --mapping mapping.json \
        --out source_worker/tests/fixtures/mapped/<server id> \
        --scope <id> --empty-scope <id> --document <id> --missing <id> --truncated <id> \
        [--denied <id>] [--name <text> ...] [--epoch <name> ...]

`factory()` returns the `ToolCaller`. The recorder lists the scope, which must fill
exactly two pages, lists what changed since, which must fit one page, lists the empty
scope and fetches the documents. It writes one file a call, each
`{name, arguments, result}`, beside `tools.json` (every tool the mapping names, as
advertised without its description) and `expected.json` (what the reader makes of the
recording). It records tool calls, so a mapping with an HTTP request is refused before
any call, and so is one with listing levels or follow-ups: a recording holds no file
for the calls they add, so it would not read back. With `--epoch e0` (or `e1`, ...) it
writes into `<out>/<epoch>/`, the layout of a spec's conformance fixtures. With
`--epoch e0 --epoch e1` it records the epochs in turn, the upstream before and after
the changes the fixtures' manifest names: after each one it waits for Enter while the
person makes the next epoch's changes.

Every upstream id, every cursor and every given name is replaced by a neutral value,
the same wherever it recurs, in every epoch of one run, so the second page is still
asked for by the first page's cursor and a document keeps its value in `e1` when an
earlier one was deleted. A UUID is found in either spelling; any other value is
replaced as written and as a link spells it. A number is never replaced. Tool
definitions are not rewritten: their digest is what a mapping pins.

`person_listing` is judged on each person's own walk, recorded one person and epoch at a
time under that person's connection, and raw: a revocation is made by hand between the
epochs, so one neutral value for one upstream id needs every recording first.

    python source_worker/qualification/record_mapped.py \
        --caller package.module:factory --mapping mapping.json --scope <id> \
        --person <name> --epoch e0|e1 --ground-truth ground_truth.json --raw-out DIR
    python source_worker/qualification/record_mapped.py \
        --neutralize DIR --mapping mapping.json --scope <id> --out <fixtures> \
        [--name "<a workspace or person name>"]

`--person` writes one file a call into `DIR/persons/<name>/<epoch>/`, beside every tool
the mapping names: every page of a full listing, then in `e0` the ground truth's
invariant item for an invariant person, and in `e1`, which only the revoked person
records, the revoked item. A refused open is recorded as the refusal it is; any other
failure stops the run with nothing written, so a transient answer never drops an item or
reads as a refusal. The ground truth is checked before the first call and copied to
`DIR/ground_truth.json`, and a mapping with an HTTP request is refused before it too: the
recording holds tool calls. DIR is outside the repository: a raw recording holds upstream
ids. `--neutralize` then rewrites the whole tree, ground truth included, with one map,
into `<fixtures>/persons/` and the manifest's `expect.person_listing`; each person keeps
the name `--person` gave it.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

from loom_source_worker.conformance.criteria import REFUSED
from loom_source_worker.conformance.fake_upstream import FixtureMiss
from loom_source_worker.conformance.fixtures import (
    EXPECTED,
    FIXTURE_BYTES_MAX,
    FIXTURE_FILE_BYTES_MAX,
    FIXTURE_FILES_MAX,
    MANIFEST,
    PERSONS,
    TOOLS,
    FixtureRefused,
    read_epoch,
)
from loom_source_worker.mapping import PLACEHOLDER, Mapping, ToolCall, load
from loom_source_worker.mapping_read import transport
from loom_source_worker.person_listing import GroundTruth, TruthRefused
from loom_source_worker.readers.mapped import spacing_of
from loom_source_worker.readers.mcp_mapped import mcp_reader
from loom_source_worker.sync_types import (
    Page,
    ReaderError,
    SourceReader,
    ToolCaller,
    ToolDefinition,
    ToolResult,
)
from loom_source_worker.upstream_http import Spacing

# The calls of a recording, each in its own file.
CALLS = (
    "list_first",
    "list_second",
    "list_changed",
    "list_empty",
    "fetch",
    "fetch_missing",
    "fetch_truncated",
    "fetch_denied",
)
# The form of every id, cursor and name in a recording.
NEUTRAL = re.compile(r"(scope|doc|cursor|id|name)-\d{4}")
# A UUID in either spelling, with its dashes or without; group 1 holds the dash.
UUID_RE = re.compile(
    r"(?<![0-9A-Za-z])[0-9a-fA-F]{8}(-?)[0-9a-fA-F]{4}\1[0-9a-fA-F]{4}\1[0-9a-fA-F]{4}\1"
    r"[0-9a-fA-F]{12}(?![0-9A-Za-z])"
)
_SECONDS = 120
# The name of an epoch directory, as `loom_source_worker.conformance.fixtures` reads it.
EPOCH = re.compile(r"[a-z0-9_-]{1,32}")
GROUND_TRUTH: Final = "ground_truth.json"
_REPO = Path(__file__).resolve().parents[2]


class Refused(Exception):
    """A person's recording or a neutralization that cannot go on; the message says why,
    and the command exits 2."""


def upstream_ids(text: str) -> list[str]:
    """Every UUID in a text, with or without its dashes."""
    return [match.group(0) for match in UUID_RE.finditer(text)]


def spellings(value: str) -> list[str]:
    """A value as written and as a link spells it: with `_` for a space, percent-encoded,
    or both. A link that spells a space as `_` may keep a title's punctuation."""
    underscored = value.replace(" ", "_")
    return list(dict.fromkeys((value, underscored, quote(underscored), quote(value))))


def placed(template: Any, arguments: Any) -> dict[str, Any]:
    """The value a call carries at each placeholder of its template, outside lists."""
    if not isinstance(template, dict):
        return {}
    if PLACEHOLDER in template:
        return {template[PLACEHOLDER]: arguments}
    found: dict[str, Any] = {}
    for key, value in template.items():
        if isinstance(arguments, dict) and key in arguments:
            found.update(placed(value, arguments[key]))
    return found


def definition(entry: dict[str, Any]) -> ToolDefinition:
    """A tool as one entry of `tools/list` advertises it."""
    hint = entry.get("annotations", {}).get("readOnlyHint")
    return ToolDefinition(
        entry["name"], entry["inputSchema"], entry.get("outputSchema"), hint is True
    )


def _entry(tool: ToolDefinition) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": tool.name, "inputSchema": tool.input_schema}
    if tool.output_schema is not None:
        entry["outputSchema"] = tool.output_schema
    entry["annotations"] = {"readOnlyHint": tool.read_only}
    return entry


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _encoded(value: Any) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_encoded(value))


class Replay:
    """A `ToolCaller` that answers from a recording and refuses every other call."""

    def __init__(self, directory: Path) -> None:
        self.tools = [definition(entry) for entry in _read(directory / TOOLS)]
        self.recorded: dict[str, Any] = {
            name: _read(directory / f"{name}.json")
            for name in CALLS
            if (directory / f"{name}.json").exists()
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return list(self.tools)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        self.calls.append((name, arguments))
        for call in self.recorded.values():
            if call["name"] == name and call["arguments"] == arguments:
                result = call["result"]
                texts = [block["text"] for block in result["content"]]
                return ToolResult(result.get("structuredContent"), texts, result["isError"])
        raise LookupError("no recording answers this call")


class _Tape:
    """Passes each call to the caller and keeps what was sent and what came back."""

    def __init__(self, caller: ToolCaller) -> None:
        self._caller = caller
        self.calls: list[dict[str, Any]] = []

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return await self._caller.list_tools(deadline=deadline)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        result = await self._caller.call_tool(name, arguments, deadline=deadline)
        raw: dict[str, Any] = {
            "content": [{"type": "text", "text": text} for text in result.texts],
            "isError": result.is_error,
        }
        if result.structured is not None:
            raw["structuredContent"] = result.structured
        self.calls.append({"name": name, "arguments": arguments, "result": raw})
        return result


class Neutral:
    """Replaces each upstream value by a neutral one, the same wherever it recurs: one
    instance for every epoch of a run."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}
        self._counts: dict[str, int] = {}

    @staticmethod
    def _key(value: str) -> str:
        return value.replace("-", "").lower() if UUID_RE.fullmatch(value) else value

    def add(self, kind: str, value: str | None) -> None:
        if value and self._key(value) not in self._values:
            self._counts[kind] = self._counts.get(kind, 0) + 1
            self._values[self._key(value)] = f"{kind}-{self._counts[kind]:04d}"

    def _uuid(self, match: re.Match[str]) -> str:
        self.add("id", match.group(0))
        return self._values[self._key(match.group(0))]

    def scrub(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {key: self.scrub(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.scrub(item) for item in value]
        if not isinstance(value, str):
            return value
        value = UUID_RE.sub(self._uuid, value)
        for known in sorted(self._values, key=len, reverse=True):
            for spelling in spellings(known):
                value = value.replace(spelling, self._values[known])
        return value


async def expected(mapping: Mapping, out: Path, scope: str, document: str) -> dict[str, Any]:
    """What the reader makes of the written recording, as `expected.json` holds it:
    every listed document, and the fetched one with the hash of its text. The recording
    answers each call at once, so no call waits for the mapping's pace."""
    reader = mcp_reader(mapping, Replay(out), items=[], scope=scope, spacing=Spacing())
    deadline = asyncio.get_running_loop().time() + _SECONDS
    documents: dict[str, dict[str, str]] = {}
    async for page in reader.list_since(None, full=True, deadline=deadline):
        for item in page.items:
            documents[item.id] = {
                "id": item.id,
                "title": item.title,
                "text_sha256": "",
                "link": item.link,
                "revision": item.revision,
                "modified_at": item.modified_at,
            }
    fetched = await reader.fetch(document, deadline=deadline)
    documents[fetched.id] = {
        "id": fetched.id,
        "title": fetched.title,
        "text_sha256": hashlib.sha256(fetched.text.encode()).hexdigest(),
        "link": fetched.link,
        "revision": fetched.revision,
        "modified_at": fetched.modified_at,
    }
    return {"documents": list(documents.values())}


async def record(
    caller: ToolCaller,
    mapping: Mapping,
    out: Path,
    *,
    scope: str,
    empty_scope: str,
    document: str,
    missing: str,
    truncated: str,
    denied: str | None = None,
    names: Sequence[str] = (),
    neutral: Neutral | None = None,
) -> None:
    """Record into `out`, replacing values through `neutral`: pass an earlier epoch's,
    so that one upstream value keeps one neutral value in both."""
    listing = mapping.listing
    if transport(mapping) != "tool":
        raise SystemExit("the recorder records tool calls, and this mapping makes HTTP requests")
    if listing is None:
        raise SystemExit("the recorder needs a mapping with a listing")
    if listing.levels or mapping.fetch.follow_ups:
        raise SystemExit("the recorder records no listing level or follow-up")
    tape, neutral = _Tape(caller), neutral or Neutral()
    files: dict[str, dict[str, Any]] = {}
    deadline = asyncio.get_running_loop().time() + _SECONDS
    # Every tool the mapping names, as the reader pins them all: one left out would
    # read the recording as `mapping_changed`.
    mapped = {call.tool for call in mapping.calls() if isinstance(call, ToolCall)}
    tools = [tool for tool in await tape.list_tools(deadline=deadline) if tool.name in mapped]

    # One pace for both readers: they call one upstream.
    pace = spacing_of(mapping)
    reader = mcp_reader(mapping, tape, items=[], scope=scope, spacing=pace)
    pages = [page async for page in reader.list_since(None, full=True, deadline=deadline)]
    if len(tape.calls) != 2 or json.loads(pages[-1].checkpoint)["cursor"] is not None:
        raise SystemExit("the scope must list in exactly two pages")
    files["list_first"], files["list_second"] = tape.calls
    if listing.changed_since:
        pages += [
            page
            async for page in reader.list_since(pages[-1].checkpoint, full=False, deadline=deadline)
        ]
        # One file holds the changed listing: a second page of it would not replay.
        if len(tape.calls) != 3:
            raise SystemExit("the changed listing must fit one page")
        files["list_changed"] = tape.calls[2]
    before = len(tape.calls)
    nothing = mcp_reader(mapping, tape, items=[], scope=empty_scope, spacing=pace)
    if any([page.items async for page in nothing.list_since(None, full=True, deadline=deadline)]):
        raise SystemExit("the empty scope lists a document")
    files["list_empty"] = tape.calls[before]

    fetches = {"fetch": document, "fetch_missing": missing, "fetch_truncated": truncated}
    if denied is not None:
        fetches["fetch_denied"] = denied
    for name, document_id in fetches.items():
        before = len(tape.calls)
        try:
            await reader.fetch(document_id, deadline=deadline)
        except ReaderError:
            # The missing, cut and denied documents are recorded as the refusals they are.
            if name == "fetch" or len(tape.calls) == before:
                raise
        files[name] = tape.calls[before]

    for value in (scope, empty_scope):
        neutral.add("scope", value)
    for value in [item.id for page in pages for item in page.items] + list(fetches.values()):
        neutral.add("doc", value)
    for call in tape.calls:
        neutral.add("cursor", placed(listing.arguments, call["arguments"]).get("cursor"))
    for value in names:
        neutral.add("name", value)

    scrubbed = {name: neutral.scrub(call) for name, call in files.items()}
    upstream = [scope, empty_scope, *fetches.values(), *names]
    held = [spelling for value in upstream for spelling in spellings(value)]
    for name, call in scrubbed.items():
        text = json.dumps(call, ensure_ascii=False)
        # Nothing is written while a call still holds what was to be replaced.
        if upstream_ids(text) or any(spelling in text for spelling in held):
            raise SystemExit(f"{name} still holds an upstream id or name")
    write_json(out / TOOLS, [_entry(tool) for tool in tools])
    for name, call in scrubbed.items():
        write_json(out / f"{name}.json", call)
    made = await expected(mapping, out, neutral.scrub(scope), neutral.scrub(document))
    write_json(out / "expected.json", made)


async def _walk(reader: SourceReader, deadline: float) -> list[Page]:
    """Every page of a full listing, as the harness walks a recording: a reader yields at
    most its mapping's `max_pages_per_turn` pages a call, so the walk calls again from the
    last page's checkpoint while that page says more is left. Refused past
    FIXTURE_FILES_MAX pages, which no fixtures directory holds, so a cursor that cycles
    ends early; `neutralize` checks the whole tree against the loader's bounds."""
    pages: list[Page] = []
    checkpoint = None
    while True:
        read = [page async for page in reader.list_since(checkpoint, full=True, deadline=deadline)]
        pages += read
        if len(pages) > FIXTURE_FILES_MAX:
            raise Refused(f"the listing passed {FIXTURE_FILES_MAX} pages, more than fixtures hold")
        if not read or not read[-1].more:
            return pages
        checkpoint = read[-1].checkpoint


def _ground_truth(path: Path) -> tuple[Any, GroundTruth]:
    """A ground truth file as written and as it reads; Refused when it cannot be read or
    breaks a rule of `GroundTruth.problems`."""
    try:
        raw = _read(path)
        truth = GroundTruth.from_json(raw)
    except OSError:
        raise Refused(f"{path} cannot be read") from None
    except TruthRefused as e:
        raise Refused(f"the ground truth breaks the rule {e.rule}") from None
    except ValueError:
        raise Refused("the ground truth breaks the rule shape") from None
    if problems := truth.problems():
        raise Refused(f"the ground truth breaks the rule {problems[0]}")
    return raw, truth


def _neutral_truth(raw: dict[str, Any], neutral: Neutral) -> dict[str, Any]:
    """A raw ground truth, as `_ground_truth` read it, with each item id neutral. A person
    keeps the name `--person` gave its directory: a scrub would rewrite one that holds a
    known value, such as `p1` beside a cursor `1`, and no directory would then match it."""
    exposed, revoked, invariant = raw["exposed"], raw["revoked"], raw["invariant"]
    return {
        "opens": {person: neutral.scrub(ids) for person, ids in raw["opens"].items()},
        "exposed": {**exposed, "item": neutral.scrub(exposed["item"])},
        "revoked": {**revoked, "item": neutral.scrub(revoked["item"])},
        "invariant": {**invariant, "item": neutral.scrub(invariant["item"])},
    }


def person_truth(path: Path, raw_out: Path, *, person: str, epoch: str) -> GroundTruth:
    """The ground truth a person's recording follows, checked before its first call, so a
    bad file never costs a walk: it reads, breaks no rule and names `person` among
    `opens`, and `e1` is the revoked person's; `raw_out` is outside the repository and
    holds no other ground truth."""
    if raw_out.resolve().is_relative_to(_REPO):
        raise Refused("--raw-out is inside the repository; a raw recording is never committed")
    raw, truth = _ground_truth(path)
    if person not in truth.opens:
        raise Refused(f"{person} is not a person of the ground truth's opens")
    if epoch == "e1" and person != truth.revoked.person:
        raise Refused(f"only the revoked person, {truth.revoked.person}, records e1")
    copied = raw_out / GROUND_TRUTH
    if copied.exists() and _read(copied) != raw:
        raise Refused(f"{copied} holds another ground truth")
    return truth


async def record_person(
    caller: ToolCaller,
    mapping: Mapping,
    raw_out: Path,
    ground_truth: Path,
    *,
    person: str,
    epoch: str,
    scope: str,
) -> None:
    """Record, raw, what `person`'s own connection lists of `scope` and opens in `epoch`
    into `raw_out/persons/<person>/<epoch>/`, and copy the ground truth beside the tree."""
    listing = mapping.listing
    if transport(mapping) != "tool":
        raise Refused("the recorder records tool calls, and this mapping makes HTTP requests")
    if listing is None:
        raise Refused("the recorder needs a mapping with a listing")
    truth = person_truth(ground_truth, raw_out, person=person, epoch=epoch)
    folder = raw_out / PERSONS / person / epoch
    if folder.exists():
        raise Refused(f"{folder} already holds a recording")
    opens = []
    if epoch == "e0" and person in truth.invariant.persons:
        opens.append(truth.invariant.item)
    if epoch == "e1":
        opens.append(truth.revoked.item)
    tape = _Tape(caller)
    deadline = asyncio.get_running_loop().time() + _SECONDS
    # Every tool the mapping names, as the reader pins them all.
    mapped = {call.tool for call in mapping.calls() if isinstance(call, ToolCall)}
    tools = [tool for tool in await tape.list_tools(deadline=deadline) if tool.name in mapped]
    reader = mcp_reader(mapping, tape, items=[], scope=scope)
    try:
        await _walk(reader, deadline)
        for item in opens:
            before = len(tape.calls)
            try:
                await reader.fetch(item, deadline=deadline)
            except ReaderError as e:
                # A refusal is what the revocation is judged on: it is recorded.
                if e.code not in REFUSED or len(tape.calls) == before:
                    raise
    except ReaderError as e:
        raise Refused(f"the upstream answered {e.code}; nothing was written") from None
    write_json(folder / TOOLS, [_entry(tool) for tool in tools])
    for number, call in enumerate(tape.calls, 1):
        write_json(folder / f"{number:04d}.json", call)
    write_json(raw_out / GROUND_TRUTH, _read(ground_truth))


async def _listed(mapping: Mapping, folder: Path, files: dict[str, bytes], scope: str) -> list[str]:
    """The ids the recorded epoch `folder` lists, read by replaying its `files` as the
    harness replays a fixtures epoch; Refused for files it would not replay."""
    deadline = asyncio.get_running_loop().time() + _SECONDS
    try:
        caller = read_epoch(files, transport="mcp", scope=scope).caller()
        # The recording answers each call at once, so no call waits for the mapping's pace.
        reader = mcp_reader(mapping, caller, items=[], scope=scope, spacing=Spacing())
        pages = await _walk(reader, deadline)
    except (FixtureRefused, FixtureMiss, ReaderError):
        raise Refused(f"{folder} does not replay its listing") from None
    return [item.id for page in pages for item in page.items]


def _raw_tree(raw: Path) -> dict[Path, dict[str, bytes]]:
    """Each person epoch of a raw tree, in path order, with its files by name; Refused
    for an epoch without the mapped tools."""
    tree: dict[Path, dict[str, bytes]] = {}
    for folder in sorted(path for path in raw.glob(f"{PERSONS}/*/*") if path.is_dir()):
        files = {path.name: path.read_bytes() for path in sorted(folder.glob("*.json"))}
        if TOOLS not in files:
            raise Refused(f"{folder.relative_to(raw)} holds no {TOOLS}")
        tree[folder] = files
    return tree


def _bounded(out: Path, writes: dict[Path, bytes]) -> None:
    """Refused unless `out`, once `writes` are written beside what it already holds, stays
    within the bounds the fixtures loader reads: its files, each file's bytes and their
    sum. Past any of them the loader refuses the whole directory."""
    kept = [path for path in out.rglob("*") if path.is_file() and path not in writes]
    sizes = [path.stat().st_size for path in kept] + [len(data) for data in writes.values()]
    if len(sizes) > FIXTURE_FILES_MAX:
        raise Refused(f"{out} would hold {len(sizes)} files; fixtures hold {FIXTURE_FILES_MAX}")
    if max(sizes) > FIXTURE_FILE_BYTES_MAX:
        raise Refused(f"a file would pass {FIXTURE_FILE_BYTES_MAX} bytes, the most a fixture holds")
    if sum(sizes) > FIXTURE_BYTES_MAX:
        raise Refused(f"{out} would hold {sum(sizes)} bytes; fixtures hold {FIXTURE_BYTES_MAX}")


def _manifest(path: Path, scope: str) -> dict[str, Any]:
    """The manifest the neutral ground truth goes into: the fixtures' own, or a new one of
    tool calls. Refused for one that does not read or names another transport: the loader
    reads the person tree in the manifest's transport, so tool calls under an HTTP
    manifest would refuse it and fail every word the profile claims."""
    if not path.is_file():
        return {"version": 1, "transport": "mcp", "scope": scope, "epochs": []}
    try:
        manifest = _read(path)
    except ValueError:
        raise Refused(f"{path} is not JSON") from None
    if not isinstance(manifest, dict) or manifest.get("transport") != "mcp":
        raise Refused(
            f"{path} names a transport other than mcp; a person's recording is tool calls"
        )
    return manifest


async def neutralize(
    mapping: Mapping, raw: Path, out: Path, *, scope: str, names: Sequence[str] = ()
) -> None:
    """Rewrite the raw per-person tree `raw` with one map into `out/persons/`, and its
    ground truth into `out/manifest.json`'s `expect.person_listing`, keeping the rest of
    the manifest: the scope, each id an epoch lists, each cursor, each id of the ground
    truth and each of `names` get one neutral value across every person and epoch, and
    each person keeps its name. Nothing is written for a tree whose persons are not the
    ground truth's, while a file still holds an upstream id or one of those values, or a
    call names a document or cursor the map did not reach, nor into fixtures whose
    manifest names a transport other than `mcp` or that the tree would take past the
    loader's bounds."""
    listing = mapping.listing
    if listing is None:
        raise Refused("the recorder needs a mapping with a listing")
    raw_truth, truth = _ground_truth(raw / GROUND_TRUTH)
    if (out / PERSONS).exists():
        raise Refused(f"{out / PERSONS} already exists")
    recorded = _raw_tree(raw)
    if not recorded:
        raise Refused(f"{raw} holds no person's recording")
    if {folder.parent.name for folder in recorded} != set(truth.opens):
        raise Refused(f"the persons of {raw / PERSONS} are not those of the ground truth")
    neutral = Neutral()
    neutral.add("scope", scope)
    manifest = _manifest(out / MANIFEST, neutral.scrub(scope))
    for name in names:
        neutral.add("name", name)
    upstream = [scope, *names]
    epochs: dict[Path, dict[str, Any]] = {}
    for folder, files in recorded.items():
        listed = await _listed(mapping, folder, files, scope)
        # The replay read every other file as a call.
        epochs[folder] = {
            name: json.loads(data) for name, data in files.items() if name not in (TOOLS, EXPECTED)
        }
        upstream += listed
        for value in listed:
            neutral.add("doc", value)
        for call in epochs[folder].values():
            neutral.add("cursor", placed(listing.arguments, call["arguments"]).get("cursor"))
    named = sorted(frozenset[str]().union(*truth.opens.values()))
    upstream += named
    for value in named:
        neutral.add("doc", value)

    scrubbed = {folder: neutral.scrub(calls) for folder, calls in epochs.items()}
    neutral_truth = _neutral_truth(raw_truth, neutral)
    held = [spelling for value in upstream for spelling in spellings(value)]
    templates = {listing.tool: listing.arguments, mapping.fetch.tool: mapping.fetch.arguments}
    for folder, calls in scrubbed.items():
        for name, call in calls.items():
            text = json.dumps(call, ensure_ascii=False)
            placed_values = placed(templates.get(call["name"]), call["arguments"]).values()
            reached = all(NEUTRAL.fullmatch(v) for v in placed_values if isinstance(v, str))
            if upstream_ids(text) or any(spelling in text for spelling in held) or not reached:
                raise Refused(f"{folder.relative_to(raw)}/{name} still holds an upstream id")
    if upstream_ids(json.dumps(neutral_truth)):
        raise Refused(f"{GROUND_TRUTH} still holds an upstream id")
    writes: dict[Path, bytes] = {}
    for folder, calls in scrubbed.items():
        target = out / folder.relative_to(raw)
        writes[target / TOOLS] = recorded[folder][TOOLS]
        writes.update((target / name, _encoded(call)) for name, call in calls.items())
    manifest.setdefault("expect", {})["person_listing"] = neutral_truth
    writes[out / MANIFEST] = _encoded(manifest)
    _bounded(out, writes)
    for path, data in writes.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _epoch(name: str) -> str:
    """An epoch's directory name, as a fixtures manifest lists it."""
    if not EPOCH.fullmatch(name):
        raise argparse.ArgumentTypeError("an epoch is 1-32 of a-z, 0-9, _ and -")
    return name


# The flags each kind of run reads, those it needs and those it may take; any other flag
# given is refused, so a single-credential recording's flag never reaches a person's.
_RUNS: Final = {
    "record": (
        {"caller", "mapping", "out", "scope", "empty_scope", "document", "missing", "truncated"},
        {"denied", "name", "epoch"},
    ),
    "person": ({"caller", "mapping", "scope", "person", "epoch", "ground_truth", "raw_out"}, set()),
    "neutralize": ({"neutralize", "mapping", "scope", "out"}, {"name"}),
}


def _run(args: argparse.Namespace) -> str:
    """The kind of run the flags ask for; Refused naming a flag it needs that is missing
    or one it does not take."""
    run = "person" if args.person else "neutralize" if args.neutralize else "record"
    needed, optional = _RUNS[run]
    given = {key for key, value in vars(args).items() if value not in (None, [])}
    flag = "--{}".format
    if missing := sorted(needed - given):
        raise Refused(f"{flag(missing[0]).replace('_', '-')} is needed here")
    if extra := sorted(given - needed - optional):
        raise Refused(f"{flag(extra[0]).replace('_', '-')} does not go with this run")
    if run == "person" and args.epoch not in (["e0"], ["e1"]):
        raise Refused("--person records one --epoch, e0 or e1")
    return run


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Record a mapped server as test fixtures.")
    parser.add_argument("--caller", help="package.module:factory")
    parser.add_argument("--mapping", type=Path)
    parser.add_argument("--out", type=Path)
    for flag in ("--scope", "--empty-scope", "--document", "--missing", "--truncated"):
        parser.add_argument(flag)
    parser.add_argument("--denied")
    parser.add_argument("--name", action="append", default=[])
    parser.add_argument(
        "--epoch",
        type=_epoch,
        action="append",
        default=[],
        help="write into <out>/<epoch>/; several are recorded in turn",
    )
    parser.add_argument("--person", help="record one person's own walk, raw")
    parser.add_argument("--ground-truth", type=Path, help="the person listing ground truth")
    parser.add_argument("--raw-out", type=Path, help="a directory outside the repository")
    parser.add_argument("--neutralize", type=Path, metavar="DIR", help="a raw per-person tree")
    args = parser.parse_args(argv)
    try:
        run = _run(args)
        mapping = load(args.mapping.read_bytes())
        if run == "neutralize":
            neutralized = neutralize(
                mapping, args.neutralize, args.out, scope=args.scope, names=args.name
            )
            asyncio.run(neutralized)
            return
        module, _, factory = args.caller.partition(":")
        caller = getattr(importlib.import_module(module), factory)()
        if run == "person":
            recording = record_person(
                caller,
                mapping,
                args.raw_out,
                args.ground_truth,
                person=args.person,
                epoch=args.epoch[0],
                scope=args.scope,
            )
            asyncio.run(recording)
            return
    except Refused as e:
        parser.exit(2, f"{parser.prog}: error: {e}\n")

    async def recorded() -> None:
        neutral = Neutral()
        for at, epoch in enumerate(args.epoch or [""]):
            if at:
                await asyncio.to_thread(input, f"Make the changes of {epoch}, then press Enter: ")
            await record(
                caller,
                mapping,
                args.out / epoch,
                scope=args.scope,
                empty_scope=args.empty_scope,
                document=args.document,
                missing=args.missing,
                truncated=args.truncated,
                denied=args.denied,
                names=args.name,
                neutral=neutral,
            )

    asyncio.run(recorded())


if __name__ == "__main__":
    main()
