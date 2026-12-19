"""The filter an erasure's document statements carry for legal holds, as values: each
mode's fragment and parameters per table kind, which documents and originals each mode
keeps, the fallback to `outside` when the held lists do not fit HELD_PARAMS bound
parameters, and that every filter built under server/ to leave held documents out names
the held originals."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from server.core import ch_params
from server.erasure.domain.held_scope import (
    HELD_PARAMS,
    DocFilter,
    HeldScope,
    include,
)

ROOT = Path(__file__).resolve().parents[2]


def _one_each(values: Sequence[Any]) -> Iterable[Sequence[Any]]:
    """A chunker that binds one value per parameter."""
    return [[v] for v in values]


SCOPE = HeldScope(
    namespaces=("legal",),
    docs=(("legal", "doc://a", "planning"), ("legal", "doc://b", "")),
    doc_keys=(11, 12),
    version_ids=(21,),
    blobs=(("legal", "sha-held"),),
    erasable_blobs=(("legal", "sha-free"),),
)


def test_exclude_skips_each_held_list_by_its_column() -> None:
    f = SCOPE.exclusion(ch_params.chunks)
    assert f is not None and f.mode == "exclude"
    sql, params = f.predicate("doc")
    assert sql == " AND cityHash64(namespace, source_uri) NOT IN {f_d0:Array(UInt64)}"
    assert params == {"f_d0": [11, 12]}
    sql, params = f.predicate("version")
    assert sql == " AND version_id NOT IN {f_v0:Array(UInt64)}" and params == {"f_v0": [21]}
    # An original goes outside the held namespaces, and inside only when erasable.
    sql, params = f.predicate("blob", sha="sha")
    assert sql == (
        " AND (namespace NOT IN {f_ns:Array(String)}"
        " OR (namespace, sha) IN {f_b0:Array(Tuple(String, String))})"
    )
    assert params == {"f_ns": ["legal"], "f_b0": [("legal", "sha-free")]}
    assert f.predicate("pending") == ("", {})


def test_exclude_with_nothing_held_binds_nothing_but_the_namespaces() -> None:
    f = HeldScope(namespaces=("legal",)).exclusion(ch_params.chunks)
    assert f is not None
    assert f.predicate("doc") == ("", {})
    sql, params = f.predicate("blob")
    assert sql == " AND (namespace NOT IN {f_ns:Array(String)})"
    assert params == {"f_ns": ["legal"]}


def test_lists_past_held_params_fall_back_to_outside() -> None:
    many = HeldScope(namespaces=("legal",), doc_keys=tuple(range(HELD_PARAMS + 1)))
    assert many.exclusion(_one_each) is None
    fits = HeldScope(namespaces=("legal",), doc_keys=tuple(range(HELD_PARAMS)))
    f = fits.exclusion(_one_each)
    assert f is not None and len(f.doc_keys) == HELD_PARAMS
    sql, _ = f.predicate("doc")
    assert sql.count("NOT IN") == HELD_PARAMS
    out = many.outside()
    assert out.predicate("doc") == (
        " AND namespace NOT IN {f_ns:Array(String)}",
        {"f_ns": ["legal"]},
    )
    assert out.predicate("version")[0] == out.predicate("blob")[0]
    assert out.predicate("pending") == ("", {})


def test_by_address_leaves_out_every_waited_held_document_past_what_one_exclusion_fits() -> None:
    """Fails when the filter by address stops at what one ClickHouse filter binds, names
    a document that is not held or a held one that is not waited on, holds keys a
    ClickHouse statement would read, or is not marked as one by address: a Postgres
    statement under it leaves out exactly the held addresses waited on, in the held
    order, as two arrays."""
    from server.erasure.store import steps_pg

    docs = tuple(("legal", f"doc://{i}", "") for i in range(HELD_PARAMS + 2))
    addresses = [(ns, uri) for ns, uri, _ in docs]
    many = HeldScope(namespaces=("legal",), docs=docs, doc_keys=tuple(range(len(docs))))
    assert many.exclusion(_one_each) is None
    f = many.by_address({*addresses, ("legal", "doc://not-held")})
    assert f == DocFilter(
        mode="exclude", docs=tuple(addresses), namespaces=("legal",), by_address=True
    )
    sql, args = steps_pg._pg_doc_filter(f)
    assert sql == (
        " AND NOT (namespace, source_uri) IN (SELECT * FROM unnest($3::text[], $4::text[]))"
    )
    assert list(zip(*args, strict=True)) == addresses
    # Waited on in part, in any order, and not at all: the held namespaces stay named.
    some = many.by_address({addresses[3], addresses[0]})
    assert some == DocFilter(
        mode="exclude", docs=(addresses[0], addresses[3]), namespaces=("legal",), by_address=True
    )
    assert many.by_address(set()) == DocFilter(
        mode="exclude", namespaces=("legal",), by_address=True
    )
    # The filters of a run beside a hold are not by address.
    fits = HeldScope(namespaces=("legal",), docs=docs[:1], doc_keys=(0,))
    page = include(ch_params.chunks, addresses[:1], [0], [], [])
    assert page is not None
    assert [x.by_address for x in (fits.exclusion(_one_each), fits.outside(), page)] == [
        False,
        False,
        False,
    ]


def test_include_keeps_to_what_it_names() -> None:
    f = include(ch_params.chunks, [("legal", "doc://a")], [11], [21, 22], [("legal", "s")])
    assert f is not None and f.mode == "include"
    sql, params = f.predicate("doc")
    assert sql == " AND (cityHash64(namespace, source_uri) IN {f_d0:Array(UInt64)})"
    assert params == {"f_d0": [11]}
    assert f.predicate("version") == (
        " AND (version_id IN {f_v0:Array(UInt64)})",
        {"f_v0": [21, 22]},
    )
    assert f.predicate("blob")[0] == (
        " AND ((namespace, toString(sha256)) IN {f_b0:Array(Tuple(String, String))})"
    )
    # A table holding no document of its own is left alone.
    assert f.predicate("pending") == (" AND 0", {})
    # An empty list names nothing.
    empty = include(ch_params.chunks, [("legal", "doc://a")], [11], [], [])
    assert empty is not None and empty.predicate("version") == (" AND 0", {})
    assert include(_one_each, [], list(range(HELD_PARAMS + 1)), [], []) is None


def test_which_objects_each_mode_keeps() -> None:
    exclude = SCOPE.exclusion(ch_params.chunks)
    assert exclude is not None
    assert exclude.keeps_object("legal", "sha-held")
    assert not exclude.keeps_object("legal", "sha-free")
    assert not exclude.keeps_object("other", "sha-held")

    outside = SCOPE.outside()
    assert outside.keeps_object("legal", "sha-free")
    assert not outside.keeps_object("other", "sha-held")

    # The originals of a filter cut into several parameters are one set.
    page = DocFilter(
        mode="include",
        blobs=((("legal", "sha-free"),), (("legal", "sha-also"),)),
        docs=(("legal", "doc://free"),),
    )
    assert not page.keeps_object("legal", "sha-free")
    assert not page.keeps_object("legal", "sha-also")
    assert page.keeps_object("legal", "sha-held")


def test_the_scope_keeps_every_original_of_a_held_namespace_but_the_erasable() -> None:
    assert SCOPE.keeps_object("legal", "sha-held")
    assert SCOPE.keeps_object("legal", "sha-unnamed")
    assert not SCOPE.keeps_object("legal", "sha-free")
    assert not SCOPE.keeps_object("other", "sha-held")
    assert HeldScope(namespaces=()).empty() and not SCOPE.empty()


def test_exclude_carries_the_held_originals_the_user_uploaded() -> None:
    """Fails when a filter that leaves the held documents out carries an original the
    held documents name that no upload record of the user names, or drops one a record
    names. It carries those the records name (`held_uploads`), for the Postgres statement
    that keeps a user's upload records of them: the filter of a run beside a hold and a
    replay's filter by address alike, whichever documents the replay's erasure waits on.
    A scope with no such original carries none. A filter that leaves the held namespaces
    out names none, as no record of a held namespace goes under it, nor does a filter that
    keeps to what it names."""
    named = (("legal", "sha-held"), ("legal", "sha-also"))
    uploaded = (("legal", "sha-held"),)
    held = HeldScope(
        namespaces=("legal",),
        docs=(("legal", "doc://a", ""),),
        doc_keys=(11,),
        blobs=named,
        held_uploads=uploaded,
    )
    exclude = held.exclusion(ch_params.chunks)
    assert exclude is not None and exclude.blobs == ()
    assert exclude.held_blobs == uploaded
    for waited in ({("legal", "doc://a")}, set()):
        by_address = held.by_address(waited)
        assert by_address.held_blobs == uploaded and by_address.blobs == ()
    assert held.outside().held_blobs == ()
    page = include(ch_params.chunks, [("legal", "doc://a")], [11], [21], [("legal", "sha-free")])
    assert page is not None and page.held_blobs == ()

    none_uploaded = HeldScope(namespaces=("legal",), blobs=named)
    exclude = none_uploaded.exclusion(ch_params.chunks)
    assert exclude is not None and exclude.held_blobs == ()
    assert none_uploaded.by_address(set()).held_blobs == ()


def _mode_of(call: ast.Call) -> ast.expr | None:
    """The `mode` a `DocFilter(...)` call passes, by keyword or as its first argument."""
    by_keyword = [k.value for k in call.keywords if k.arg == "mode"]
    return by_keyword[0] if by_keyword else call.args[0] if call.args else None


# The forms of the filter that carry no list of held originals, each with why no upload
# record of a held original goes under it.
_NO_HELD_ORIGINALS = {
    "outside": "it leaves every record of the held namespaces to the pages of originals",
    "include": "it takes the records of the originals it names alone, and names no held one",
}


def test_every_filter_built_to_leave_held_documents_out_passes_the_held_originals() -> None:
    """Every `DocFilter(...)` call under server/ passes `held_blobs`, unless its mode is a
    literal `_NO_HELD_ORIGINALS` exempts with its reason: the field's default names no
    original, and a filter that leaves held documents out with it keeps no upload record
    of a held original. The builders of the `exclude` form, the one of a run beside a
    hold and a replay's by address, pass the list."""
    unset: list[str] = []
    carrying: list[str] = []
    modes: set[str] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name != "DocFilter":
                continue
            mode = _mode_of(node)
            literal = mode.value if isinstance(mode, ast.Constant) else None
            modes.add(str(literal))
            if literal in _NO_HELD_ORIGINALS:
                continue
            where = f"{path.relative_to(ROOT)}:{node.lineno}"
            passes = any(k.arg == "held_blobs" for k in node.keywords)
            (carrying if passes else unset).append(where)
    assert modes == {"exclude", *_NO_HELD_ORIGINALS}  # the scan reads every builder
    assert unset == []
    assert carrying
