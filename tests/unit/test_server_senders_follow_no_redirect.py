"""A sender of the server, the extractor or the source worker sends its credential and
its body to the address it was given. One place asks a client to follow a redirect: the
factory of the shared clients in `server/clients/_http.py`, which follow one within the
scheme, host and port of the request. These scans read every module of the three
packages but the client commands, which `test_cli_no_redirect.py` covers."""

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
# Client libraries beside the one the senders use.
_OTHER_LIBRARIES = ("requests", "aiohttp", "urllib3", "httpcore", "http.client")


def _modules() -> Iterator[tuple[str, str, ast.Module]]:
    """Each module of the three packages outside `server/cli`: its path from the
    repository root, its text and its tree."""
    for package in _PACKAGES:
        for path in sorted((ROOT / package).rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            if name.startswith("server/cli/"):
                continue
            text = path.read_text(encoding="utf-8")
            yield name, text, ast.parse(text)


def test_the_standard_library_opens_a_request_in_one_module_only() -> None:
    """Fails when a module names a function or class of the standard library that
    opens a request, called or not: such a request follows a redirect with every
    header it holds. `local_models.py` reads pinned model files with no credential and
    checks each by hash; `py_library_methods.py` holds the names as text, in a table
    of library names."""
    found = {name: names for name, _, tree in _modules() if (names := opener_names(tree))}
    assert found == {
        "server/code/domain/extract/py_library_methods.py": [
            "build_opener",
            "install_opener",
            "urlopen",
            "urlretrieve",
        ],
        "server/embedding/local_models.py": ["urlopen()"],
    }


def test_only_the_shared_client_factory_asks_a_client_to_follow_a_redirect() -> None:
    """Fails when a call asks a client to follow a redirect, or leaves it to a value
    the scan cannot read, outside the factory of the shared clients (`True`, which its
    own send narrows to the request's scheme, host and port) and the tracker's read
    (`False`, or the client's default); or when a module beside the factory reads the
    request a redirect names, which is how a redirect gets followed by hand."""
    asked: dict[str, set[str]] = {}
    hops = set()
    for name, text, tree in _modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg in _FOLLOW:
                asked.setdefault(name, set()).add(ast.unparse(node.value))
        if re.search(r"\bnext_request\b", text):
            hops.add(name)
    assert {name: values for name, values in asked.items() if values != {"False"}} == {
        "server/clients/_http.py": {"True", "False"},
        "server/clients/linear.py": {"False if strict else httpx.USE_CLIENT_DEFAULT"},
    }
    assert hops == {"server/clients/_http.py"}


def test_no_other_http_client_library_is_imported() -> None:
    """Fails when a module imports a client library whose senders these scans do not
    read. Two modules name one: the cloud credential refresh opens the session its
    credential library sends with, and the query-history reader names an error class
    of its driver."""
    found: dict[str, set[str]] = {}
    for name, _, tree in _modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
            else:
                continue
            for library in _OTHER_LIBRARIES:
                if any(m == library or m.startswith(f"{library}.") for m in imported):
                    found.setdefault(name, set()).add(library)
    assert found == {
        "server/knowledge/app/query_history_sources.py": {"aiohttp"},
        "server/llm/vertex_auth.py": {"requests"},
    }
