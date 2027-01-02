"""Connect a package entry to a definition and a test through indexed call sites."""

from __future__ import annotations

import ast
import re
from collections import Counter
from typing import Any, NamedTuple

from server.code.domain.draft_doc import code
from server.code.domain.extract import bounded_parse, lang_python, py_layouts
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


def production(path: str) -> bool:
    return (
        path.endswith(".py")
        and path.isprintable()
        and not is_test_path(path)
        and not is_ci_or_docs_path(path)
        and not py_layouts.is_vendored(path)
        and not _SUPPORT.search(path)
        and path.rsplit("/", 1)[-1] != "setup.py"
    )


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
    tested: dict[str, tuple[Row, Row]] = {}
    for use in uses:
        test = tests.get(use["from_symbol_id"])
        if (
            test
            and test["kind"] in ("function", "method")
            and _inside(use, test)
            and is_test_named(test["path"])
            and is_test_unit_path(test["path"])
            and test["path"].isprintable()
            and test["path"].endswith(".py")
            and test["name"].startswith("test")
        ):
            tested.setdefault(use["to_symbol_id"], (test, use))
    by_id = unique_spans(entries)
    found: list[Route] = []
    for site in sites:
        src, dst = site["from_symbol_id"], site["to_symbol_id"]
        caller, target = by_id.get(src), targets.get(dst)
        example = tested.get(src) or tested.get(dst)
        if (
            caller
            and target
            and src != dst
            and example
            and target["kind"] in ("function", "method")
            and production(target["path"])
            and _inside(site, caller)
        ):
            found.append(Route(caller, site, target, *example))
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
    return found


def _loc(row: Row) -> str:
    return f"{row['path']}:{row['start_line']} {row['name']}"


def _quote(source: Excerpts, path: str, number: int) -> str:
    line = source.get(path, {}).get(number, "").strip()
    if not line or not line.isprintable() or len(line) > 150:
        return ""
    return f"{number} {line}"


def _lines(
    route: Route, source: Excerpts, compact: bool, token_budget: int
) -> tuple[str, list[str], str] | None:
    entry, site, target, test, use = route
    called = entry if use["to_symbol_id"] == entry["symbol_id"] else target
    call = _quote(source, entry["path"], site["line"])
    usage = _quote(source, test["path"], use["line"])
    # The symbol store also holds overload declarations. A missing or
    # ellipsis-only ending cannot establish an implementation.
    end = source.get(target["path"], {}).get(target["end_line"], "").strip()
    if not end or end.startswith("#") or re.search(r"\.\.\.[ \t;]*(?:#.*)?$", end):
        return None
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
