"""A cell's bucket prefix is refused at registration when it shares objects with another
cell's (server/router/directory.py `_overlaps`; docs/architecture/cells.md, "Checked
continuously, not only at attach"), every root a cell writes under beside its prefix
counted."""

from __future__ import annotations

import inspect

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
        ("cells/a", "cells/a-scip", True),
        ("cells/a", "cells/a-offloads", True),
        ("cells/a", "cells/a-offloads/sub", True),
        ("cells/a-scip", "cells/a-offloads", False),
        ("cells/a", "cells/ab", False),
        ("cells/a", "cells/a-offloadsx", False),
        ("cells/a", "cells/b", False),
    ],
)
def test_two_prefixes_share_objects_when_a_root_of_one_holds_a_root_of_the_other(
    prefix: str, other: str, shared: bool
) -> None:
    assert directory._overlaps(prefix, other) is shared
    assert directory._overlaps(other, prefix) is shared


def test_every_key_prefix_the_object_store_builds_lies_in_a_root_the_check_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second cell whose prefix is any key prefix the first cell's object store builds
    (its roots, and the prefixes of an org, a namespace or an original under them) shares
    objects with the first, so a root added to the store without the check fails here."""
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
    assert [n for n, key in built.items() if not directory._overlaps("cells/a", key)] == []
