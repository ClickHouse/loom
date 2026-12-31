"""Select a small, connected reading list from indexed imports and call sites."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

from server.code.domain.draft_doc import code
from server.code.domain.extract.lang_typescript import IMPORT_EXTS
from server.code.domain.extract.py_layouts import is_manifest_path
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.test_conventions import in_type_test_dir
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import estimate_tokens

# Compiled packages sometimes name only their build output. Also look for
# conventional entry modules, keeping those separate from declared entries.
ENTRY_FILES = (
    r"^(?:(?:packages|apps|libs)/[^/]+/)?(?:src/)?(?:bin/|executable/)?"
    r"(?:index|main|server|bootstrap|app)\.[cm]?[jt]sx?$"
)
TEST_FILES = r"(?:[.-](?:spec|test)\.[cm]?[jt]sx?|(?:^|/)test_[^/]+\.[jt]s)$"
_SUPPORT = re.compile(
    r"(?:^|/)(?:fixtures?|samples?|examples?|bench(?:marks?)?|node_modules|dist|build)/"
)
Row = dict[str, Any]
_MODULE_CANDIDATES = 10


def source(path: str) -> bool:
    return (
        path.endswith(IMPORT_EXTS)
        and not path.endswith((".d.ts", ".d.mts", ".d.cts"))
        and not is_test_path(path)
        and not is_ci_or_docs_path(path)
        and not _SUPPORT.search(path)
        and path.isprintable()
    )


def ranked_entries(rows: list[Row], callers: list[Row]) -> list[str]:
    """Try only conventional source entries already named by the file rankings."""
    paths = [str(r["scope_path"]) for r in rows] + [str(r["path"]) for r in callers]
    entries = list(dict.fromkeys(p for p in paths if re.fullmatch(ENTRY_FILES, p) and source(p)))[
        :4
    ]
    if entries:
        return entries
    from server.code.domain.package_tour import eligible_entry

    eligible = list(dict.fromkeys(p for p in paths if eligible_entry(p)))
    return [p for p in eligible if p.endswith(".py")][:24] + [
        p for p in eligible if p.endswith(".go")
    ][:24]


def roots(
    declared: tuple[str, ...], files: list[Row], readers: list[Row], *, repository: str
) -> list[str]:
    """A published source entry beats a conventional name. For workspace
    packages, prefer typed sources with importers over built wrappers."""
    counts = Counter(r["to_qualified_name"] for r in readers)

    def priority(path: str) -> tuple[bool, bool, bool, bool, int, int, str]:
        local = path.startswith("src/") or "/" not in path
        parts = path.split("/")
        same = len(parts) >= 3 and (parts[1] == repository or repository.endswith("-" + parts[1]))
        return (
            not local,
            not path.endswith((".ts", ".tsx")),
            not same,
            path.startswith("apps/"),
            -counts[path],
            path.count("/"),
            path,
        )

    named = [p for p in declared if source(p)]
    conventional = sorted((f["path"] for f in files if source(f["path"])), key=priority)
    local = [p for p in conventional if p.startswith("src/")]
    packages = [p for p in conventional if p.startswith(("packages/", "libs/"))]
    return list(dict.fromkeys(named + local))[:4] or (packages or conventional)[:3]


def neighbors(rows: list[Row], seen: set[str], present: dict[str, Row], *, limit: int) -> list[str]:
    """Prefer direct imports, then share slots across the importing files."""
    parents: dict[str, set[str]] = defaultdict(set)
    direct = set()
    for row in rows:
        target = row["to_qualified_name"]
        if target in seen or target not in present or present[target]["index_error"]:
            continue
        parents[target].add(row["path"])
        if row["confidence"] >= 1:
            direct.add(target)

    def rank(p: str) -> tuple[bool, int, bool, int, int, str]:
        # Use size to break ties between siblings when a barrel exports
        # many modules. Keep UI components visible among utility imports.
        return (
            p not in direct,
            -len(parents[p]),
            not p.endswith(("tsx", "jsx")),
            p.count("/"),
            -int(present[p]["chunk_count"]),
            p,
        )

    # A large facade can otherwise consume every slot ahead of the
    # first dependency of a second entry.
    groups: dict[str, list[str]] = defaultdict(list)
    for target in sorted(parents, key=rank):
        groups[min(parents[target])].append(target)
    position = {p: i for items in groups.values() for i, p in enumerate(items)}

    # Reserve part of the budget for dependencies that a broad public API
    # shares. The remaining slots still give small packages a turn.
    def weight(p: str) -> int:
        return int(present[p].get("loc") or present[p]["chunk_count"]) * len(parents[p])

    reserved = (
        sorted(direct, key=lambda p: (-weight(p), rank(p)))[: limit // 2] if len(groups) > 1 else []
    )
    ordered = sorted(
        parents, key=lambda p: (p not in direct, position[p] - int(len(parents[p]) > 1), rank(p))
    )
    # Keep discovery order stable for the bounded symbol and source reads.
    picked = set(reserved)
    for path in ordered:
        if len(picked) >= limit:
            break
        picked.add(path)
    return [p for p in ordered if p in picked]


def _name(row: Row) -> str:
    qualified = str(row["qualified_name"]).split("::")
    return "::".join(qualified[-2:] if len(qualified) > 2 else qualified[-1:])


def _span(row: Row) -> int:
    return int(row["end_line"]) - int(row["start_line"])


def definitions(
    outlines: dict[str, list[Row]],
    paths: list[str],
    counts: dict[str, dict[str, int]],
    usage: Counter[str],
) -> list[Row]:
    def priority(row: Row) -> tuple[int, int, int, str]:
        called = counts.get(row["symbol_id"], {}).get("call_sites", 0)
        return -usage[row["name"].lstrip("_")], -called, row["start_line"], row["name"]

    # Share the edge read across files. After the likely public symbols,
    # give larger bodies a chance to show which other modules they reach.
    candidates: list[tuple[int, Row]] = []
    for path in paths:
        seen: set[tuple[str, int]] = set()
        rows = []
        for row in sorted(outlines.get(path, []), key=priority):
            key = (row["name"], row["start_line"])
            if key not in seen and _span(row) > 0:
                seen.add(key)
                rows.append(row)
        rows[_MODULE_CANDIDATES:] = sorted(rows[_MODULE_CANDIDATES:], key=_span, reverse=True)
        candidates.extend(enumerate(rows))
    candidates.sort(key=lambda pair: pair[0])
    return [row for _, row in candidates[:500]]


def _members(
    rows: list[Row], calls: dict[str, list[Row]], targets: dict[str, Row], source: dict[int, str]
) -> list[Row]:
    """Keep the leading examples and reserve room for distinct downstream work."""
    if len(rows) <= 5:
        return rows

    def reach(row: Row) -> tuple[bool, int, int]:
        caller = row["symbol_id"]
        direct = {s["to_symbol_id"] for s in calls.get(caller, [])}
        reached = direct | {s["to_symbol_id"] for mid in direct for s in calls.get(mid, [])}
        reached.discard(caller)
        files = {targets[sid]["path"] for sid in reached} - {row["path"]}
        exported = source.get(row["start_line"], "").lstrip().startswith("export ")
        return exported and bool(direct), len(files), len(reached)

    return rows[:3] + sorted(rows[3:], key=reach, reverse=True)[:2]


def _label(value: str) -> str:
    # Spaces inside a path or a quoted literal are significant.
    return code(value if value.isprintable() else " ".join(value.split()))


_DELEGATION = ("return ", "await ")


def _receiver_call(site: Row, target: Row, excerpts: Excerpts) -> bool:
    """A parser name match to a local function cannot resolve a factory's method."""
    if site.get("tier") != "treesitter" or target["path"] != site["path"]:
        return False
    name = _name(target)
    line = excerpts.get(site["path"], {}).get(site["line"], "")
    return "::" not in name and f").{name}(" in line and line.count(f"{name}(") == 1


