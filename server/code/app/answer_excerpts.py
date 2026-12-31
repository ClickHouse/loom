"""Render and budget the evidence sent to the code answer model."""

from __future__ import annotations

import math
import re

from server.code.app.answers_entry import _EXCERPT_CHARS, _MAX_CONTEXT_UNITS
from server.code.domain.definition_header import PYTHON_SUFFIXES, python_definition_header
from server.code.domain.idents import spelled_names
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CHARS_PER_TOKEN, CodeUnit, kind_of_path, whole_for_card


def excerpt(unit: CodeUnit) -> str:
    return f"[{unit.pointer}] {unit.symbol}{unit.signature}\n{unit.body[:_EXCERPT_CHARS]}"


def text_cost(text: str, path: str = "") -> int:
    """Count the rendered text at its source rate, rounding up per excerpt."""
    return math.ceil(len(text) / CHARS_PER_TOKEN[kind_of_path(path)])


def rendered_code(units: list[CodeUnit], *, source_first: bool = False) -> tuple[str, int]:
    """Return the exact excerpt block and its estimated cost, including joins."""
    parts: list[str] = []
    used = 0
    for unit in units:
        text = f"[{unit.pointer}]\n{unit.body[:_EXCERPT_CHARS]}" if source_first else excerpt(unit)
        part = ("\n\n" if parts else "") + text
        parts.append(part)
        used += text_cost(part, unit.path)
    return "".join(parts), used


def self_contained_call(question: str, units: list[CodeUnit]) -> bool:
    """A single implementation can stand alone if both sides spell the called name."""
    if len(units) != 1:
        return False
    unit = units[0]
    name = _leaf(unit)
    word = r"(?<!\w)" + re.escape(name)
    if not name or not re.search(word + r"(?!\w)", unit.body):
        return False
    parts, _ = spelled_names(question, _MAX_CONTEXT_UNITS)
    return any(len(p) > 1 and p[-1] == name for p in parts) or bool(
        re.search(word + r"\s*\(", question)
    )


def _leaf(unit: CodeUnit) -> str:
    return unit.symbol.rsplit("::", 1)[-1].rsplit(".", 1)[-1]


def _owner_name(unit: CodeUnit) -> str:
    return unit.symbol.replace("::", ".").rpartition(".")[0].rpartition(".")[2]


def declares_owner(units: list[CodeUnit]) -> bool:
    """A single method can identify its owner in the declaration itself."""
    if len(units) != 1:
        return False
    method = units[0]
    owner = re.escape(_owner_name(method))
    if not owner:
        return False
    name = re.escape(_leaf(method))
    return bool(re.search(r"\b" + owner + r"\b[^\n]*\b" + name + r"\s*\(", method.body))


def _companion(unit: CodeUnit, head: CodeUnit, words: set[str]) -> bool:
    """A named sibling, a directly called helper, or a callable the factory constructs."""
    if unit.namespace != head.namespace:
        return False
    name = _leaf(unit)
    if not name.isidentifier():
        return False
    if name in words or any(t in words for t in name.split("_") if len(t) > 2):
        if re.search(r"(?<![\w.])" + re.escape(name) + r"\s*\(", head.body):
            return True
    if unit.path != head.path:
        return False
    owner = unit.symbol.replace("::", ".").rpartition(".")[0]
    if name in words and owner == head.symbol.replace("::", ".").rpartition(".")[0]:
        return True
    cls = owner.rsplit(".", 1)[-1]
    return bool(
        name == "__call__"
        and cls.isidentifier()
        and re.search(r"\b" + re.escape(cls) + r"\s*\(", head.body)
    )


def _suffix_length(parts: tuple[str, ...], symbol: str) -> int:
    size = 0
    for word, component in zip(reversed(parts), reversed(re.split(r"::|\.", symbol)), strict=False):
        if word != component:
            break
        size += 1
    return size


