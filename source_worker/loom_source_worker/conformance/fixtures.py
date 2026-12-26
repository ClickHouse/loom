"""A spec's recorded fixtures: the directory its `conformance` block names, bound to it
by digest, so changing one fixture byte changes the spec's digest and voids every report
the old bytes proved.

    <fixtures>/
      manifest.json      what the recording holds and what each criterion expects
      e0/, e1/           epochs: the upstream before and after the seeded changes
      <name>.json        inside an epoch: one exchange a file

An HTTP exchange is `{"request": {"method", "path", "query", "body"}, "response":
{"status", "headers", "body"}}`, bodies as text. A protocol exchange is `{"name",
"arguments", "result"}`, the layout `qualification/record_mapped.py` writes, beside the
epoch's `tools.json` and its `expected.json`, which the harness does not read.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from .._syntax import canonical
from ..sync_types import FACET_VALUE_CHARS, ToolDefinition, ToolResult
from .fake_upstream import HttpAnswer, HttpKey, Recorded, ToolKey, http_key

# Not settings: bounds of the harness's own input, which an operator writes.
FIXTURE_FILES_MAX: Final = 512
FIXTURE_FILE_BYTES_MAX: Final = 4_000_000
FIXTURE_BYTES_MAX: Final = 32_000_000
IDS_MAX: Final = 10_000  # the ids a manifest names at most
MANIFEST: Final = "manifest.json"
TOOLS: Final = "tools.json"
# What the recorder made of its recording, written beside it: no exchange.
EXPECTED: Final = "expected.json"

FixtureRule = Literal["missing", "digest", "too_many", "too_large", "symlink", "manifest"]


class FixtureRefused(ValueError):
    """The fixtures cannot be read as evidence; `rule` says why and names no value."""

    def __init__(self, rule: FixtureRule) -> None:
        super().__init__(f"fixtures refused: {rule}")
        self.rule: FixtureRule = rule


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


_Id = Annotated[str, StringConstraints(min_length=1, max_length=2048)]
_Epoch = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]{1,32}$")]
_Word = Annotated[str, StringConstraints(min_length=1, max_length=64)]
_Value = Annotated[str, StringConstraints(min_length=1, max_length=FACET_VALUE_CHARS)]


class IdentitySet(_Model):
    """What the identity reader reads in one pass: user ids, group ids, and (member,
    group) memberships, the member named by its verified email, as an identity page
    names a group's members."""

    users: tuple[_Id, ...] = Field((), max_length=10_000)
    groups: tuple[_Id, ...] = Field((), max_length=10_000)
    memberships: tuple[tuple[_Id, _Id], ...] = Field((), max_length=10_000)


class Concurrent(_Model):
    """Writes the upstream took while a listing was between its pages: `before` serves
    the first page, `after` every call from the second on."""

    before: _Epoch = "e0"
    after: _Epoch = "ew"
    inserted: tuple[_Id, ...] = Field((), max_length=100)
    edited: tuple[_Id, ...] = Field((), max_length=100)
    deleted: tuple[_Id, ...] = Field((), max_length=100)


class LinkExpect(_Model):
    relation: _Word
    to: _Id


class Expect(_Model):
    """What each criterion expects of the recording."""

    ids: tuple[_Id, ...] = Field((), max_length=IDS_MAX)  # the first epoch's ids
    pages_min: int = Field(2, ge=2, le=1000)
    edited: _Id | None = None  # its revision differs in the second epoch
    boundary_edited: _Id | None = None  # edited at the newest second of the first epoch
    # The epochs hold a fetch of every document of the first and of each change in the
    # second, which the watermark step's sync turns read.
    watermark: bool = False
    deleted: _Id | None = None  # gone in the second epoch
    unchanged: tuple[_Id, ...] = Field((), max_length=1000)
    # Document id -> who may read it: `e:<email>`, `g:<group>`, `d:<domain>` or `anyone`.
    grants: dict[_Id, tuple[_Id, ...]] = Field(default_factory=dict, max_length=1000)
    identities: IdentitySet | None = None
    live_ops: tuple[_Id, ...] = Field((), max_length=32)  # ops whose golden runs it holds
    concurrent: Concurrent | None = None
    # Listed in the first epoch with a modified time a day past the recording's clock.
    future_item: _Id | None = None
    # The epoch whose first call answers a resumed listing that its cursor expired.
    expired_epoch: _Epoch | None = None
    relations: tuple[_Word, ...] = Field((), max_length=64)  # the verbs the spec declares
    # Document id -> the links its fetch in the first epoch states.
    links: dict[_Id, tuple[LinkExpect, ...]] = Field(default_factory=dict, max_length=1000)
    # Document id -> field -> the values its fetch in the first epoch gives.
    facets: dict[_Id, dict[_Word, tuple[_Value, ...]]] = Field(
        default_factory=dict, max_length=1000
    )