def _calls(rows: list[Row], targets: dict[str, Row], excerpts: Excerpts) -> dict[str, list[Row]]:
    """Rank distinct destinations. A guard or logger can be called repeatedly
    before the caller delegates the work to another module."""
    outgoing: dict[str, list[Row]] = defaultdict(list)
    for site in rows:
        caller = targets.get(site["from_symbol_id"])
        dest = site["to_symbol_id"]
        if (
            caller
            and dest in targets
            and dest != site["from_symbol_id"]
            and site["path"] == caller["path"]
            and caller["start_line"] <= site["line"] <= caller["end_line"]
            and not _receiver_call(site, targets[dest], excerpts)
        ):
            outgoing[site["from_symbol_id"]].append(site)

    def priority(site: Row) -> tuple[bool, bool, bool, bool, int, str]:
        dest = site["to_symbol_id"]
        line = excerpts.get(site["path"], {}).get(site["line"], "").strip()
        return (
            _span(targets[dest]) <= 0,
            not line.startswith(_DELEGATION),
            dest not in outgoing,
            not line.startswith("return "),
            site["line"],
            dest,
        )

    for caller_id, sites in outgoing.items():
        distinct: dict[str, Row] = {}
        for site in sorted(sites, key=priority):
            distinct.setdefault(site["to_symbol_id"], site)
        outgoing[caller_id] = list(distinct.values())
    return outgoing