def _asks_for_callers(question: str, name: str) -> bool:
    """A definition alone cannot establish where it is used."""
    if re.search(
        r"\b(?:who|where|callers?|callees?|call ?(?:sites?|paths?|chains?)|"
        r"calls|called|calling|invok(?:es?|ed|ing)|usages?|used|using|"
        r"referenc(?:es?|ed|ing))\b",
        question,
        re.IGNORECASE,
    ):
        return True
    return asks_for_named_callers(question, name)


def asks_for_named_callers(question: str, name: str) -> bool:
    """Distinguish a request for call sites from setup like "I call f()"."""
    if re.search(
        r"\b(?:who|callers|callees?|call ?(?:sites?|paths?|chains?)|usages|references|"
        r"(?:caller|usage) of)\b",
        question,
        re.IGNORECASE,
    ):
        return True
    # "When is f called?" asks for the caller. "When is the callback
    # called?" can ask about the behavior of f itself.
    target = re.escape(name)
    return bool(
        re.search(
            r"(?<!\bi )(?<!\bwe )\b(?:calls?|calling|uses?|using|"
            r"invokes?|invoking|references?|referencing)\s+"
            r"(?:(?:to|into)\s+)?(?:the\s+)?['`\"]?"
            r"(?:\w+(?:\.|::|->))*" + target + r"\b",
            question,
            re.IGNORECASE,
        )
        or re.search(
            r"\b" + target + r"\b(?:\([^()]*\))?['`\"]?\s+"
            r"(?:(?:is|was|gets|being|been)\s+)?(?:called|used|invoked|referenced)\b",
            question,
            re.IGNORECASE,
        )
    )


def primary_covers_names(
    question: str,
    seeds: list[CodeUnit],
    candidates: set[str],
    declarations: list[dict[str, object]],
) -> bool:
    """The question names this complete definition and it names no proposed helper."""
    from server.code.app.search.priors import asks_for_implementation

    first = seeds[0]
    if (
        first.kind != "function"
        or first.granularity != "unit"
        or first.elided
        or first.callees_truncated
        or len(first.body) > _EXCERPT_CHARS
        or any(u.namespace for u in seeds)
        or not asks_for_implementation(question)
    ):
        return False
    name = _leaf(first)
    if not name.isidentifier() or any(_leaf(u) == name for u in seeds[1:]):
        return False
    if _asks_for_callers(question, name) or re.search(r"\buses?\b", question, re.IGNORECASE):
        return False
    # A short first chunk can omit calls from the rest of the function.
    # Only an unambiguous declaration with the same extent can rule that out.
    matches = [
        (s["path"], s["qualified_name"], s["start_line"], s.get("end_line"))
        for s in declarations
        if re.split(r"::|\.", str(s["name"]))[-1] == name
    ]
    if (
        first.start_line < 1
        or first.end_line <= first.start_line
        or matches != [(first.path, first.symbol, first.start_line, first.end_line)]
    ):
        return False
    parts, pasted = spelled_names(question, _MAX_CONTEXT_UNITS + 1)
    written = [p for p in parts if p[-1] == name]
    if pasted or len(parts) > _MAX_CONTEXT_UNITS or len(written) != 1:
        return False
    path = written[0]
    if len(path) == 1:
        if not re.search(r"(?<![\w.])" + re.escape(name) + r"\s*\(", question):
            return False
    elif _suffix_length(path, first.symbol) < len(path):
        # Only trust a possible package re-export when the body also
        # contains a second identifier the question spells out.
        if (
            len(path) != 2
            or len(parts) == 1
            or first.symbol.count("::") != 1
            or not first.symbol.endswith("::" + name)
        ):
            return False
    lines = retained_source_lines(
        dict(
            kind=first.kind,
            start_line=first.start_line,
            end_line=first.end_line,
            content=first.body,
        )
    )
    if not lines:
        return False
    words = set(re.findall(r"\w+", "".join(lines)))
    if any(p[-1] not in words for p in parts):
        return False
    words.update(re.split(r"::|\.", str(c.get("name") or ""))[-1] for c in first.callees)
    return candidates.isdisjoint(words)


