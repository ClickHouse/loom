"""Connect a package entry to a definition and a test through indexed call sites."""

from __future__ import annotations

import ast
import re
from collections import Counter
from typing import Any, NamedTuple

from server.code.domain.draft_doc import code
from server.code.domain.extract import (
    bounded_parse,
    edges_treesitter,
    lang_go,
    lang_python,
    py_layouts,
)
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.index.test_gate import is_test_named, is_test_path
from server.code.domain.orientation import Excerpts, Row
from server.code.domain.units import estimate_tokens, reply_chars
from server.core.numbers import float32

# Check the same confidence as the store after a Float32 round trip.
_MIN_CONFIDENCE = float32(0.9)
CALL_NOTE = "Static calls from indexed source. Test calls show usage. Coverage is unknown."
PYTHON_FILES = r"(^|/)(pyproject\.toml|setup\.cfg|setup\.py)$"
_SUPPORT = re.compile(
    r"(^|/)(fixtures?|samples?|examples?|bench(marks?)?|node_modules|dist|build/lib|\.venv)/"
)


def _go_ignored(path: str) -> bool:
    return any(part == "testdata" or part.startswith(("_", ".")) for part in path.split("/"))


def production(path: str) -> bool:
    return (
        path.endswith((".py", ".go"))
        and not path.endswith((".pb.go", "_test.go"))
        and not (path.endswith(".go") and _go_ignored(path))
        and path.isprintable()
        and not is_test_path(path)
        and not is_ci_or_docs_path(path)
        and not py_layouts.is_vendored(path)
        and not _SUPPORT.search(path)
        and path.rsplit("/", 1)[-1] != "setup.py"
    )


def manifest_texts(names: list[str], sources: Excerpts) -> dict[str, str]:
    """A gap in the numbered source could move an entry into a different section."""
    return {
        p: "\n".join(lines[i] for i in sorted(lines))
        for p, lines in sources.items()
        if p in names and lines and min(lines) == 1 and max(lines) == len(lines)
    }


def go_roots_pattern(manifests: dict[str, str]) -> str:
    """Narrow a saturated global listing to the module roots."""
    roots = dict.fromkeys(
        f"{directory}/" if directory else "" for _, directory in lang_go.go_module_index(manifests)
    )
    if not roots:
        return ""
    return "^(?:" + "|".join(re.escape(r) for r in roots if len(r) <= 512) + r")[^/]+\.go$"


def eligible_entry(path: str) -> bool:
    return production(path) and not (path.endswith(".go") and "internal" in path.split("/"))


def go_paths(manifests: dict[str, str], paths: list[str]) -> list[str]:
    """Start with commands and module roots, including modules in a workspace."""
    index = lang_go.go_module_index(manifests)
    roots = {directory for _, directory in index}
    files = [
        p
        for p in paths
        if p.endswith(".go")
        and eligible_entry(p)
        and any(not root or p.startswith(root + "/") for root in roots)
    ]
    leads, unresolved = lang_go.go_resolve_imports_indexed(
        [module for module, _ in index], index, set(files)
    )
    preferred = set(leads)
    preferred.update(lang_go.go_package_file(files, directory) for _, directory in unresolved)
    return sorted(
        files,
        key=lambda p: (
            p.rsplit("/", 1)[-1] != "main.go",
            p not in preferred,
            p.rpartition("/")[0] not in roots,
            p.count("/"),
            p,
        ),
    )[:48]


def _go_command(row: Row) -> bool:
    return bool(row["qualified_name"] == f"{lang_go.go_scope(row['path'], 'main')}::main")


def _go_entry(row: Row) -> bool:
    if _go_command(row):
        return True
    scope, *parts = row["qualified_name"].split("::")
    return (
        scope != lang_go.go_scope(row["path"], "main")
        and bool(parts)
        and all(part[:1].isupper() for part in parts)
    )


def _test_function(row: Row) -> bool:
    if row["path"].endswith("_test.go"):
        return bool(
            not _go_ignored(row["path"])
            and row["name"].startswith("Test")
            and not row["name"][4:5].islower()
            and row["qualified_name"].count("::") == 1
        )
    return bool(row["path"].endswith(".py") and row["name"].startswith("test"))


class Command(NamedTuple):
    location: str
    attr: str
    paths: list[str]