def _route(
    caller: str,
    calls: dict[str, list[Row]],
    targets: dict[str, Row],
    expanded: set[str],
    source: dict[int, str],
) -> tuple[str, int]:
    """Return a static path and its depth. Sibling calls add no depth."""

    def step(site: Row) -> str:
        dest = targets[site["to_symbol_id"]]
        location = str(dest["start_line"])
        if dest["path"] != site["path"]:
            location = f"{dest['path']}:{location}"
        return _label(f"{site['line']}→{_name(dest)} ({location})")

    seen = {caller}
    route: list[str] = []
    current = caller
    for _ in range(3):
        # A second entry sharing a tail needs only the link to that tail.
        if route and current in expanded:
            break
        site = next((r for r in calls.get(current, []) if r["to_symbol_id"] not in seen), None)
        if not site:
            break
        expanded.add(current)
        route.append(step(site))
        current = site["to_symbol_id"]
        seen.add(current)
    if not route:
        return "", 0
    direct = calls[caller]
    # A nested path can be one optional branch of a longer sequence.
    # Keep the other handoffs at the same level, in source order.
    first = min(direct, key=lambda r: r["line"])
    siblings = [direct[0]]
    if first["line"] < direct[0]["line"] and source.get(first["line"], "").lstrip().startswith(
        ("const ", "let ", "var ")
    ):
        siblings.append(first)
    for other in direct[1:]:
        if other["to_symbol_id"] in seen or other in siblings:
            continue
        if source.get(other["line"], "").lstrip().startswith(_DELEGATION):
            siblings.append(other)
    if len(route) == 1 and len(siblings) == 1 and current not in expanded:
        siblings = direct[:2]
    ordered = sorted(siblings[:5], key=lambda r: r["line"])
    chain = " then ".join(route)
    return ", ".join(chain if r is direct[0] else step(r) for r in ordered), len(route)


def _stem(path: str) -> str:
    return path.rsplit("/", 1)[-1].split(".")[0].removesuffix("-spec").casefold()