_RECEIVERLESS_CALL = re.compile(r"(?<!\w)\.\s*([A-Za-z_]\w*)\s*\(")


def named_targets(
    question: str, symbols: list[str], *, require_all_within: int | None = None
) -> dict[str, set[str]]:
    """Prefer the longest written scope. Search requires the entire written owner,
    while an answer can consider re-exports when the owner does not match.
    """
    limit = _MAX_CONTEXT_UNITS if require_all_within is None else require_all_within + 1
    parts, pasted = spelled_names(question, limit)
    # A partial list cannot tell whether the question names just one result.
    if require_all_within is not None and len(parts) > require_all_within:
        return {}
    targets: dict[str, set[str]] = {}
    for path in parts:
        if path in pasted:
            continue
        names = targets.setdefault(path[-1], set())
        if len(path) < 2:
            continue
        sizes = {symbol: _suffix_length(path, symbol) for symbol in symbols}
        best = max(sizes.values(), default=0)
        if require_all_within is not None and 0 < best < len(path):
            return {}
        if best > 1:
            names.update(name for name, size in sizes.items() if size == best)
    # A leading dot in a method example has no written receiver.
    for match in _RECEIVERLESS_CALL.finditer(question):
        if not match.start() or question[match.start() - 1].isspace():
            targets.setdefault(match.group(1), set())
    return targets


def source_for_pointers(
    question: str, seeds: list[CodeUnit], top: CodeUnit, limit: int, pointer_cost: int
) -> CodeUnit | None:
    """Only a page without source can trade its pointers for one implementation."""
    if not seeds or any(u.body or not u.elided or u.namespace for u in seeds):
        return None
    unit = whole_for_card(seeds[0], top)
    if unit is None or len(unit.body) > _EXCERPT_CHARS:
        return None
    if text_cost(excerpt(unit), unit.path) > limit:
        return None
    from server.code.app.search.priors import asks_for_implementation, is_orientation_query

    if not asks_for_implementation(question) or is_orientation_query(question):
        return None
    leaf = _leaf(unit)
    if not leaf.isidentifier() or _asks_for_callers(question, leaf):
        return None
    if re.search(r"\b(?:list|enumerate|compare|files|locations)\b", question, re.IGNORECASE):
        return None
    parts, pasted = spelled_names(question, _MAX_CONTEXT_UNITS + 1)
    if pasted or len(parts) > _MAX_CONTEXT_UNITS:
        return None
    if any(len(p) > 1 and _suffix_length(p, unit.symbol) < len(p) for p in parts):
        return None
    if _RECEIVERLESS_CALL.search(question):
        return None
    names = {p[-1] for p in parts}
    if names and leaf not in names:
        return None
    words = set(re.findall(r"\w+", unit.body))
    if not names <= words:
        return None
    # Pay more than the pointer list for source only when the definition
    # contains both its requested name and another identifier from the question.
    if text_cost(unit.body, unit.path) > pointer_cost and len(names) < 2:
        return None
    return unit


