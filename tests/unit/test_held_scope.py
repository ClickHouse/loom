"""The filter an erasure's document statements carry for legal holds, as values: each
mode's fragment and parameters per table kind, which documents and originals each mode
keeps, the fallback to `outside` when the held lists do not fit HELD_PARAMS bound
parameters, and that the filter by address, and no other built under server/, names the
held originals the user's upload records name."""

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


def test_the_filter_by_address_alone_carries_the_held_originals_the_user_uploaded() -> None:
    """Fails when a replay's filter by address carries an original the held documents
    name that no upload record of the user names, drops one a record names, or when
    another form of the filter carries one. The filter by address carries those the
    records name (`held_uploads`), for the Postgres statement that keeps a user's upload
    records of them, whichever documents the replay's erasure waits on; a scope with no
    such original carries none. The filter of a run beside a hold names the erasable
    originals and no held one: in a held namespace a statement under it takes the rows
    of the erasable originals alone. Nor does a filter that leaves the held namespaces
    out, or one that keeps to what it names."""
    uploaded = (("legal", "sha-held"),)
    erasable = (("legal", "sha-free"),)
    held = HeldScope(
        namespaces=("legal",),
        docs=(("legal", "doc://a", ""),),
        doc_keys=(11,),
        held_uploads=uploaded,
        erasable_blobs=erasable,
    )
    for waited in ({("legal", "doc://a")}, set()):
        by_address = held.by_address(waited)
        assert by_address.held_blobs == uploaded and by_address.blobs == ()
    exclude = held.exclusion(ch_params.chunks)
    assert exclude is not None and exclude.blobs == (erasable,)
    assert exclude.held_blobs == ()
    assert held.outside().held_blobs == ()
    page = include(ch_params.chunks, [("legal", "doc://a")], [11], [21], [("legal", "sha-free")])
    assert page is not None and page.held_blobs == ()

    none_uploaded = HeldScope(namespaces=("legal",))
    assert none_uploaded.by_address(set()).held_blobs == ()


def _mode_of(call: ast.Call) -> ast.expr | None:
    """The `mode` a `DocFilter(...)` call passes, by keyword or as its first argument."""
    by_keyword = [k.value for k in call.keywords if k.arg == "mode"]
    return by_keyword[0] if by_keyword else call.args[0] if call.args else None


def test_every_filter_by_address_built_passes_the_held_originals_and_no_other_does() -> None:
    """Every `DocFilter(...)` call under server/ that marks its filter `by_address`
    passes `held_blobs`, and no other call does: the field's default names no original,
    and the delete of a user's upload records under a filter by address built with it
    keeps no record of a held original. The other forms need no such list: under each
    the delete takes, in a held namespace, the records of the originals it names alone,
    and none under `outside`."""
    unset: list[str] = []
    carrying: list[str] = []
    elsewhere: list[str] = []
    modes: set[str] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name != "DocFilter":
                continue
            mode = _mode_of(node)
            modes.add(str(mode.value if isinstance(mode, ast.Constant) else None))
            where = f"{path.relative_to(ROOT)}:{node.lineno}"
            passes = any(k.arg == "held_blobs" for k in node.keywords)
            marked = [k.value for k in node.keywords if k.arg == "by_address"]
            if not marked:
                if passes:
                    elsewhere.append(where)
                continue
            # A literal, so the scan knows the form the call builds.
            assert isinstance(marked[0], ast.Constant) and marked[0].value is True, where
            (carrying if passes else unset).append(where)
    assert modes == {"exclude", "outside", "include"}  # the scan reads every builder
    assert unset == [] and elsewhere == []
    assert carrying