def examples(
    tests: list[Row], files: list[Row], paths: list[str], outlines: dict[str, list[Row]]
) -> list[Row]:
    """Pair imports with name matches. A package may import only its barrel in tests."""
    by_name: dict[str, set[str]] = defaultdict(set)
    for path in paths:
        if _stem(path) != "index":
            by_name[_stem(path)].add(path)
        for row in outlines.get(path, []):
            by_name[row["name"].lstrip("_").casefold()].add(path)

    def matches(test: str) -> set[str]:
        name = _stem(test)
        return by_name.get(name) or by_name.get(name.replace("-", ""), set())

    def distance(test: str, target: str) -> int:
        source_dir = target.split("/")[:-1]
        test_dir = test.split("/")[:-1]
        shared = 0
        for left, right in zip(source_dir, test_dir, strict=False):
            if left != right:
                break
            shared += 1
        return len(source_dir) + len(test_dir) - 2 * shared

    # A test can import both the implementation and a shared helper. The
    # order of the index rows says nothing about which one it exercises.
    imports: dict[str, set[str]] = defaultdict(set)
    for row in tests:
        if row["to_qualified_name"] in paths:
            imports[row["path"]].add(row["to_qualified_name"])

    def partner_for(test: str, options: set[str]) -> str:
        named = matches(test)
        return min(
            options, key=lambda target: (target not in named, distance(test, target), target)
        )

    linked = {test: partner_for(test, options) for test, options in imports.items()}
    candidates = dict(linked)
    for f in files:
        test = f["path"]
        if options := matches(test):
            partner = partner_for(test, options)
            # Name alone cannot connect unrelated workspace packages.
            if distance(test, partner) <= 3:
                candidates.setdefault(test, partner)

    def priority(path: str) -> tuple[bool, bool, bool, int, bool, str]:
        names = matches(path)
        # A dashed test name can refer to a camel-case symbol in a package.
        # Prefer literal matches when choosing which tests to excerpt.
        return (
            not names,
            _stem(path) not in by_name,
            not path.endswith((".ts", ".tsx")),
            min(
                (distance(path, target) for target in names),
                default=distance(path, candidates[path]),
            ),
            path not in linked,
            path,
        )

    chosen = []
    seen = set()
    for path in sorted(candidates, key=priority):
        # The index also marks helpers and runners inside test directories.
        if (
            not re.search(TEST_FILES, path)
            or _SUPPORT.search(path)
            or is_ci_or_docs_path(path)
            or in_type_test_dir(path)
            or re.search(r"(?:test|spec)-d\.|/dts-test/", path)
            or not path.endswith(IMPORT_EXTS)
            or not path.isprintable()
            or _stem(path) in seen
        ):
            continue
        seen.add(_stem(path))
        chosen.append(
            {
                "path": path,
                "to_qualified_name": candidates[path],
                "relation": "imports" if path in linked else "name matches",
            }
        )
        if len(chosen) == 28:
            break
    return chosen


type Excerpts = dict[str, dict[int, str]]


def source_lines(chunks: list[Row]) -> Excerpts:
    """Only quote lines with an unambiguous location in retained source."""
    found: Excerpts = defaultdict(dict)
    for chunk in chunks:
        rows = found[chunk["path"]]
        # Indentation joins continuation lines in a Python package manifest.
        manifest = is_manifest_path(chunk["path"])
        for i, raw in enumerate(retained_source_lines(chunk) or [], chunk["start_line"]):
            line = raw.rstrip("\r\n") if manifest else raw.strip()
            if rows.setdefault(i, line) != line:
                rows[i] = ""
    return found


# not a setting: the longest line a tour reads or quotes, the same for every index
_SOURCE_LINE_LIMIT = 150
_CALL = re.compile(r"([\w$]+)\s*(?:<[^()<>]*>)?\(")
_SKIP = re.compile(r"^(?://|/\*|\*|import |type |interface )")
_TEST = re.compile(r"^(?:it|test|describe)\s*\(")