def named_bodies(
    question: str, seeds: list[CodeUnit], pool: list[CodeUnit], limit: int
) -> list[CodeUnit]:
    """Spend a sparse page's allowance on functions the question names, in rank order."""
    targets = named_targets(question, [u.symbol for u in seeds])
    if not targets:
        return []
    shown: list[CodeUnit] = []
    accepted: set[str] = set()
    helpers: list[CodeUnit] = []
    used = 0
    recovered = False
    for card, ranked in zip(seeds, pool, strict=False):
        name = _leaf(card)
        unit = whole_for_card(card, ranked) if card.elided else card
        if (
            unit is None
            or unit.kind != "function"
            or not unit.body
            or len(unit.body) > _EXCERPT_CHARS
        ):
            continue
        if name not in targets:
            helpers.append(unit)
            continue
        if targets[name] and unit.symbol not in targets[name]:
            continue
        key = unit.symbol if targets[name] else name
        cost = text_cost(("\n\n" if shown else "") + excerpt(unit), unit.path)
        if not shown and cost > limit and card.elided and self_contained_call(question, [unit]):
            if rendered_code([unit], source_first=True)[1] <= limit:
                return [unit]
        if used + cost <= limit and key not in accepted:
            shown.append(unit)
            accepted.add(key)
            recovered |= card.elided
            used += cost
    if not recovered:
        return []
    words = set(re.findall(r"\w+", question))
    heads = shown.copy()
    for helper in helpers:
        cost = text_cost("\n\n" + excerpt(helper), helper.path)
        if used + cost <= limit and any(_companion(helper, h, words) for h in heads):
            shown.append(helper)
            used += cost
    return shown


def _field_calls(method: CodeUnit, member: tuple[str, ...]) -> set[str] | None:
    """Find visible calls only if the method accesses the requested field."""
    lines = retained_source_lines(
        dict(
            kind=method.kind,
            content=method.body,
            start_line=method.start_line,
            end_line=method.end_line,
        )
    )
    if not lines:
        return None
    if method.path.endswith(PYTHON_SUFFIXES):
        header = python_definition_header(lines)
        if header and header.end > header.signature:
            del lines[header.signature : header.end]
    if len(member) == 1:
        receiver = r"(?:self|this|cls)"
    elif len(member) == 2 and method.path.endswith(".go"):
        receiver = re.escape(member[0])
        if not re.search(r"\bfunc\s*\(\s*" + receiver + r"\s+", "".join(lines)):
            return None
    else:
        return None
    access = re.compile(r"(?<![\w.])" + receiver + r"\." + re.escape(member[-1]) + r"\b(?!\s*\()")
    if not any(
        access.search(re.split(r"""[#'"`]|//|/\*""", line, maxsplit=1)[0])
        for line in lines
        if not line.lstrip().startswith("*")
    ):
        return None
    # Remove only the declared name, leaving calls in default arguments and
    # same-name delegation intact. A generic signature may lack "name(".
    first, _, params = lines[0].strip().partition("(")
    if first.split()[-1:] == [_leaf(method)] and ")" in params and params.endswith("{"):
        lines[0] = params + "\n"
    return called_names("".join(lines))


def _method_for_field(
    question: str, seeds: list[CodeUnit], page: list[CodeUnit], pool: list[CodeUnit]
) -> tuple[CodeUnit, str, set[str]] | None:
    parts, pasted = spelled_names(question, 3)
    if len(parts) != 2 or pasted or _RECEIVERLESS_CALL.search(question):
        return None
    for card, ranked in zip(seeds, pool, strict=False):
        if not card.elided or card.kind != "function" or not card.symbol:
            continue
        if card is not seeds[0] and (ranked.lexical_rank, ranked.vector_rank) != (1, 1):
            continue
        path, member = parts if _leaf(card) == parts[0][-1] else parts[::-1]
        if len(path) < 2 or _suffix_length(path, card.symbol) != len(path):
            continue
        # A callback can be passed as a value even when the question calls it.
        if re.search(r"\b" + re.escape(member[-1]) + r"\s*\(", question) or any(
            u.kind == "function" and _leaf(u) == member[-1] for u in page
        ):
            return None
        if (
            sum(u.kind == "function" and _suffix_length(path, u.symbol) == len(path) for u in page)
            != 1
        ):
            return None
        method = whole_for_card(card, ranked)
        if not method or method.lexical_rank <= 0 or method.vector_rank <= 0:
            return None
        if len(method.body) > _EXCERPT_CHARS or _asks_for_callers(question, path[-1]):
            return None
        calls = _field_calls(method, member)
        return (method, member[-1], calls) if calls is not None else None
    return None