class Manifest(_Model):
    version: Literal[1]
    transport: Literal["http", "mcp"]
    scope: str = Field("", max_length=2048)  # the container item of a listed source
    # Empty for a recording of no exchange, which only a word that reads none uses.
    epochs: tuple[_Epoch, ...] = Field(("e0", "e1"), max_length=8)
    # When the recording was made: a replayed reader reads its clock at it, so a request
    # that names a time the reader derives from its clock replays as recorded.
    clock: AwareDatetime | None = None
    expect: Expect

    @model_validator(mode="after")
    def _coherent(self) -> Manifest:
        if self.expect.future_item is not None and self.clock is None:
            raise ValueError("a future item is a day past the recording's clock")
        if self.expect.watermark and not self.expect.ids:
            raise ValueError("the watermark step's turns hold every recorded id")
        if self.expect.watermark and self.expect.boundary_edited is None:
            raise ValueError("the watermark step's changed-since turn puts the boundary edit")
        return self


@dataclass(frozen=True, slots=True)
class FixtureSet:
    name: str  # the directory's name
    manifest: Manifest
    epochs: tuple[Recorded, ...]  # in the manifest's order

    def misses(self) -> int:
        return sum(epoch.misses for epoch in self.epochs)


def _unlisted(error: OSError) -> None:
    raise FixtureRefused("missing") from error


def _tree(directory: Path) -> dict[str, bytes]:
    """Every regular file under `directory`, by its path relative to it with `/`; a
    symlink anywhere, another kind of file, a file that cannot be read or a bound passed
    refuses."""
    try:
        mode = os.lstat(directory).st_mode
    except OSError:
        raise FixtureRefused("missing") from None
    if stat.S_ISLNK(mode):
        raise FixtureRefused("symlink")
    if not stat.S_ISDIR(mode):
        raise FixtureRefused("missing")
    files: dict[str, bytes] = {}
    total = 0
    try:
        for root, dirs, names in os.walk(directory, onerror=_unlisted):
            for name in sorted(dirs + names):
                path = Path(root, name)
                info = os.lstat(path)
                mode = info.st_mode
                if stat.S_ISLNK(mode):
                    raise FixtureRefused("symlink")
                if stat.S_ISDIR(mode):
                    continue
                relative = path.relative_to(directory).as_posix()
                if not stat.S_ISREG(mode) or "\t" in relative or "\n" in relative:
                    raise FixtureRefused("manifest")
                if len(files) >= FIXTURE_FILES_MAX:
                    raise FixtureRefused("too_many")
                if info.st_size > FIXTURE_FILE_BYTES_MAX:
                    raise FixtureRefused("too_large")
                data = path.read_bytes()
                total += len(data)
                if len(data) > FIXTURE_FILE_BYTES_MAX or total > FIXTURE_BYTES_MAX:
                    raise FixtureRefused("too_large")
                files[relative] = data
    except OSError:
        raise FixtureRefused("missing") from None
    return files


def _digest(files: dict[str, bytes]) -> str:
    lines = "".join(
        f"{path}\t{hashlib.sha256(files[path]).hexdigest()}\n" for path in sorted(files)
    )
    return hashlib.sha256(lines.encode()).hexdigest()


