"""Contract facts: the keys that tie a call in one repository to what another repository
defines or publishes. They are stored in `loom.code_contract_facets`, never in
`loom.code_test_facets`, whose readers (`code.tests_for`, the closest-test scoring)
must not see them.

The names are spelled so that a match is one `name IN keys` probe:

- `http_call`: a client call's `M /p` (an absolute path), `~M /p` (that path with its
  leading segments dropped) and `^M /p` (a path whose base URL is unknown, so the
  visible part is a tail of the real one). A route's `route_query_keys` meet a `~` row
  only with the route's full path and a `^` row only with the route's tails, so no
  derived spelling meets another derived one.
- `idl_def` / `idl_ref`: `<scheme>:<package>.<Tail>` and `~<scheme>:<last k
  components>.<Tail>` (`idl_names`).
- `pkg_export`: `<eco>:<package>` at the manifest; `pkg_import`:
  `<eco>:<package>#<Name>` at the import. A target's own keys are composed from its
  path and name at query time (`package_keys`).
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Sequence

HTTP_CALL = "http_call"
IDL_DEF = "idl_def"
IDL_REF = "idl_ref"
PKG_EXPORT = "pkg_export"
PKG_IMPORT = "pkg_import"

# The facet kinds `loom.code_contract_facets` holds: an HTTP client call, an IDL definition
# and a reference to it, a published package and an import from one. The server side of an
# HTTP contract is the `http_route` test facet, which stays in `loom.code_test_facets`.
CONTRACT_FACET_KINDS: frozenset[str] = frozenset(
    {HTTP_CALL, IDL_DEF, IDL_REF, PKG_EXPORT, PKG_IMPORT}
)

# The bounds of a file's contract rows. Changing one renames or drops stored rows.
MAX_FACETS_PER_FILE = 200  # not a setting: the rows stored per file
MAX_IMPORTS_PER_FILE = 100  # not a setting: the `pkg_import` rows among them
MAX_NAME = 200  # not a setting: a longer name stores no row
MAX_IDL_SUFFIX_DEPTH = 4  # not a setting: package components a `~` IDL row keeps
MAX_CALL_SUFFIXES = 3  # not a setting: `~` rows per absolute call path
MAX_PATH_SEGMENTS = 16  # not a setting: a call path of more segments stores no row

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
ANY_METHOD = "ANY"

# The languages whose files carry contract facts, and the manifests that publish a
# package. `TS_LANGS` mirrors `ingest_parse.TS_LANGS`, written out because a domain
# module imports no app module. `vue`, `svelte`, `astro` and `angular_template` are the
# languages a file parsed as TypeScript has by its path alone, which the backfill
# selects by.
TS_LANGS: frozenset[str] = frozenset({"typescript", "javascript"})
CONTRACT_LANGS: frozenset[str] = TS_LANGS | frozenset(
    {"python", "go", "proto", "thrift", "graphql"} | {"vue", "svelte", "astro", "angular_template"}
)
MANIFESTS: frozenset[str] = frozenset({"package.json", "pyproject.toml", "go.mod"})

HOLE = "{}"
_PLACEHOLDER_RE = re.compile(
    r"\$\{[^{}]*\}|\{[^{}/]*\}|<[^<>]+>|:[A-Za-z_]\w*|\*[A-Za-z_]\w*|%[sdvq]"
)
_SCHEME_HOST_RE = re.compile(r"^(?:https?:)?//[^/?#]*")
_LEADING_HOLES_RE = re.compile(r"^(?:\{\})+(?=/)")
_SLASHES_RE = re.compile(r"/{2,}")
_QUERY_RE = re.compile(r"[?#]")
_ASSET_EXTS = (".png", ".jpg", ".svg", ".css", ".js", ".ico", ".html", ".map")

# ecosystem -> (manifest basename, source extensions)
_ECOSYSTEMS: dict[str, tuple[str, tuple[str, ...]]] = {
    "npm": ("package.json", (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")),
    "pypi": ("pyproject.toml", (".py",)),
    "go": ("go.mod", (".go",)),
}


def is_contract_path(path: str, lang: str) -> bool:
    """Whether a file can state a contract fact: a file of a contract language or a
    package manifest. Every such file is key-diffed on ingest, so one that loses its
    last fact loses its rows."""
    return lang in CONTRACT_LANGS or posixpath.basename(path) in MANIFESTS


def _clean(path: str) -> str:
    """Query and fragment dropped, `//` collapsed, the trailing `/` stripped (root
    stays `/`)."""
    path = _SLASHES_RE.sub("/", _QUERY_RE.split(path, maxsplit=1)[0])
    return path.rstrip("/") or "/"


def _segments(path: str) -> list[str]:
    return [s for s in path.split("/") if s]


def _has_literal(segments: Sequence[str]) -> bool:
    return any(s.replace(HOLE, "") for s in segments)


def normalise_route(path: str) -> str:
    """A route path in the shape calls are stored in: scheme, host, query and fragment
    dropped; `{x}`, `:x`, `<t:x>`, `${…}`, `*x` and printf verbs become `{}`; `//`
    collapsed; a leading `/` and no trailing one (root stays `/`)."""
    path = _SCHEME_HOST_RE.sub("", _PLACEHOLDER_RE.sub(HOLE, path.strip()))
    return _clean(path if path.startswith("/") else "/" + path)


def _method(method: str) -> str:
    upper = method.upper()
    return upper if upper in METHODS else ANY_METHOD


def call_names(method: str, raw: str) -> list[tuple[str, float]]:
    """The stored spellings, with their confidence, of a client call of `method` on the
    URL `raw` as written (placeholders for what is not literal): `M /p` at 1.0 and up to
    three `~M /tail` at 0.6 for an absolute path, `^M /p` at 0.8 for a path after an
    unknown base; none for a URL with no usable path."""
    text = _PLACEHOLDER_RE.sub(HOLE, raw.strip())
    absolute = True
    if host := _SCHEME_HOST_RE.match(text):
        text = text[host.end() :] or "/"
    elif not text.startswith("/"):
        absolute = False
        if holes := _LEADING_HOLES_RE.match(text):
            text = text[holes.end() :]
        elif "/" in text:
            text = "/" + text
        else:
            return []
    path = _clean(text)
    segments = _segments(path)
    if (
        not segments
        or not _has_literal(segments)
        or len(segments) > MAX_PATH_SEGMENTS
        or len(path) > MAX_NAME
        or segments[-1].lower().endswith(_ASSET_EXTS)
    ):
        return []
    verb = _method(method)
    if not absolute:
        return [(f"^{verb} {path}", 0.8)]
    out = [(f"{verb} {path}", 1.0)]
    for k in range(1, MAX_CALL_SUFFIXES + 1):
        tail = segments[k:]
        if len(tail) < 2 or not _has_literal(tail):
            break
        out.append((f"~{verb} /{'/'.join(tail)}", 0.6))
    return out


def route_query_keys(route_name: str) -> list[str]:
    """The `http_call` names that call the route `route_name` (`<METHOD> <path>`, as the
    route facets store it): the exact and `~` spellings of its full path, and the `^`
    spellings of the path and of each tail with two segments and a literal one. `ANY`
    on either side meets every method; `PAGE` and `WS` routes take no HTTP call."""
    verb, _, raw = route_name.partition(" ")
    verb = verb.upper()
    if verb in ("PAGE", "WS") or not raw.strip():
        return []
    path = normalise_route(raw)
    segments = _segments(path)
    tails = [path] + [
        "/" + "/".join(segments[k:])
        for k in range(1, len(segments) - 1)
        if _has_literal(segments[k:])
    ]
    methods = [*METHODS, ANY_METHOD] if verb == ANY_METHOD else [verb, ANY_METHOD]
    keys: list[str] = []
    for m in methods:
        keys += [f"{m} {path}", f"~{m} {path}", *(f"^{m} {t}" for t in tails)]
    return keys


def idl_names(
    scheme: str, comps: Sequence[str], tail: str, *, every_suffix: bool
) -> list[tuple[str, float]]:
    """`<scheme>:<comps…>.<tail>` (`<scheme>:<tail>` with no comps) at 1.0 and the
    suffix rows `~<scheme>:<last k comps>.<tail>` at 0.7, from k = min(len(comps), 4):
    down to 2 for a reference (`every_suffix`), that one alone for a definition. A
    reference under a longer path meets a definition through the definition's suffix
    row; a one-component package matches exactly only."""
    parts = [c for c in comps if c]
    out = [(f"{scheme}:{'.'.join([*parts, tail])}", 1.0)]
    deepest = min(len(parts), MAX_IDL_SUFFIX_DEPTH)
    lowest = 2 if every_suffix else max(deepest, 2)
    out += [
        (f"~{scheme}:{'.'.join([*parts[-k:], tail])}", 0.7) for k in range(deepest, lowest - 1, -1)
    ]
    return out


def package_keys(
    path: str, symbol: str, owner: str, exports: Sequence[tuple[str, str]]
) -> list[str]:
    """The `pkg_import` names that import the symbol `symbol` (or, for a method, its
    class `owner`; '' otherwise) defined at `path`. `exports` are the (manifest path,
    `pkg_export` name) pairs of the symbol's namespace; the nearest manifest whose
    directory holds `path` and whose ecosystem fits the file decides. A Python module
    is also keyed under each parent package (a re-export); a Go name only when it is
    exported."""
    eco = next((e for e, (_m, exts) in _ECOSYSTEMS.items() if path.endswith(exts)), "")
    if not eco:
        return []
    manifest = _ECOSYSTEMS[eco][0]
    found: tuple[str, str] | None = None
    for mpath, export in exports:
        mdir = posixpath.dirname(mpath)
        if (
            posixpath.basename(mpath) == manifest
            and export.startswith(f"{eco}:")
            and (not mdir or path.startswith(mdir + "/"))
            and (found is None or len(mdir) > len(found[0]))
        ):
            found = (mdir, export.removeprefix(f"{eco}:"))
    if found is None:
        return []
    mdir, package = found
    name = owner or symbol
    rel = path[len(mdir) + 1 :] if mdir else path
    if eco == "npm":
        return [f"npm:{package}#{name}"]
    if eco == "go":
        sub = posixpath.dirname(rel)
        return (
            [f"go:{package}/{sub}#{name}" if sub else f"go:{package}#{name}"]
            if name[:1].isupper()
            else []
        )
    parts = rel.removeprefix("src/").removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return [f"pypi:{'.'.join(parts[:k])}#{name}" for k in range(len(parts), 0, -1)]