def called_names(text: str, *, include_type_arguments: bool = False) -> set[str]:
    """A method can delegate to a namesake. Skip only an explicit declaration."""
    opening = r"[(<\[]" if include_type_arguments else r"\("
    return {
        name
        for declaration, name in re.findall(r"\b(?:(def)\s+)?(\w+)\s*" + opening, text)
        if not declaration
    }


def member_bodies(
    question: str, seeds: list[CodeUnit], extra: list[CodeUnit], pool: list[CodeUnit], limit: int
) -> list[CodeUnit]:
    """For a named method and field, keep the method and any visible helpers it calls."""
    page = seeds + extra
    if any(u.namespace for u in page) or re.search(
        r"\b(?:list|enumerate|find|locate|locations?|files?|defined|declared|compare)\b",
        question,
        re.IGNORECASE,
    ):
        return []
    target = _method_for_field(question, seeds, page, pool)
    if target is None:
        return []
    from server.code.app.search.priors import asks_for_implementation, is_orientation_query

    if not asks_for_implementation(question) or is_orientation_query(question):
        return []
    method, field, called = target
    shown = [method]
    for other in page:
        if not other.body:
            continue
        if _leaf(other) in called:
            if other.kind != "function":
                return []
            shown.append(other)
            continue
        # A constructor can initialize the same field without a receiver.
        if other.path.endswith(".go") and re.search(r"\b" + re.escape(field) + r"\s*:", other.body):
            return []
        if (other.path == method.path or _owner_name(other) == _owner_name(method)) and re.search(
            r"(?:\." + re.escape(field) + r"\b|\b" + re.escape(field) + r"\s*=)", other.body
        ):
            return []
    return shown if rendered_code(shown)[1] <= limit else []


def _related(head: CodeUnit, other: CodeUnit, written: set[str], question: str) -> bool:
    owner = head.symbol.replace("::", ".").rpartition(".")[0]
    sibling = other.symbol.replace("::", ".").rpartition(".")[0]
    name = _leaf(other)
    if owner == sibling:
        if name in written:
            return True
        # A word like "shutdown" can name a lifecycle event or the method.
        # Require evidence of shared state before treating it as a method.
        if name not in set(re.findall(r"\w+", question)):
            return False
        members = r"\b(?:self|this)\.(\w+)\b(?!\s*\()"
        return bool(
            set(re.findall(members, head.body)).intersection(re.findall(members, other.body))
        )
    parent, _, cls = sibling.rpartition(".")
    return bool(
        name == "__call__"
        and parent == owner
        and cls.isidentifier()
        and re.search(r"^\s*return\s+" + re.escape(cls) + r"\s*\(", head.body, re.MULTILINE)
    )


def related_pair(
    question: str, seeds: list[CodeUnit], extra: list[CodeUnit], pool: list[CodeUnit], limit: int
) -> list[CodeUnit]:
    """Recover a named function alongside its requested sibling or returned callable."""
    page = seeds + extra
    if not seeds or any(u.namespace for u in page):
        return []
    parts, pasted = spelled_names(question, 3)
    if pasted or len(parts) not in (1, 2) or _RECEIVERLESS_CALL.search(question):
        return []
    written = {p[-1] for p in parts}
    if _leaf(seeds[0]) not in written or len(written) != len(parts):
        return []
    if any(_asks_for_callers(question, name) for name in written):
        return []
    from server.code.app.search.priors import asks_for_implementation, is_orientation_query

    if not asks_for_implementation(question) or is_orientation_query(question):
        return []
    direct = named_bodies(question, seeds, pool, limit)
    if len(written) == 2:
        direct = [u for u in direct if _leaf(u) in written]
    if len(direct) != 2:
        return []
    head, other = direct
    if head.unit_id != seeds[0].unit_id or head.path != other.path or _leaf(head) == _leaf(other):
        return []
    # Displacing an already fitting page needs both search legs behind each body.
    if any(
        not u.unit_id or u.granularity != "unit" or u.lexical_rank <= 0 or u.vector_rank <= 0
        for u in direct
    ):
        return []
    if not any(u.elided and u.unit_id in (head.unit_id, other.unit_id) for u in seeds):
        return []
    if head.unit_id == other.unit_id or not _related(head, other, written, question):
        return []
    for unit in direct:
        # A test group can have the same name as the function it exercises.
        path = next((p for p in parts if p[-1] == _leaf(unit)), None)
        if path and _suffix_length(path, unit.symbol) != len(path):
            return []
        matches = [
            s
            for s in page
            if s.kind == "function"
            and (_suffix_length(path, s.symbol) == len(path) if path else s.symbol == unit.symbol)
        ]
        if len(matches) != 1:
            return []
    # Either function can delegate the requested behavior to a visible helper.
    called = called_names(head.body) | called_names(other.body)
    if any(
        u.body and u.unit_id not in (head.unit_id, other.unit_id) and _leaf(u) in called
        for u in page
    ):
        return []
    return direct


