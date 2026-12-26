"""The message inventory: every message the app may post, from `messages.yaml`.

An entry names when it is posted, who sees it, a template of one node per item, the
buttons after them, the fixed words its vars may take, and an example value for each
var. `render` fills an entry into a document, has the adapter render it, and seals the
adapter's payload: the one way to build what an adapter posts. A post of a turn goes
through `Runner.post`; one that belongs to no turn, such as an owner alert, through
`post_untracked`. `preview` shows the payload an adapter would post for an entry, with no
credential and no network call.
"""

from __future__ import annotations

import functools
import string
from collections.abc import Callable, Iterator, Mapping, Sequence
from importlib import resources
from types import MappingProxyType
from typing import Any, Final, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from loom_chat_app import adapters
from loom_chat_app.adapters.base import POST_TYPE, Adapter, Part, Posted, Target
from loom_chat_app.renderer import ir
from loom_chat_app.renderer.ir import _SEAL

NodeKind = Literal["text", "markdown", "context"]

_NODES: Final[Mapping[str, Callable[[str], ir.Node]]] = {
    "text": ir.Text,
    "markdown": ir.Markdown,
    "context": ir.Context,
}


# The answer's `{omitted}` when the platform could not take the whole answer.
OMITTED: Final = "The rest of this answer was left out."


class InventoryError(Exception):
    """An entry or var the inventory lacks, or a messages file it refuses."""


def help_text(pointer: str) -> str:
    """A `{help}` var: where to get help, after a note the person cannot act on alone;
    "" when the config names no place."""
    return f" For help: {pointer}." if pointer else ""


def _vars(template: str) -> Iterator[str]:
    """The var names a template text fills, each a plain `{name}`."""
    for _, name, spec, conversion in string.Formatter().parse(template):
        if name is None:
            continue
        if not name.isidentifier() or spec or conversion:
            raise ValueError(f"{{{name}}} is not a plain var")
        yield name


class ButtonItem(BaseModel):
    """A button after the entry's nodes: its text, the neutral action a click asks for,
    the value the click carries, and its style, "danger" for one that ends something. A
    button whose value fills in empty is left out."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(min_length=1)
    action: str = Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")
    value: str = Field(min_length=1)
    style: Literal["", "danger"] = ""


class Entry(BaseModel):
    """One message the app may post."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")
    trigger: str = Field(min_length=1)  # when the app posts it
    visibility: ir.Place  # who sees it
    template: tuple[Mapping[NodeKind, str], ...] = Field(min_length=1)  # one node per item
    buttons: tuple[ButtonItem, ...] = ()
    # Fixed texts a var of the entry takes, by name, such as a progress phase's words.
    words: Mapping[str, str] = Field(default_factory=dict)
    example: Mapping[str, str] = Field(default_factory=dict)  # one value per var, no other key

    @model_validator(mode="after")
    def _example_fills_the_template(self) -> Entry:
        if any(len(node) != 1 for node in self.template):
            raise ValueError("each template item is one node")
        texts = [text for node in self.template for text in node.values()]
        texts += [text for b in self.buttons for text in (b.text, b.value)]
        used = {name for text in texts for name in _vars(text)}
        if used != self.example.keys():
            raise ValueError("the example names exactly the template's vars")
        if any(list(_vars(text)) for text in self.words.values()):
            raise ValueError("words fill no var")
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


def check_payload(payload: object) -> None:
    """Refuse anything but a payload the inventory sealed from one of its entries: the
    check every adapter's posting call makes first."""
    if not isinstance(payload, ir.Rendered) or payload.entry not in ids():
        raise TypeError("post only inventory payloads")


def _entry(entry_id: str) -> Entry:
    entry = load().get(entry_id)
    if entry is None:
        raise InventoryError(f"no message entry {entry_id}")
    return entry


def var_names(entry_id: str) -> frozenset[str]:
    """The vars the entry's template fills."""
    return frozenset(_entry(entry_id).example)


def words(entry_id: str) -> Mapping[str, str]:
    """The entry's fixed words, by name."""
    return _entry(entry_id).words


def document(
    entry_id: str,
    vars: Mapping[str, str],
    *,
    place: ir.Place | None = None,
    header: Sequence[ir.Node] = (),
) -> ir.Document:
    """The entry with `vars` filled in, for its own visibility or `place`, after the
    `header` nodes: an entry seen by the asker alone goes to their direct conversation
    when the answer does."""
    entry = _entry(entry_id)
    if missing := entry.example.keys() - vars.keys():
        raise InventoryError(f"entry {entry_id} needs {', '.join(sorted(missing))}")
    nodes: list[ir.Node] = [*header]
    nodes += [
        _NODES[kind](text.format_map(vars))
        for node in entry.template
        for kind, text in node.items()
    ]
    for b in entry.buttons:
        if value := b.value.format_map(vars):
            nodes.append(ir.Button(b.action, b.text.format_map(vars), value, b.style))
    return ir.Document(entry_id, place or entry.visibility, tuple(nodes), dict(vars))


def render(
    adapter: Adapter,
    entry_id: str,
    vars: Mapping[str, str],
    *,
    place: ir.Place | None = None,
    header: Sequence[ir.Node] = (),
) -> ir.Rendered:
    """The entry as `adapter` posts it, after the `header` nodes, sealed."""
    doc = document(entry_id, vars, place=place, header=header)
    payload = adapter.render(doc)
    return ir.Rendered(
        doc.entry,
        doc.place,
        payload.body,
        payload.text,
        doc.vars,
        payload.omitted,
        tuple(header),
        _sealed=_SEAL,
    )


async def post_untracked(
    adapter: Adapter,
    target: Target,
    entry_id: str,
    vars: Mapping[str, str],
    *,
    part: Part,
    place: ir.Place | None = None,
) -> Posted:
    """Post an entry that belongs to no turn: no lease fences it, and its metadata marks
    it as the app's like every other post, with no run and no turn."""
    payload = render(adapter, entry_id, vars, place=place)
    metadata = {"type": POST_TYPE, "run_id": "", "turn_id": "", "part": part}
    return await adapter.post(target, payload, metadata=metadata)


def preview(
    adapter_name: str,
    entry_id: str,
    vars: Mapping[str, str] | None = None,
    *,
    header: Sequence[ir.Node] = (),
) -> dict[str, Any]:
    """The payload the named adapter posts for the entry, after the `header` nodes: its
    example's vars, with `vars` in their place."""
    example = _entry(entry_id).example
    if unknown := (vars or {}).keys() - example.keys():
        raise InventoryError(f"entry {entry_id} has no var {', '.join(sorted(unknown))}")
    doc = document(entry_id, {**example, **(vars or {})}, header=header)
    return dict(adapters.renderer(adapter_name)(doc).body)