def _string(node: Any) -> str | None:
    """Only a single literal can supply a command or source root."""
    while node is not None and node.type == "parenthesized_expression":
        if len(node.named_children) != 1:
            return None
        node = node.named_children[0]
    if node is None or node.type != "string":
        return None
    try:
        value = ast.literal_eval(node.text.decode())
    except (ValueError, SyntaxError, RecursionError):
        return None
    return value if isinstance(value, str) else None


def _setup_argument(lines: list[str], key: str, value: Any) -> None:
    """Project only literal packaging metadata onto its original line numbers."""
    if key == "entry_points" and (ini := _string(value)) is not None:
        parts = ini.split("\n")
        if len(parts) == value.end_point.row - value.start_point.row + 1:
            for offset, part in enumerate(parts, value.start_point.row):
                lines[offset] += part
        return
    if value.type != "dictionary":
        return
    for pair in value.named_children:
        if pair.type != "pair":
            continue
        name = _string(pair.child_by_field_name("key"))
        item = pair.child_by_field_name("value")
        if key == "package_dir" and name is not None and (root := _string(item)) is not None:
            if not any(c in root + name for c in ("'", '"', "\n", "{", "}")):
                lines[pair.start_point.row] += f"package_dir={{{name!r}:{root!r}}} "
        elif name in ("console_scripts", "gui_scripts") and item.type in ("list", "tuple"):
            for child in item.named_children:
                script = _string(child)
                if script and script.isprintable() and not any(c in script for c in ("'", '"')):
                    lines[child.start_point.row] += f"{name!r}:[{script!r}] "


def _setup_text(text: str) -> str:
    """Read direct setup calls without treating examples or computed expressions as metadata."""
    try:
        tree = lang_python.parse_python("setup.py", text.encode()).tree
    except bounded_parse.ParseTimeout:
        return ""
    if tree.root_node.has_error:
        return ""
    lines = [""] * (text.count("\n") + 1)
    pending = [tree.root_node]
    while pending:
        node = pending.pop()
        if node.type != "call":
            if node.type not in ("function_definition", "class_definition", "lambda"):
                pending.extend(node.named_children)
            continue
        fn = node.child_by_field_name("function")
        if fn is None or fn.text not in (b"setup", b"setuptools.setup"):
            continue
        args = node.child_by_field_name("arguments")
        for arg in args.named_children:
            if arg.type != "keyword_argument":
                continue
            key = arg.child_by_field_name("name").text.decode()
            if key in ("package_dir", "entry_points"):
                _setup_argument(lines, key, arg.child_by_field_name("value"))
    return "\n".join(lines)


def _project_scripts(data: dict[str, object]) -> set[tuple[str, str, str]]:
    """Confirm the line parser's candidates against actual TOML tables."""
    project = data.get("project")
    if not isinstance(project, dict):
        return set()
    return {
        (group, name, "".join(value.partition("[")[0].split()))
        for key, group in (("scripts", "console_scripts"), ("gui-scripts", "gui_scripts"))
        if isinstance(entries := project.get(key), dict)
        for name, value in entries.items()
        if isinstance(value, str)
    }


def _cfg_script_lines(text: str) -> set[int]:
    """Only continuations of the two script options can declare commands.

    The shared parser also accepts bare groups and plugin entries. In setup.cfg
    another option at the same indentation ends the script group.
    """
    active = False
    indent: int | None = None
    lines: set[int] = set()
    for number, line in enumerate(text.splitlines(), 1):
        option = line.lstrip()
        if not option or option.startswith(("#", ";")):
            continue
        if option.startswith("["):
            active = option.partition("]")[0].strip("[ ") == "options.entry_points"
            indent = None
        elif active:
            column = len(line) - len(option)
            if indent is not None and column > indent:
                lines.add(number)
            else:
                name = option.partition("=")[0].strip()
                indent = column if name in ("console_scripts", "gui_scripts") else None
    return lines


