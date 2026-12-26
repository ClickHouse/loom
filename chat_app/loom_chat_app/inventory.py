"""The message inventory: every message the app may post, from `messages.yaml`.

An entry names when it is posted, who sees it, a template of one node per item, the
buttons after them, the fixed words its vars may take, and an example value for each
var. `render` fills an entry into a document, has the adapter render it, and seals the
adapter's payload: the one way to build what an adapter posts. A composed entry, the
answer, has no template: the composer (`renderer.compose`) builds its blocks from the
answer and the texts of other entries (`text`), the splitter cuts them into messages,
and `render_parts` seals each. A post of a turn goes through `Runner.post` or
`Runner.post_parts`; one that belongs to no turn, such as an owner alert, through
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
from loom_chat_app.adapters import Render
from loom_chat_app.adapters.base import POST_TYPE, Adapter, Part, Posted, Target
from loom_chat_app.renderer import ir, markdown
from loom_chat_app.renderer.ir import _SEAL

NodeKind = Literal["text", "lines", "context", "markdown"]

# What a template node's text becomes: plain text, plain text one block a line, so a long
# list meets no limit on one block, small print, or the operator's Markdown.
_NODES: Final[Mapping[str, Callable[[str], tuple[ir.Block, ...]]]] = {
    "text": lambda text: (ir.Paragraph((ir.Text(text),)),),
    "lines": lambda text: tuple(ir.Paragraph((ir.Text(t),)) for t in text.split("\n") if t),
    "context": lambda text: (ir.Context((ir.Text(text),)),),
    "markdown": lambda text: tuple(markdown.parse_operator(text)),
}
# The vars a markdown node may fill: text the operator wrote, whose links it keeps. A var
# that holds what Loom or a person wrote fills a plain node, so none of it is parsed.
OPERATOR_VARS: Final = frozenset({"welcome"})
# The example of a composed entry: an answer, and the one source its marker cites.
COMPOSED_EXAMPLE: Final = frozenset({"answer", "marker", "title", "link", "date"})


class InventoryError(Exception):
    """An entry or var the inventory lacks, or a messages file it refuses."""


def help_text(pointer: str) -> str:
    """A `{help}` var: where to get help, after a note the person cannot act on alone;
    "" when the config names no place."""
    return f" For help: {pointer}." if pointer else ""


def note_vars(entry_id: str, help_pointer: str, request_id: str) -> dict[str, str]:
    """The vars a note's entry fills, of those every note may name: `{help}` and
    `{request_id}`."""
    known = {"help": help_text(help_pointer), "request_id": request_id}
    return {name: known[name] for name in var_names(entry_id)}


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
    # Built by the composer, with no template of its own.
    composed: bool = False
    template: tuple[Mapping[NodeKind, str], ...] = ()  # one node per item
    buttons: tuple[ButtonItem, ...] = ()
    # Fixed texts a var of the entry takes, by name, such as a progress phase's words.
    words: Mapping[str, str] = Field(default_factory=dict)
    example: Mapping[str, str] = Field(default_factory=dict)  # one value per var, no other key

    @model_validator(mode="after")
    def _example_fills_the_template(self) -> Entry:
        if self.composed:
            if self.template or self.buttons or self.example.keys() != COMPOSED_EXAMPLE:
                raise ValueError(
                    "a composed entry has no template or buttons, and an example answer"
                )
            return self
        if not self.template:
            raise ValueError("an entry that is not composed has a template")
        if any(len(node) != 1 for node in self.template):
            raise ValueError("each template item is one node")
        parsed = {name for node in self.template for name in _vars(node.get("markdown", ""))}
        if parsed - OPERATOR_VARS:
            raise ValueError("a markdown node fills only the operator's text")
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


def _filled(entry_id: str, vars: Mapping[str, str]) -> Entry:
    entry = _entry(entry_id)
    if entry.composed:
        raise InventoryError(f"entry {entry_id} is composed: post it with render_parts")
    if missing := entry.example.keys() - vars.keys():
        raise InventoryError(f"entry {entry_id} needs {', '.join(sorted(missing))}")
    return entry


def text(entry_id: str, vars: Mapping[str, str]) -> str:
    """The entry's text with `vars` filled in, its nodes one per line: a piece of a
    composed message."""
    entry = _filled(entry_id, vars)
    return "\n".join(t.format_map(vars) for node in entry.template for t in node.values())


def document(
    entry_id: str, vars: Mapping[str, str], *, place: ir.Place | None = None
) -> ir.Document:
    """The entry with `vars` filled in, for its own visibility or `place`: an entry seen
    by the asker alone goes to their direct conversation when the answer does. A node
    whose text fills in empty is left out, and the buttons follow in one row."""
    entry = _filled(entry_id, vars)
    nodes = [
        block
        for node in entry.template
        for kind, t in node.items()
        if (filled := t.format_map(vars))
        for block in _NODES[kind](filled)
    ]
    buttons = [
        ir.Button(b.action, b.text.format_map(vars), value, b.style)
        for b in entry.buttons
        if (value := b.value.format_map(vars))
    ]
    if buttons:
        nodes.append(ir.Actions(tuple(buttons)))
    return ir.Document(entry_id, place or entry.visibility, tuple(nodes), dict(vars))


def _sealed(render: Render, doc: ir.Document) -> ir.Rendered:
    payload = render(doc)
    return ir.Rendered(
        doc.entry, doc.place, payload.body, payload.text, doc.vars, payload.omitted, _sealed=_SEAL
    )


def render(
    adapter: Adapter, entry_id: str, vars: Mapping[str, str], *, place: ir.Place | None = None
) -> ir.Rendered:
    """The entry as `adapter` posts it, sealed."""
    return _sealed(adapter.render, document(entry_id, vars, place=place))


def _parts(
    render: Render,
    entry_id: str,
    parts: Sequence[tuple[ir.Block, ...]],
    vars: Mapping[str, str],
    place: ir.Place | None,
) -> list[ir.Rendered]:
    entry = _entry(entry_id)
    if not entry.composed:
        raise InventoryError(f"entry {entry_id} is not composed: post it with render")
    if not parts:
        raise InventoryError(f"entry {entry_id} has no message to post")
    sealed = []
    for k, blocks in enumerate(parts, 1):
        doc_vars = {**vars, "part": f"{k}/{len(parts)}"}
        sealed.append(
            _sealed(render, ir.Document(entry_id, place or entry.visibility, blocks, doc_vars))
        )
    return sealed


def render_parts(
    adapter: Adapter,
    entry_id: str,
    parts: Sequence[tuple[ir.Block, ...]],
    vars: Mapping[str, str],
    *,
    place: ir.Place | None = None,
) -> list[ir.Rendered]:
    """Each message of a composed entry as `adapter` posts it, sealed, with `vars` and
    its place in the set as `part`, `k/n`; at least one."""
    return _parts(adapter.render, entry_id, parts, vars, place)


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
    adapter_name: str, entry_id: str, vars: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """The payload the named adapter posts for the entry: its example's vars, with `vars`
    in their place. A composed entry's example answer goes the way a live answer does,
    and shows as `{"parts": [body, ...]}`."""
    example = _entry(entry_id).example
    if unknown := (vars or {}).keys() - example.keys():
        raise InventoryError(f"entry {entry_id} has no var {', '.join(sorted(unknown))}")
    filled = {**example, **(vars or {})}
    render = adapters.renderer(adapter_name)
    if _entry(entry_id).composed:
        from loom_chat_app.renderer import compose  # it builds on this module

        parts = compose.example_parts(filled, adapters.limits(adapter_name))
        return {"parts": [dict(r.body) for r in _parts(render, entry_id, parts, {}, None)]}
    return dict(render(document(entry_id, filled)).body)
