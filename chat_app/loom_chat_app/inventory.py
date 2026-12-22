"""The message inventory: every message the app may post, from `messages.yaml`.

An entry names when it is posted, who sees it, a template of one node per item and an
example value for each var. `render` fills an entry into a document, has the adapter
render it, and seals the adapter's payload: the one way to build what an adapter posts.
"""

from __future__ import annotations

import functools
import string
from collections.abc import Callable, Iterator, Mapping
from importlib import resources
from types import MappingProxyType
from typing import Final, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from loom_chat_app.adapters.base import Adapter
from loom_chat_app.renderer import ir
from loom_chat_app.renderer.ir import _SEAL

NodeKind = Literal["text", "markdown", "context"]

_NODES: Final[Mapping[str, Callable[[str], ir.Node]]] = {
    "text": ir.Text,
    "markdown": ir.Markdown,
    "context": ir.Context,
}


class InventoryError(Exception):
    """An entry or var the inventory lacks, or a messages file it refuses."""


def _vars(template: str) -> Iterator[str]:
    """The var names a template text fills, each a plain `{name}`."""
    for _, name, spec, conversion in string.Formatter().parse(template):
        if name is None:
            continue
        if not name.isidentifier() or spec or conversion:
            raise ValueError(f"{{{name}}} is not a plain var")
        yield name


class Entry(BaseModel):
    """One message the app may post."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")
    trigger: str = Field(min_length=1)  # when the app posts it
    visibility: ir.Place  # where it goes unless the post names another place
    template: tuple[Mapping[NodeKind, str], ...] = Field(min_length=1)  # one node per item
    example: Mapping[str, str] = Field(default_factory=dict)  # one value per var, no other key

    @model_validator(mode="after")
    def _example_fills_the_template(self) -> Entry:
        if any(len(node) != 1 for node in self.template):
            raise ValueError("each template item is one node")
        used = {name for node in self.template for text in node.values() for name in _vars(text)}
        if used != self.example.keys():
            raise ValueError("the example names exactly the template's vars")
        return self


_ENTRIES: Final = TypeAdapter(list[Entry])


def parse(text: str) -> Mapping[str, Entry]:
    """A messages file's entries by id; refused with the first fault found."""
    try:
        entries = _ENTRIES.validate_python(yaml.safe_load(text))
    except yaml.YAMLError:
        raise InventoryError("messages refused: not valid YAML") from None
    except ValidationError as e:
        first = e.errors(include_input=False)[0]
        where = ".".join(str(part) for part in first["loc"])
        raise InventoryError(f"messages refused at {where or 'the top'}: {first['msg']}") from None
    by_id: dict[str, Entry] = {}
    for entry in entries:
        if entry.id in by_id:
            raise InventoryError(f"messages refused: the id {entry.id} appears twice")
        by_id[entry.id] = entry
    return MappingProxyType(by_id)


@functools.cache
def load() -> Mapping[str, Entry]:
    """The packaged inventory."""
    source = resources.files("loom_chat_app").joinpath("messages.yaml")
    return parse(source.read_text(encoding="utf-8"))


@functools.cache
def ids() -> frozenset[str]:
    return frozenset(load())


def document(
    entry_id: str, vars: Mapping[str, str], *, place: ir.Place | None = None
) -> ir.Document:
    """The entry with `vars` filled in, at `place` or else where the entry goes."""
    entry = load().get(entry_id)
    if entry is None:
        raise InventoryError(f"no message entry {entry_id}")
    if missing := entry.example.keys() - vars.keys():
        raise InventoryError(f"entry {entry_id} needs {', '.join(sorted(missing))}")
    nodes = tuple(
        _NODES[kind](text.format_map(vars))
        for node in entry.template
        for kind, text in node.items()
    )
    return ir.Document(entry_id, place or entry.visibility, nodes, dict(vars))


def render(
    adapter: Adapter, entry_id: str, vars: Mapping[str, str], *, place: ir.Place | None = None
) -> ir.Rendered:
    """The entry as `adapter` posts it, sealed."""
    doc = document(entry_id, vars, place=place)
    payload = adapter.render(doc)
    return ir.Rendered(
        doc.entry, doc.place, payload.body, payload.text, doc.vars, payload.omitted, _sealed=_SEAL
    )
