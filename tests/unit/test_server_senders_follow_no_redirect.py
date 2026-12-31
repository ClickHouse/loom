"""A sender of the server, the extractor or the source worker sends its credential and
its body to the address it was given. One place asks a client to follow a redirect: the
factory of the shared clients in `server/clients/_http.py`, which follow one within the
scheme, host and port of the request. Two modules read an address a redirect names:
`server/clients/recording.py`, a transcript link on the store's hosts, without the
token, and the source worker's sitemap reader, one redirect within its own origin. A
client of the ClickHouse driver follows a redirect unless its builder stops it, so one
module builds the client of a ClickHouse that is not the deployment's own. These scans
read every module of the three packages, the client commands of `server/cli` with them;
the commands' use of the standard library's openers is the one scan
`test_cli_no_redirect.py` holds."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

from tests.unit.opener_names import opener_names

ROOT = Path(__file__).resolve().parents[2]
_PACKAGES = ("server", "extractor/loom_extractor", "source_worker/loom_source_worker")
# The keyword a client library takes for whether it follows a redirect.
_FOLLOW = frozenset({"follow_redirects", "allow_redirects"})
# The keyword's name as a text or as an attribute a module assigns: no keyword to read.
_FOLLOW_UNREAD = re.compile(
    r"""["'](follow|allow)_redirects["']|\.(follow|allow)_redirects\s*=(?!=)"""
)
# Client libraries beside the one the senders use.
_OTHER_LIBRARIES = ("requests", "aiohttp", "urllib3", "httpcore", "http.client")
# The ClickHouse driver, the functions of it that build a client, and its client classes.
_DRIVER = ("clickhouse_connect",)
_DRIVER_FACTORIES = frozenset(
    {"get_client", "get_async_client", "create_client", "create_async_client"}
)
_DRIVER_CLIENTS = frozenset({"AsyncClient", "HttpClient"})


def _modules() -> Iterator[tuple[str, str, ast.Module]]:
    """Each module of the three packages: its path from the repository root, its text
    and its tree."""
    for package in _PACKAGES:
        for path in sorted((ROOT / package).rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            yield name, text, ast.parse(text)


def _taken(tree: ast.Module, libraries: tuple[str, ...] = _OTHER_LIBRARIES) -> list[str]:
    """Each name `tree` takes from a library in `libraries`, sorted: once where it is
    imported and once for each use, a use that is called ending in `()`."""

    def of_a_library(dotted: str) -> bool:
        return any(dotted == lib or dotted.startswith(f"{lib}.") for lib in libraries)

    found: list[str] = []
    bound: dict[str, str] = {}  # a name of the module -> the dotted name it stands for
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.partition(".")[0]
                if of_a_library(alias.name):
                    found.append(alias.name)
                    bound[alias.asname or top] = alias.name if alias.asname else top
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                dotted = f"{node.module}.{alias.name}"
                if of_a_library(dotted):
                    found.append(dotted)
                    bound[alias.asname or alias.name] = dotted
    if not bound:
        return found
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    inner = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name | ast.Attribute) and id(node) not in inner:
            head, dot, rest = ast.unparse(node).partition(".")
            dotted = f"{bound.get(head, '')}{dot}{rest}"
            if head in bound and of_a_library(dotted):
                found.append(f"{dotted}()" if id(node) in called else dotted)
    return sorted(found)


def test_the_standard_library_opens_a_request_only_to_fetch_pinned_models() -> None:
    """Fails when a module names a function or class of the standard library that
    opens a request, called or not: such a request follows a redirect with every
    header it holds. `local_models.py` reads pinned model files with no credential,
    checks each by hash and each redirect's host before it follows it; the extractor's
    `stt/models.py` fetches pinned model files at image build with no credential and
    checks each by hash; `py_library_methods.py` holds the names as text, in a table
    of library names; `remote_ch.py` names the `urlopen` of the driver's urllib3 pool, not
    the standard library's, where it wraps it to send every request with `redirect=False`.
    The client commands are left to the scan of `test_cli_no_redirect.py`, which holds the
    openers they name."""
    found = {
        name: names
        for name, _, tree in _modules()
        if not name.startswith("server/cli/") and (names := opener_names(tree))
    }
    assert found == {
        "extractor/loom_extractor/stt/models.py": ["urlopen()"],
        "server/code/domain/extract/py_library_methods.py": [
            "build_opener",
            "install_opener",
            "urlopen",
            "urlretrieve",
        ],
        "server/core/remote_ch.py": ["urlopen", "urlopen"],
        "server/embedding/local_models.py": ["build_opener()"],
    }