def fixtures_digest(directory: Path) -> str:
    """SHA-256 over the sorted lines '<path relative, with />\\t<SHA-256 of the bytes>\\n'
    of every regular file under `directory`. Names and bytes count; times and modes do
    not, so a checkout keeps the digest."""
    return _digest(_tree(directory))


def _json(data: bytes) -> Any:
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise FixtureRefused("manifest") from None


def _http(files: dict[str, bytes], scope: str, prefix: str, clock: datetime | None) -> Recorded:
    answers: dict[HttpKey, HttpAnswer] = {}
    names: dict[HttpKey | ToolKey, str] = {}
    for path, data in files.items():
        exchange = _json(data)
        request, response = exchange["request"], exchange["response"]
        query = tuple(sorted((str(k), str(v)) for k, v in request.get("query", {}).items()))
        sent, body = request.get("body", ""), response.get("body", "")
        if type(sent) is not str or type(body) is not str or type(response["status"]) is not int:
            raise FixtureRefused("manifest")
        key = http_key(str(request["method"]), str(request["path"]), query, sent.encode())
        headers = tuple((str(k), str(v)) for k, v in response.get("headers", {}).items())
        if key in answers:
            raise FixtureRefused("manifest")
        answers[key] = HttpAnswer(response["status"], headers, body.encode())
        names[key] = prefix + path
    return Recorded(scope=scope, http=answers, files=names, clock=clock)


def _tool(entry: dict[str, Any]) -> ToolDefinition:
    hint = entry.get("annotations", {}).get("readOnlyHint")
    return ToolDefinition(
        entry["name"], entry["inputSchema"], entry.get("outputSchema"), hint is True
    )


def _mcp(files: dict[str, bytes], scope: str, prefix: str, clock: datetime | None) -> Recorded:
    tools = tuple(map(_tool, _json(files.get(TOOLS, b"[]"))))
    calls: dict[ToolKey, ToolResult] = {}
    names: dict[HttpKey | ToolKey, str] = {}
    for path, data in files.items():
        if path in (TOOLS, EXPECTED):
            continue
        exchange = _json(data)
        key = (str(exchange["name"]), canonical(exchange["arguments"]))
        result = exchange["result"]
        texts = [str(block["text"]) for block in result["content"]]
        if key in calls or type(result["isError"]) is not bool:
            raise FixtureRefused("manifest")
        calls[key] = ToolResult(result.get("structuredContent"), texts, result["isError"])
        names[key] = prefix + path
    return Recorded(scope=scope, tools=tools, calls=calls, files=names, clock=clock)


def _epoch(manifest: Manifest, files: dict[str, bytes], epoch: str) -> Recorded:
    """The epoch `epoch` of the recording from its files, each exchange named by its path
    in the fixtures directory, `<epoch>/<file>`."""
    if not files:
        raise FixtureRefused("manifest")
    read = _http if manifest.transport == "http" else _mcp
    try:
        return read(files, manifest.scope, f"{epoch}/", manifest.clock)
    except (KeyError, TypeError, AttributeError, ValueError):
        raise FixtureRefused("manifest") from None


def load_fixtures(directory: Path, *, sha256: str) -> FixtureSet:
    """The fixtures of `directory`; FixtureRefused('digest') unless their digest is
    `sha256`: the evidence is the spec's, so a changed fixture byte proves nothing the
    spec's report claims."""
    files = _tree(directory)
    if _digest(files) != sha256:
        raise FixtureRefused("digest")
    try:
        manifest = Manifest.model_validate_json(files[MANIFEST])
    except (KeyError, ValidationError):
        raise FixtureRefused("manifest") from None
    epochs = tuple(
        _epoch(
            manifest,
            {
                path.removeprefix(f"{epoch}/"): data
                for path, data in files.items()
                if path.startswith(f"{epoch}/") and path.endswith(".json")
            },
            epoch,
        )
        for epoch in manifest.epochs
    )
    return FixtureSet(directory.name, manifest, epochs)