def _named_window(unit: CodeUnit, question: str, room: int, sep: str) -> CodeUnit | None:
    """When only cards fit, start at an identifier the question spells in the source."""
    if unit.kind != "function" or unit.via != "mechanism_expansion" or unit.start_line < 1:
        return None
    parts, _ = spelled_names(question, _MAX_CONTEXT_UNITS)
    names = {p[-1] for p in parts}
    if not names:
        return None
    lines = retained_source_lines(
        dict(kind=unit.kind, start_line=unit.start_line, end_line=unit.end_line, content=unit.body)
    )
    if not lines:
        return None
    anchor = next(
        (i for i, line in enumerate(lines) if names.intersection(re.findall(r"\w+", line))), None
    )
    if anchor is None:
        return None
    # Reserve the original end line. An earlier end cannot take more digits.
    window = unit.model_copy(
        update={"start_line": unit.start_line + anchor, "granularity": "window", "body": ""}
    )
    space = min(
        _EXCERPT_CHARS,
        math.floor(room * CHARS_PER_TOKEN[kind_of_path(unit.path)]) - len(sep + excerpt(window)),
    )
    kept: list[str] = []
    for line in lines[anchor:]:
        if len(line) > space:
            break
        space -= len(line)
        kept.append(line)
    if not kept:
        return None
    window.body = "".join(kept)
    window.end_line = window.start_line + len(kept) - 1
    return window


def fit_excerpts(
    units: list[CodeUnit], question: str, limit: int, used: int
) -> tuple[list[CodeUnit], int]:
    shown: list[CodeUnit] = []
    for unit in units:
        sep = "\n\n" if shown else ""
        cost = text_cost(sep + excerpt(unit), unit.path)
        if used + cost > limit and not any(u.body for u in shown):
            window = _named_window(unit, question, limit - used, sep)
            if window:
                unit = window
                cost = text_cost(sep + excerpt(unit), unit.path)
        if used + cost <= limit:
            shown.append(unit)
            used += cost
    return shown, used


def restore_bodies(
    shown: list[CodeUnit],
    pool: list[CodeUnit],
    limit: int,
    used: int,
    question: str,
    seeds: list[CodeUnit],
) -> None:
    """Use room saved on the search page's JSON envelope without displacing evidence."""
    targets = named_targets(question, [u.symbol for u in seeds])
    for i, ranked in enumerate(pool[: min(len(shown), len(seeds))]):
        card = shown[i]
        owners = targets.get(_leaf(card))
        if owners and card.symbol not in owners:
            continue
        whole = whole_for_card(card, ranked)
        if whole is None or len(whole.body) > _EXCERPT_CHARS:
            continue
        sep = "\n\n" if i else ""
        delta = text_cost(sep + excerpt(whole), whole.path) - text_cost(
            sep + excerpt(card), card.path
        )
        if used + delta <= limit:
            shown[i] = whole
            used += delta