def test_calls(tests: list[Row], excerpts: Excerpts) -> Counter[str]:
    usage: Counter[str] = Counter()
    for test in tests:
        usage.update(
            {
                name
                for line in list(excerpts.get(test["path"], {}).values())[:120]
                if len(line) <= _SOURCE_LINE_LIMIT and not _SKIP.match(line.strip())
                for name in _CALL.findall(line)
                if name
                not in {
                    "if",
                    "export",
                    "for",
                    "test",
                    "describe",
                    "expect",
                    "it",
                    "return",
                    "function",
                    "catch",
                    "async",
                    "require",
                }
            }
        )
    return usage


def _modules(
    paths: list[str],
    entries: list[str],
    imports: list[Row],
    symbols: list[Row],
    usage: Counter[str],
    excerpts: Excerpts,
    calls: dict[str, list[Row]],
    targets: dict[str, Row],
) -> list[str]:
    score: Counter[str] = Counter()
    # Follow calls from the primary package and the public modules it
    # re-exports. A barrel may also import many unrelated helpers.
    root = entries[0] if entries else ""
    primary = {root} | {
        r["to_qualified_name"] for r in imports if r["confidence"] >= 1 and r["path"] == root
    }
    delegates: set[str] = set()
    # The extra implementation candidates help trace calls, but should
    # not give a large module more votes than a small public interface.
    considered: Counter[str] = Counter()
    for caller in symbols:
        path = caller["path"]
        considered[path] += 1
        if considered[path] > _MODULE_CANDIDATES:
            continue
        score[path] += 4 * usage[caller["name"].lstrip("_")]
        sites = calls.get(caller["symbol_id"], [])
        if path not in primary:
            continue
        public = re.fullmatch(ENTRY_FILES, path) or usage[caller["name"]]
        for site in sites[:2]:
            target = targets[site["to_symbol_id"]]
            dest = target["path"]
            line = excerpts.get(path, {}).get(site["line"], "").lstrip()
            if path == dest:
                continue
            if line.startswith(_DELEGATION) or (
                public
                and (site["to_symbol_id"] in calls or _stem(dest) == target["name"].casefold())
            ):
                delegates.update((path, dest))

    for path in paths:
        names = {
            name
            for line in excerpts.get(path, {}).values()
            if len(line) <= _SOURCE_LINE_LIMIT and not _SKIP.match(line.strip())
            for name in _CALL.findall(line)
        }
        score[path] += min(8, sum(usage[name] for name in names))
        score[path] += 15 * usage[path.rsplit("/", 1)[-1].split(".")[0]]
    for row in imports:
        if row["path"] in entries and row["confidence"] >= 1.0:
            target = row["to_qualified_name"]
            score[target] += 6
            # Retain the component or package the public entry delegates to.
            component = target.endswith(("tsx", "jsx")) and row["path"].endswith(("tsx", "jsx"))
            if component or (row["path"] == entries[0] and re.fullmatch(ENTRY_FILES, target)):
                score[target] += 12
    # Keep the barrels connecting a dependency to its entry.
    parent: dict[str, str] = {}
    for edge in sorted(imports, key=lambda edge: (-edge["confidence"], paths.index(edge["path"]))):
        target = edge["to_qualified_name"]
        if target in paths and paths.index(edge["path"]) < paths.index(target):
            parent.setdefault(target, edge["path"])
    selected = dict.fromkeys(entries)
    inbound = Counter(r["to_qualified_name"] for r in imports)
    for p in sorted(paths, key=lambda path: (path not in delegates, -score[path], -inbound[path])):
        branch = []
        while p not in selected and p not in branch:
            branch.append(p)
            if p not in parent:
                break
            p = parent[p]
        selected.update(dict.fromkeys(reversed(branch)))
        if len(selected) >= 14:
            break
    return list(selected)[:14]


_LOCAL = re.compile(r"^const ([$\w]+)(?:: [^=]+)? = (?:async )?\(")
_BINDING = re.compile(r"([\w.$]+) = (?![=])")
_TRANSFER = re.compile(r"(?:^| )(?:return|throw|await|new) |\.\w+\(")


