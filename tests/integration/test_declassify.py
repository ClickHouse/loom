"""`governance.declassify` and `governance.labelled_list` against a live server: neither
tells a caller anything of a namespace it does not read.

A namespace another reader holds and one nobody registered answer the same: a declassify
that drops the first is refused as for the second, and a labelled list of either is
refused at the gate in the same words; the namespaces view of the caller's own namespace
names neither. The holder of both namespaces is answered, as the positive control. The
cases skip on a server that does not require sign-in, where every request is one person's.
"""

from __future__ import annotations

import uuid
from typing import Any

from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import needs_sign_in, ok, person, post

_KEY = "release_plan"


def _world(base: str) -> tuple[str, str, str, str]:
    """An org whose namespace `a` holds a memory its own admin wrote, a namespace `b`, and
    the name of a namespace nobody registered."""
    needs_sign_in(base)
    org, tag = unique_org("declassify-leak"), uuid.uuid4().hex[:6]
    a, b, nobody = f"dc-a-{tag}", f"dc-b-{tag}", f"dc-x-{tag}"
    admin_a = person(org, [a], "admin-a", "admin")
    ok(
        base,
        admin_a,
        "memory.set",
        {"org": org, "namespace": a, "agent": "ui", "memory_key": _KEY, "value": "Ship on Friday."},
    )
    return org, a, b, nobody


def _same(theirs: Any, absent: Any, real: str, random: str) -> None:
    assert theirs.status_code == absent.status_code, (theirs.text[:300], absent.text[:300])
    assert theirs.text.replace(real, "<ns>") == absent.text.replace(random, "<ns>")
    assert _KEY not in theirs.text


def test_governance_declassify_out_of_reach_answers_as_missing(control_plane_url: str) -> None:
    """B's admin dropping A from the labels of B's rows is refused as for a namespace
    nobody registered, and the dry run of the holder of both names A."""
    org, a, b, nobody = _world(control_plane_url)
    admin_b = person(org, [b], "admin-b", "admin")

    def dry_run(token: str, drop: str) -> Any:
        body = {"org": org, "namespace": b, "run": "r1", "drop_namespaces": [drop], "dry_run": True}
        return post(control_plane_url, token, "governance.declassify", body)

    theirs, absent = dry_run(admin_b, a), dry_run(admin_b, nobody)
    assert theirs.status_code == 404, theirs.text[:300]
    _same(theirs, absent, a, nobody)

    both = person(org, [a, b], "admin-ab", "admin")
    seen = dry_run(both, a)
    assert seen.status_code == 200, seen.text[:300]
    answer = seen.json()
    assert (answer["dry_run"], answer["count"], answer["dropped_namespaces"]) == (True, 0, [a])
    assert answer["preview_sha256"]


def test_governance_labelled_list_out_of_reach_answers_as_missing(control_plane_url: str) -> None:
    """B's viewer listing A's labelled rows is refused as for a namespace nobody
    registered, and B's namespaces view names neither; A's admin is offered A as a target."""
    org, a, b, nobody = _world(control_plane_url)
    viewer_b = person(org, [b], "viewer-b", "viewer")

    def listed(token: str, namespace: str, view: str) -> Any:
        body = {"org": org, "namespace": namespace, "view": view}
        return post(control_plane_url, token, "governance.labelled_list", body)

    for view in (
        "rows",
        "removal_lapsed",
        "declared_complete",
        "external_content",
        "target_counts",
    ):
        theirs, absent = listed(viewer_b, a, view), listed(viewer_b, nobody, view)
        assert theirs.status_code == 403, (view, theirs.text[:300])
        _same(theirs, absent, a, nobody)

    own = listed(viewer_b, b, "namespaces")
    assert own.status_code == 200, own.text[:300]
    assert a not in own.text and nobody not in own.text

    admin_a = person(org, [a], "admin-a", "admin")
    seen = listed(admin_a, a, "namespaces")
    assert seen.status_code == 200, seen.text[:300]
    assert {"namespace": a, "role": "target_admin", "pending": None} in seen.json()["namespaces"]
