"""A cell's bucket prefix is refused at registration when it shares objects with another
cell's (server/router/directory.py `_overlaps`; docs/architecture/cells.md, "Checked
continuously, not only at attach"), every root a cell writes under counted: its prefix (the
originals), its compiler-tier parts' root and its context offloads' root
(server/core/object_store.py `ROOT_SUFFIXES`)."""

from __future__ import annotations

import inspect
import uuid

import pytest

from server.core import object_store
from server.router import directory
from server.settings import settings


@pytest.mark.parametrize(
    ("prefix", "other", "shared"),
    [
        ("cells/a", "cells/a", True),
        ("cells/a", "cells/a/sub", True),
        ("cells/a", "cells", True),
        ("cells/a", "", True),
        # Cell A's parts sit under `cells/a-scip/`: a cell with that prefix would have its
        # originals expired by A's lifecycle rule for the parts.
        ("cells/a", "cells/a-scip", True),
        ("cells/a", "cells/a-scip/x", True),
        # Cell A's offloads sit under `cells/a-offloads/`: A's offload sweep deletes a
        # day-old object there that no head of A names, another cell's original among them.
        ("cells/a", "cells/a-offloads", True),
        ("cells/a", "cells/a-offloads/sub", True),
        ("cells/a-scip", "cells/a-offloads", False),
        ("cells/a", "cells/ab", False),
        ("cells/a", "cells/a-scipper", False),
        ("cells/a", "cells/a-offloadsx", False),
        ("cells/a", "cells/b", False),
    ],
)
def test_two_prefixes_share_objects_when_a_root_of_one_holds_a_root_of_the_other(
    prefix: str, other: str, shared: bool
) -> None:
    assert directory._overlaps(prefix, other) is shared
    assert directory._overlaps(other, prefix) is shared


def test_the_router_counts_the_roots_the_object_store_writes_under(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The router keeps its own copy of the roots' suffixes, so it loads no object store
    client: it fails here when the two differ, and when a function of the object store
    reads `document_s3_prefix` other than the root builders, which is how a new root
    would be added without its suffix."""
    assert directory._ROOT_SUFFIXES == object_store.ROOT_SUFFIXES
    readers = {
        name
        for name, fn in vars(object_store).items()
        if inspect.isfunction(fn)
        and fn.__module__ == object_store.__name__
        and "document_s3_prefix" in inspect.getsource(fn)
    }
    assert readers == {"roots", "root_prefix", "scip_root", "offload_root"}
    monkeypatch.setattr(settings, "document_s3_prefix", "cells/a")
    expected = [object_store.root_prefix(), object_store.scip_root(), object_store.offload_root()]
    assert object_store.roots() == expected


def test_every_key_prefix_the_object_store_builds_lies_in_one_of_its_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each key prefix the object store builds (its roots, and the prefixes of an org, a
    namespace or an original under them) and each key it writes (an original, an offload, a
    compiler-tier part) lies inside one of the roots the router counts, not above them,
    where a cell the check admits could share its objects."""
    monkeypatch.setattr(settings, "document_s3_prefix", "cells/a")
    built = {}
    for name, fn in vars(object_store).items():
        if not (inspect.isfunction(fn) and fn.__module__ == object_store.__name__):
            continue
        if name.startswith("_") or not name.endswith(("_root", "_prefix")):
            continue
        params = inspect.signature(fn).parameters.values()
        args = ["x"] * sum(p.kind is p.POSITIONAL_OR_KEYWORD for p in params)
        built[name] = fn(*args)
    assert {"root_prefix", "scip_root", "offload_root", "offload_prefix"} <= set(built)
    # The whole keys the store writes: an original, an offload and a compiler-tier part.
    placement = object_store.new_scip_placement("x", "x", 1)
    built["new_location"] = object_store.new_location("x", "x", "0" * 64).key
    built["offload_location"] = object_store.offload_location("x", "x", "x", "0" * 32).key
    built["scip_part_location"] = object_store.scip_part_location(placement, 1, uuid.uuid4()).key
    roots = tuple(f"cells/a{suffix}/" for suffix in directory._ROOT_SUFFIXES)
    assert [name for name, key in built.items() if not key.startswith(roots)] == []