def _local_bindings(source: dict[int, str], members: list[Row]) -> list[str]:
    """Large factories often define their callbacks inside the outer symbol.
    These are source locations, not additional edges in the call graph."""
    bindings = []
    for n, raw in source.items():
        line = raw.strip()
        if len(line) > _SOURCE_LINE_LIMIT or not ("=>" in line or line.endswith("(")):
            continue
        if (match := _LOCAL.match(line)) and any(
            row["start_line"] < n < row["end_line"] for row in members
        ):
            bindings.append((n, match[1]))
    if len(bindings) <= 5:
        return []
    # A factory can define its public callbacks just before returning them.
    bindings.sort()
    if len(bindings) > 24:
        bindings = bindings[:20] + bindings[-4:]
    return [f"{name}:{n}" for n, name in bindings]


def _snippets(
    source: dict[int, str], usage: Counter[str], limit: int, members: list[Row] | None = None
) -> list[str]:
    """Prefer calls exercised in tests. Leave room for other steps of the flow
    when a file installs many methods or repeats the same delegation."""
    choices = []
    focus = [row for row in (members or []) if usage[row["name"].lstrip("_")] and _span(row) > 4][
        :2
    ]
    # Nested callbacks may have no individual symbol in the index.
    local_calls = Counter(
        name
        for raw in source.values()
        if len(raw) <= _SOURCE_LINE_LIMIT
        for name in _CALL.findall(raw)
    )
    for n, raw in source.items():
        line = raw.strip()
        if (
            not line
            or line == "export {"
            or len(line) > _SOURCE_LINE_LIMIT
            or not line.isprintable()
            or _SKIP.match(line)
        ):
            continue
        calls = _CALL.findall(line)
        binding = _BINDING.match(line)
        local = _LOCAL.match(line) if "=>" in line or line.endswith("(") else None
        public = line.startswith(("export *", "export default ", "export {", "<"))
        if not (calls or local or binding or public or _TRANSFER.search(line)):
            continue
        score = max((usage[w.lstrip("_")] for w in calls), default=0)
        if local:
            score += 6 + min(6, local_calls[local[1]]) + usage[local[1]]
        if binding and "." in binding[1]:
            score += 3 + usage[binding[1].split(".")[-1]]
            if "=>" in line:
                score += 2
        if line.startswith("export ") and ("function " in line or "class " in line):
            score += 2
        if public or "await " in line or (line.startswith(") =>") and " = " in line):
            score += 4
        if _TRANSFER.search(line):
            score += 2
        # A receiver may be dynamically dispatched. Retain the handoff
        # even when the index cannot identify its destination.
        if calls and (line.startswith("return ") or (")." in line and " = " in line)):
            score += 5
        if any(row["start_line"] <= n <= row["end_line"] for row in focus):
            score += 5
        if _TEST.match(line):
            score += 2
        choices.append((-score, n, line, calls[0] if calls else ""))
    return _select_snippets(source, choices, limit)


def _select_snippets(
    source: dict[int, str], choices: list[tuple[int, int, str, str]], limit: int
) -> list[str]:
    """Keep the highest ranked lines and their continuations in source order."""
    chosen: dict[int, str] = {}
    repeats: Counter[str] = Counter()
    for _, n, line, call in sorted(choices):
        if binding := _BINDING.match(line):
            if repeats[binding[1]] >= 2:
                continue
            repeats[binding[1]] += 1
        if call and repeats[call] >= 3:
            continue
        repeats[call] += 1
        chosen[n] = line
        if len(chosen) >= limit:
            break
        if not _LOCAL.match(line) and line.endswith(("=>", "=> {", " =", "(")):
            following = source.get(n + 1, "").strip()
            if (
                following
                and len(following) <= _SOURCE_LINE_LIMIT
                and following.isprintable()
                and not _SKIP.match(following)
            ):
                chosen[n + 1] = following
        if len(chosen) >= limit:
            break
    return [f"{n} {chosen[n]}" for n in sorted(chosen)]