def test_only_the_shared_client_factory_asks_a_client_to_follow_a_redirect() -> None:
    """Fails when a call asks a client to follow a redirect, or leaves it to a value
    the scan cannot read, outside the factory of the shared clients (`True`, which its
    own send narrows to the request's scheme, host and port) and the tracker's read
    (`False`, or the client's default); when a module beside the factory holds the
    keyword's name as a text or assigns an attribute of that name; or when a module
    handles a redirect by hand that is not one of five, by the names those use. The
    factory reads the request a redirect names. `_vendor.py` and `github_issues.py` raise
    `Redirected` with the address a redirect names, and `recording.py` reads that
    address; `source_probes.py` takes GitHub's `Redirected` for a repository the token
    cannot read and follows none. The sitemap reader also follows one by hand, by the
    status and `Location` this scan does not read, and its profile option shares the
    keyword's name: it sends through a transport, which follows none, and
    `test_sitemap_reader.py` holds it to one hop within its origin."""
    asked: dict[str, set[str]] = {}
    unread, hops, moved = set(), set(), set()
    for name, text, tree in _modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg in _FOLLOW:
                asked.setdefault(name, set()).add(ast.unparse(node.value))
        if _FOLLOW_UNREAD.search(text):
            unread.add(name)
        if re.search(r"\bnext_request\b", text):
            hops.add(name)
        if re.search(r"\b(Redirected|has_redirect_location)\b", text):
            moved.add(name)
    assert {name: values for name, values in asked.items() if values != {"False"}} == {
        "server/clients/_http.py": {"True", "False"},
        "server/clients/linear.py": {"False", "False if strict else httpx.USE_CLIENT_DEFAULT"},
    }
    assert unread == {
        "server/clients/_http.py",
        "source_worker/loom_source_worker/readers/sitemap.py",
    }
    assert hops == {"server/clients/_http.py"}
    assert moved == {
        "server/clients/_vendor.py",
        "server/clients/github_issues.py",
        "server/clients/recording.py",
        "server/knowledge/app/source_probes.py",
    }


def test_one_module_builds_the_client_of_another_clickhouse() -> None:
    """Fails when a module builds a client of the ClickHouse driver and this list does
    not hold it: a function of the driver that builds one, named or called, or a call of
    one of its client classes. The driver's clients follow a redirect. `remote_ch.py`
    builds the client of a ClickHouse that is not the deployment's own (a tracker host,
    a query-history source, a live source, a record database) from the driver's class
    and wraps the request method of each session it opens, so that none follows one, and
    the blocking client of a ClickHouse a URL names (an absorb's source, a deployment
    move's stores) on a pool whose every request is sent with `redirect=False`:
    `test_remote_ch_follows_no_redirect.py` holds what such a client sends. Every other
    module builds a client of the ClickHouse the `LOOM_CH_*` settings name, which no
    host check vets: the serving and analyst clients, the migration runner, the
    preflight, the reader probe of the set-up command, a SQL user's login and the
    telemetry exporter. `chdb.py` opens the embedded engine, which has no connection."""
    found: dict[str, list[str]] = {}
    for name, _, tree in _modules():
        built = [
            taken
            for taken in _taken(tree, _DRIVER)
            if (last := taken.removesuffix("()").rpartition(".")[2]) in _DRIVER_FACTORIES
            or (taken.endswith("()") and last in _DRIVER_CLIENTS)
        ]
        if built:
            found[name] = built
    assert found == {
        "server/cli/ch_setup.py": ["clickhouse_connect.get_client()"],
        "server/core/ch.py": ["clickhouse_connect.get_async_client()"],
        "server/core/chdb.py": ["clickhouse_connect.get_client()"],
        "server/core/remote_ch.py": [
            "clickhouse_connect.driver.asyncclient.AsyncClient()",
            "clickhouse_connect.get_client()",
        ],
        "server/core/schema/migrate.py": ["clickhouse_connect.get_client()"],
        "server/core/schema/preflight.py": ["clickhouse_connect.get_client()"],
        "server/insights/store/sql_access.py": ["clickhouse_connect.get_client()"],
        "server/observability/otel_exporters.py": ["clickhouse_connect.get_client()"],
    }


def test_no_other_http_client_library_is_imported() -> None:
    """Fails when a module takes a name from a client library whose senders these
    scans do not read, or one of the eight modules that do takes another name or uses
    its name once more. The cloud credential refresh opens the one session its
    credential library sends with. The builder of a client for another ClickHouse names
    the session and response classes its driver sends with, where it wraps the session's
    request method, and its classifier of such a client's failures names one error class,
    as the classifier of the server's own ClickHouse client does.
    The three command modules name error and message classes of the standard library's
    client and open no connection with it; the local model download names its error
    class, which a response cut short raises through the opener the scan above holds.
    `knowledge.source.locate` names the base error class of the library the ClickHouse
    driver sends with, which a streamed body that breaks once the response has opened
    raises through the driver unwrapped, so that it answers that read 503; it opens no
    connection."""
    found = {name: names for name, _, tree in _modules() if (names := _taken(tree))}
    assert found == {
        "server/cli/_client.py": [
            "http.client",
            "http.client.HTTPException",
            "http.client.HTTPMessage",
            "http.client.InvalidURL",
            "http.client.InvalidURL.__name__",
        ],
        "server/cli/_ingest_http.py": [
            "http.client",
            "http.client.InvalidURL",
            "http.client.InvalidURL",
            "http.client.InvalidURL.__name__",
        ],
        "server/cli/local_llm_preset.py": [
            "http.client",
            "http.client.HTTPException",
            "http.client.HTTPException",
        ],
        "server/core/ch_errors.py": ["aiohttp", "aiohttp.ClientConnectorError"],
        "server/core/remote_ch.py": [
            "aiohttp",
            "aiohttp.ClientConnectionError",
            "aiohttp.ClientResponse",
            "aiohttp.ClientSession",
        ],
        "server/embedding/local_models.py": ["http.client", "http.client.HTTPException"],
        "server/knowledge/app/source_locate.py": ["aiohttp", "aiohttp.ClientError"],
        "server/llm/vertex_auth.py": ["requests.Session", "requests.Session()"],
    }