def _package_roots(
    base: str, files: dict[str, str], tables: dict[str, dict[str, object]]
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Keep explicit package mappings separate from roots used for discovery."""
    roots: list[str] = []
    directories: dict[str, str] = {}
    for path, text in sorted(files.items()):
        if path in tables:
            data = tables[path]
            tool = data.get("tool")
            if isinstance(tool, dict):
                tool.pop("pytest", None)
                options = tool.get("setuptools")
                mapping = options.get("package-dir") if isinstance(options, dict) else None
                if isinstance(mapping, dict):
                    directories.update((k, v) for k, v in mapping.items() if isinstance(v, str))
            roots.extend(py_layouts._pyproject_roots(base, data))
        elif path.endswith("setup.cfg"):
            cfg = py_layouts._ini(text)
            if cfg is not None:
                cfg.remove_section("tool:pytest")
                for option in ("package_dir", "package-dir"):
                    for item in (cfg.get("options", option, fallback="") or "").splitlines():
                        key, sep, value = item.partition("=")
                        if sep:
                            directories[key.strip()] = value.strip()
                roots.extend(py_layouts._setup_cfg_roots(base, cfg))
        else:
            for match in py_layouts._SETUP_PKGDIR_RE.finditer(text):
                directories.update(
                    re.findall(r"""["']([^"']*)["']\s*:\s*["']([^"']*)["']""", match[1])
                )
            roots.extend(py_layouts.roots_from_manifest(path, text))
    clean = tuple(dict.fromkeys(r for r in roots if ".." not in r.split("/")))
    return clean[: py_layouts.MAX_ROOTS], directories


def _command_stems(
    base: str, layout: py_layouts.Layout, ep: py_layouts.EntryPoint, directories: dict[str, str]
) -> list[str]:
    """The longest package-dir prefix wins. A missing mapped file stays missing."""
    stem = ep.module.replace(".", "/")
    if directories:
        prefix = max(
            (k for k in directories if ep.module == k or ep.module.startswith(k + ".")),
            key=len,
            default="",
        )
        directory = directories.get(prefix, ".")
        if directory.startswith("/"):
            return []
        root = py_layouts._join(base, directory)
        if ".." in root.split("/"):
            return []
        suffix = stem[len(prefix) :].lstrip("/")
        return ["/".join(part for part in (root, suffix) if part not in ("", "."))]
    declared = ("" if r == "." else r for r in layout.roots_for(ep.manifest) if r != base)
    roots = dict.fromkeys((*declared, base, f"{base}/src" if base else "src"))
    return [f"{root}/{stem}" if root else stem for root in roots]


def python_scripts(manifests: dict[str, str]) -> list[Command]:
    """Keep import order per command. One line may declare several commands."""
    projects: dict[str, dict[str, str]] = {}
    for path, text in manifests.items():
        base, _, name = path.rpartition("/")
        projects.setdefault(base, {})[path] = _setup_text(text) if name == "setup.py" else text
    commands = []
    for base, files in sorted(projects.items(), key=lambda item: (item[0].count("/"), item[0])):
        layout = py_layouts.layout_from_texts(files, ())
        projects_toml = {
            p: py_layouts._toml(t) or {} for p, t in files.items() if p.endswith("pyproject.toml")
        }
        layout.roots, directories = _package_roots(base, files, projects_toml)
        cfg_lines = {p: _cfg_script_lines(t) for p, t in files.items() if p.endswith("setup.cfg")}
        tables = {p: _project_scripts(data) for p, data in projects_toml.items()}
        counts = Counter((e.manifest, e.group, e.name) for e in layout.entry_points)
        for ep in layout.entry_points[:24]:
            if counts[ep.manifest, ep.group, ep.name] != 1:
                continue
            if (
                ep.manifest in tables
                and (ep.group, ep.name, f"{ep.module}:{ep.attr}") not in tables[ep.manifest]
            ):
                continue
            if ep.manifest in cfg_lines and ep.line not in cfg_lines[ep.manifest]:
                continue
            if not ep.attr or ep.group not in ("console_scripts", "gui_scripts"):
                continue
            paths = [
                path
                for stem in _command_stems(base, layout, ep, directories)
                for path in (
                    [f"{stem}/__init__.py" if stem else "__init__.py"]
                    if ep.module in directories
                    else lang_python.module_files(stem)
                )
                if production(path)
            ]
            commands.append(Command(f"{ep.manifest}:{ep.line}", ep.attr.replace(".", "::"), paths))
            if len(commands) == 24:
                return commands
    return commands


def resolved_scripts(commands: list[Command], present: set[str]) -> dict[str, dict[str, str]]:
    """Use the first live candidate for each declaration in import resolution order."""
    chosen: dict[str, dict[str, str]] = {}
    for command in commands:
        for path in command.paths:
            if path in present:
                name = f"{lang_python.module_scope(path)}::{command.attr}"
                chosen.setdefault(path, {})[name] = command.location
                break
    return chosen


def entry_symbols(
    paths: list[str], outlines: dict[str, list[Row]], scripts: dict[str, dict[str, str]]
) -> list[Row]:
    """Prefer a declared command, then a public function or method in a library."""
    entries = []
    for path in paths:
        for row in outlines.get(path, []):
            if row["tier"] != "treesitter" or row["path"] != path:
                continue
            if path.endswith(".go"):
                if _go_entry(row):
                    entries.append({**row, "manifest": None})
                continue
            name = row["name"]
            declared = scripts.get(path, {}).get(row["qualified_name"])
            if declared or (not name.startswith("_") and row["qualified_name"].count("::") <= 2):
                entries.append({**row, "manifest": declared})
    entries.sort(key=lambda s: (not s["manifest"], s["name"] != "main", s["kind"] != "function"))
    return entries[:300]


def unique_spans(rows: list[Row]) -> dict[str, Row]:
    """A build variant or repeated definition can give one id several targets."""
    counts = Counter(r["symbol_id"] for r in rows)
    return {
        r["symbol_id"]: r for r in rows if counts[r["symbol_id"]] == 1 and r["tier"] == "treesitter"
    }


class Route(NamedTuple):
    entry: Row
    site: Row
    target: Row
    test: Row
    use: Row
    other_uses: tuple[Row, ...] = ()
    other_sites: tuple[Row, ...] = ()


def _inside(site: Row, symbol: Row) -> bool:
    return bool(
        site["tier"] == "treesitter"
        and site["confidence"] >= _MIN_CONFIDENCE
        and site["path"] == symbol["path"]
        and symbol["start_line"] <= site["line"] <= symbol["end_line"]
    )


def routes(
    entries: list[Row],
    sites: list[Row],
    targets: dict[str, Row],
    uses: list[Row],
    tests: dict[str, Row],
) -> list[Route]:
    """A test must call one end of this exact edge. Neither a name nor a directory is a link."""
    tested: dict[str, list[tuple[Row, Row]]] = {}
    for use in uses:
        test = tests.get(use["from_symbol_id"])
        if (
            test
            and test["kind"] in ("function", "method")
            and _inside(use, test)
            and is_test_named(test["path"])
            and is_test_unit_path(test["path"])
            and test["path"].isprintable()
            and _test_function(test)
        ):
            tested.setdefault(use["to_symbol_id"], []).append((test, use))
    by_id = unique_spans(entries)
    by_edge: dict[tuple[str, str], list[Row]] = {}
    for site in sites:
        src, dst = site["from_symbol_id"], site["to_symbol_id"]
        if (entry := by_id.get(src)) and _inside(site, entry):
            by_edge.setdefault((src, dst), []).append(site)
    found: list[Route] = []
    for (src, dst), linked in by_edge.items():
        caller, target = by_id[src], targets.get(dst)
        example = tested.get(src) or tested.get(dst)
        if (
            target
            and src != dst
            and example
            and target["kind"] in ("function", "method")
            and caller["path"].endswith(".go") == target["path"].endswith(".go")
            and caller["path"].endswith(".go") == example[0][0]["path"].endswith(".go")
            and production(target["path"])
        ):
            test, use = example[0]
            # A callback can precede a direct call on either side of the example.
            linked.sort(key=lambda site: site["line"])
            other = tuple(u for t, u in example[1:8] if t is test)
            found.append(Route(caller, linked[0], target, test, use, other, tuple(linked[1:12])))
    found.sort(
        key=lambda r: (
            not r.entry["manifest"],
            r.entry["name"] != "main",
            r.use["to_symbol_id"] != r.entry["symbol_id"],
            r.entry["path"] == r.target["path"],
            r.entry["kind"] != "function",
            r.entry["path"].count("/"),
            r.entry["path"],
            r.site["line"],
        )
    )
    # A long list of matches in one language must not hide the other
    # language in a mixed repository.
    if found:
        first_go = found[0].entry["path"].endswith(".go")
        for i, route in enumerate(found):
            if route.entry["path"].endswith(".go") != first_go:
                found.insert(1, found.pop(i))
                break
    return found


def _loc(row: Row) -> str:
    name = row["name"]
    if row["path"].endswith(".go"):
        name = row["qualified_name"].partition("::")[2].replace("::", ".")
    return f"{row['path']}:{row['start_line']} {name}"


def _quote(source: Excerpts, path: str, number: int) -> str:
    line = source.get(path, {}).get(number, "").strip()
    if not line or not line.isprintable() or len(line) > 150:
        return ""
    return f"{number} {line}"


def _go_test_signature(decl: Any) -> bool:
    """A TestMain that receives *testing.M is suite setup, not a test."""
    if decl.type != "function_declaration" or decl.child_by_field_name("result") is not None:
        return False
    params = decl.child_by_field_name("parameters")
    if params is None or len(params.named_children) != 1:
        return False
    arg = params.named_children[0]
    typ = arg.child_by_field_name("type")
    return bool(
        typ is not None
        and len(arg.children_by_field_name("name")) <= 1
        and re.fullmatch(r"\*\s*(?:\w+\s*\.\s*)?T", typ.text.decode())
    )


def _go_bindings(node: Any) -> tuple[bytes, ...]:
    """A local binding makes a spelling match insufficient evidence for a package call."""
    if node.type in (
        "parameter_declaration",
        "variadic_parameter_declaration",
        "type_parameter_declaration",
        "var_spec",
        "const_spec",
        "type_spec",
        "type_alias",
    ):
        return tuple(key.text for key in node.children_by_field_name("name"))
    if node.type == "type_elem" and node.parent.type == "type_arguments":
        # A generic method receiver declares implicit type parameters.
        return tuple(key.text for key in node.named_children if key.type == "type_identifier")
    if node.type in (
        "short_var_declaration",
        "range_clause",
        "receive_statement",
        "type_switch_statement",
    ):
        left = node.child_by_field_name("alias" if node.type == "type_switch_statement" else "left")
        if left is not None:
            return tuple(key.text for key in left.named_children if key.type == "identifier")
    return ()


def _go_package_reference(node: Any, data: bytes) -> bytes:
    """Return the name a local variable could shadow in F() or pkg.F()."""
    if node.type == "type_conversion_expression":
        alias, name = edges_treesitter._go_generic_conversion_name(node, data)
        return (alias or name).encode()
    fn = node.child_by_field_name("function")
    if fn is None:
        return b""
    if fn.type == "index_expression":
        fn = fn.child_by_field_name("operand") or fn
    fn = edges_treesitter._unwrapped_callee(fn)
    if fn.type == "selector_expression":
        fn = fn.child_by_field_name("operand") or fn
    return fn.text if fn.type == "identifier" else b""


def _go_body(
    symbol: Row, source: Excerpts, *, sites: tuple[Row, ...] = (), callee: Row | None = None
) -> Row | None:
    """Check the indexed span for a body and, when requested, a direct call.

    The index can give calls inside callbacks to the enclosing declaration.
    Check only the bounded spans selected for display, never an entire module.
    """
    start, end = symbol["start_line"], symbol["end_line"]
    if symbol["kind"] != "function" or not 0 <= end - start <= 512:
        return None
    lines = source.get(symbol["path"], {})
    try:
        text = "\n".join(lines[n] for n in range(start, end + 1))
    except KeyError:
        return None
    if len(text) > 64_000:
        return None
    data = ("package tour\n" + text + "\n").encode()
    try:
        root = lang_go.parse_go(symbol["path"], data).tree.root_node
    except bounded_parse.ParseTimeout:
        return None
    if root.has_error:
        return None
    for decl in root.named_children:
        if decl.type not in ("function_declaration", "method_declaration"):
            continue
        name = decl.child_by_field_name("name")
        body = decl.child_by_field_name("body")
        if body is None or name is None or name.text != symbol["name"].encode():
            continue
        if symbol["path"].endswith("_test.go") and not _go_test_signature(decl):
            continue
        if callee is None:
            return symbol
        # The index stores line numbers. Reject a matching name on a line
        # shared by a direct call and a call inside a function literal.
        direct: set[int] = set()
        nested: set[int] = set()
        package_function = callee["qualified_name"].count("::") == 1
        local: set[bytes] = set()
        references: set[bytes] = set()
        pending = [(decl, False)]
        while pending:
            node, inside = pending.pop()
            inside = inside or node.type == "func_literal"
            if not inside and package_function:
                local.update(_go_bindings(node))
            if (
                edges_treesitter._is_call(node, "call_expression", "go")
                and edges_treesitter._call_name(node, data) == callee["name"]
            ):
                if not inside and package_function:
                    references.add(_go_package_reference(node, data))
                # The synthetic package clause occupies row zero.
                (nested if inside else direct).add(start + node.start_point.row - 1)
            pending.extend((child, inside) for child in node.named_children)
        if b"" in references or local & references:
            return None
        allowed = direct - nested
        return next((site for site in sites if site["line"] in allowed), None)
    return None


def _lines(
    route: Route, source: Excerpts, compact: bool, token_budget: int
) -> tuple[str, list[str], str] | None:
    entry, site, target, test, use, other, other_sites = route
    called = entry if use["to_symbol_id"] == entry["symbol_id"] else target
    # The symbol store also holds overload declarations. A missing or
    # ellipsis-only ending cannot establish an implementation.
    end = source.get(target["path"], {}).get(target["end_line"], "").strip()
    if target["path"].endswith(".go"):
        confirmed = _go_body(entry, source, sites=(site, *other_sites), callee=target)
        if confirmed is None:
            return None
        site = confirmed
        verified = _go_body(test, source, sites=(use, *other), callee=called)
        if verified is None or not _go_body(target, source):
            return None
        use = verified
    elif not end or end.startswith("#") or re.search(r"\.\.\.[ \t;]*(?:#.*)?$", end):
        return None
    call = _quote(source, entry["path"], site["line"])
    usage = _quote(source, test["path"], use["line"])
    definition = _quote(source, target["path"], target["start_line"])
    if (
        not call
        or not usage
        or not definition
        or not _quote(source, entry["path"], entry["start_line"])
    ):
        return None
    lead = f"- {code(_loc(entry))} calls {code(str(site['line']) + ' → ' + _loc(target))}"
    link = f"- {code(_loc(test))} calls {code(called['name'])} at {code(usage)}"
    if compact:

        def fits(lines: list[str]) -> bool:
            return (
                not token_budget
                or reply_chars("\n".join(["## Indexed calls", *lines])) <= 4 * token_budget
            )

        if fits([lead, f"  {code(call)}", link]):
            return lead, [f"  {code(call)}"], link
        origin = code(f"{entry['path']}:{site['line']} {entry['name']}")
        lead = f"- {origin} → {code(_loc(target))}"
        link = f"- {code(test['path'] + ':' + str(use['line']))} → {code(called['name'])}"
        if fits([lead, link, code(usage)]):
            return lead, [link], code(usage)
        if fits([lead, link]):
            return lead, [], link
        return None
    nearby = []
    for row, key in ((entry, site["line"]), (target, target["start_line"])):
        label = "implementation" if row is target else "entry candidate"
        if row is entry and row["path"].endswith(".go") and _go_command(row):
            label = "Go command"
        if row is entry and entry["manifest"]:
            label = f"command declared at {code(entry['manifest'])}"
        nearby.append(f"- {code(_loc(row))} ({label})")
        first = row["start_line"]
        for line in sorted({first, key, key + 1, key + 2}):
            if line <= row["end_line"] and (snippet := _quote(source, row["path"], line)):
                nearby.append(f"  {code(snippet)}")
    # An assertion inside the same test can explain the example without
    # implying that every call in its body was executed.
    for n in range(use["line"] + 1, min(use["line"] + 9, test["end_line"] + 1)):
        snippet = _quote(source, test["path"], n)
        if snippet.partition(" ")[2].startswith("assert "):
            link += f"\n  {code(snippet)}"
            break
    return lead, nearby, link


def render(
    candidates: list[Route], source: Excerpts, *, compact: bool, token_budget: int
) -> list[str]:
    """Budget a complete path at a time. The count map also checks its original byte cost."""
    paths: list[str] = []
    nearby: list[str] = []
    tests: list[str] = []
    lines: list[str] = []
    for route in candidates:
        parts = _lines(route, source, compact, token_budget)
        if not parts:
            continue
        path, body, test = parts
        if compact:
            return ["## Indexed calls", path, *body, test]
        proposed = [
            "## Runtime tour",
            CALL_NOTE,
            "### Main paths",
            *paths,
            path,
            "### Entry points and nearby code",
            *nearby,
            *body,
            "## Test examples",
            *tests,
            test,
        ]
        if token_budget and estimate_tokens("\n".join(proposed)) > token_budget:
            continue
        lines = proposed
        paths.append(path)
        nearby.extend(body)
        tests.append(test)
        if len(paths) == 4:
            break
    return lines