def entry_example(test: Row, excerpts: Excerpts) -> list[str]:
    """Keep the example only when both files yield numbered source."""
    path = test["to_qualified_name"]
    usage = test_calls([test], excerpts)
    entry = _snippets(excerpts.get(path, {}), usage, 3)
    example = _example(excerpts.get(test["path"], {}), usage)[:3]
    if not entry or len(example) < 3 or not _same_test(example, excerpts[test["path"]]):
        return []
    return [
        "## Entry candidate and importing test (indexed source)",
        f"- {_label(path)}",
        *(f"  {_label(line)}" for line in entry),
        f"- {_label(test['path'])} (indexed import of {_label(path)})",
        *(f"  {_label(line)}" for line in example),
    ]


_QUOTED = r"""(?:'[^'\\]*'|"[^"\\]*")"""
_CALLBACK = re.compile(
    rf"(it|test|describe)\s*\(\s*{_QUOTED}\s*,\s*(?:async\s+)?(?:\(\s*\)\s*=>|function\s*\(\s*\))\s*\{{"
)
_IMPORT = re.compile(rf"import\s+(?:[\w$*,{{}} \t]+?\s+from\s+)?{_QUOTED}\s*;?")


def _test_prefix(line: str) -> bool:
    """Accept only an unbroken preamble of imports, comments and plain suites."""
    if len(line.splitlines()) > 1:
        return False
    if not line or line.startswith("//"):
        return True
    if line.startswith("/*"):
        return line.find("*/", 2) == len(line) - 2
    return bool(
        _IMPORT.fullmatch(line) or (line.startswith("describe") and _CALLBACK.fullmatch(line))
    )


def _same_test(example: list[str], source: dict[int, str]) -> bool:
    # The longer tour can skip lines. A three-line illustration has no room to
    # explain a gap that could hide the end of the test or a second callback.
    first, _, header = example[0].partition(" ")
    callback = _CALLBACK.fullmatch(header)
    if not callback or callback[1] == "describe" or len(header.splitlines()) > 1:
        return False
    # A test inside a skipped suite or a string can have an intact title and
    # assertions. Skip the example if the enclosing lines are missing or unclear.
    start = int(first)
    if start > 120:
        return False
    for n in range(1, start):
        raw = source.get(n)
        if raw is None or len(raw) > _SOURCE_LINE_LIMIT or not _test_prefix(raw.strip()):
            return False
    for number, line in enumerate(example[1:], start + 1):
        label, _, text = line.partition(" ")
        if label != str(number) or len(text.splitlines()) > 1:
            return False
        if re.search(r"[{}`]|/\*|\\$", text):
            return False
        if re.match(
            r"^(?:it|test|describe|before|after|beforeEach|afterEach|beforeAll|afterAll)\b", text
        ):
            return False
    return True


def _example(source: dict[int, str], usage: Counter[str]) -> list[str]:
    """Keep the start of one test and its first assertions together."""
    statements: list[str] = []
    for n, raw in sorted(source.items()):
        line = raw.strip()
        if (
            not line.isprintable()
            or not line
            or len(line) > _SOURCE_LINE_LIMIT
            or _SKIP.match(line)
        ):
            continue
        if _TEST.match(line) and not line.startswith("describe"):
            if len(statements) >= 3:
                break
            statements = [f"{n} {line}"]
        elif statements and ("(" in line or " = " in line):
            statements.append(f"{n} {line}")
            if len(statements) >= 5:
                break
    if len(statements) >= 2:
        return statements
    return _snippets(source, usage, 4)


# Each lead keeps its offset in the module list so a promoted route
# never needs to be printed twice.
type Lead = tuple[int, int, str, str]


def _route_score(
    row: Row,
    sites: list[Row],
    source: dict[int, str],
    entries: list[str],
    depth: int,
    usage: Counter[str],
) -> int:
    """Prefer public entry points that delegate to other functions."""
    entry = row["path"] in entries or re.fullmatch(ENTRY_FILES, row["path"]) is not None
    public = source.get(row["start_line"], "").lstrip().startswith("export ")
    transfers = sum(source.get(s["line"], "").lstrip().startswith(_DELEGATION) for s in sites)
    return (
        4 * entry
        + 4 * public
        + 2 * depth
        + min(3, transfers)
        + min(3, usage[row["name"].lstrip("_")])
        + min(3, len(sites))
    )


def _promote_paths(lines: list[str], leads: list[Lead], token_budget: int) -> None:
    if not leads:
        return
    short = token_budget and estimate_tokens("\n".join(lines)) > token_budget
    if not short and len({p for _, _, p, _ in leads}) < 2:
        return
    selected: dict[str, tuple[int, str]] = {}
    for _, offset, path, line in sorted(leads):
        selected.setdefault(path, (offset, line))
        if len(selected) == (3 if short else 4):
            break
    paths = [f"- {_label(path)} {line}" for path, (_, line) in selected.items()]
    for offset, _ in sorted(selected.values(), reverse=True):
        del lines[offset]
    if not short:
        paths.insert(0, "### Main paths")
        paths.append("### Entry points and nearby code")
    lines[2:2] = paths


def render(
    entries: list[str],
    declared: tuple[str, ...],
    paths: list[str],
    imports: list[Row],
    symbols: list[Row],
    sites: list[Row],
    targets: dict[str, Row],
    tests: list[Row],
    excerpts: Excerpts,
    usage: Counter[str],
    *,
    token_budget: int = 0,
) -> list[str]:
    calls = _calls(sites, targets, excerpts)
    selected = _modules(paths, entries, imports, symbols, usage, excerpts, calls, targets)
    lines = [
        "## Runtime tour",
        "Numbered excerpts come from indexed source. Imports include re-exports. "
        "Static calls show line → target (definition line or file:line). Calls may be conditional. "
        "Tests illustrate usage without proving coverage.",
    ]
    leads: list[Lead] = []
    expanded: set[str] = set()
    for path in selected:
        links = dict.fromkeys(
            r["to_qualified_name"]
            for r in imports
            if r["path"] == path and r["to_qualified_name"] in selected and r["confidence"] >= 1
        )
        label = (
            "package entry"
            if path in declared
            else "entry candidate"
            if path in entries
            else "module"
        )
        line = f"- {_label(path)} ({label})"
        if links:
            line += " imports " + ", ".join(
                _label(p) for p in list(links)[: 5 if path in entries else 3]
            )
        lines.append(line)
        members = [r for r in symbols if r["path"] == path]
        source = excerpts.get(path, {})
        for row in _members(members, calls, targets, source):
            text = f"{_name(row)}:{row['start_line']}-{row['end_line']}"
            line = _label(text)
            caller = row["symbol_id"]
            route, depth = _route(caller, calls, targets, expanded, source)
            if route:
                line += " calls " + route
                rank = _route_score(row, calls[caller], source, entries, depth, usage)
                leads.append((-rank, len(lines), path, line))
            lines.append("  * " + line)
        if bindings := _local_bindings(source, members):
            lines.append("  Local bindings " + _label(" ".join(bindings)))
        for snippet in _snippets(source, usage, 7 if path in entries else 4, members):
            lines.append(f"  {_label(snippet)}")
    if tests:
        lines.append("## Test examples")
        for row in tests[:6]:
            lines.append(
                f"- {_label(row['path'])} {row['relation']} {_label(row['to_qualified_name'])}"
            )
            for snippet in _example(excerpts.get(row["path"], {}), usage):
                lines.append(f"  {_label(snippet)}")
    if tests[6:]:
        lines.append("More related tests by import or name")
        lines.extend(f"- {_label(row['path'])}" for row in tests[6:])
    _promote_paths(lines, leads, token_budget)
    return lines
