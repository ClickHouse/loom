"""A disclosure against a server of the base build, which has none (the N-1 lane): run it
with LOOM_BASE_URL naming such a server, as the rolling upgrade serves it beside N.

The drawer's preview (`memory.update_by_id` with `dry_run`) and every confirm
(`preview_sha256`) are refused 422 `UNKNOWN_ARGUMENT` (`arg_check.DRY_RUN_KEYS`), and the
editor's preview (`memory.set` with `dry_run` and `disclosure`) runs `memory.set`'s dry
run and names `disclosure` in `ignored_args`. None of them stores a row. The cases skip on
a server that applies disclosures, where `tests/integration/test_disclosure.py` runs.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import uuid

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import ok, person, post

_KEY = "release-plan"


def _base_build(base: str, token: str, org: str, ns: str) -> str:
    """The memory id of a row the caller wrote; skips on a server that applies a
    disclosure's dry run on `memory.update_by_id`."""
    wrote = ok(
        base,
        token,
        "memory.set",
        {"org": org, "namespace": ns, "agent": "ui", "memory_key": _KEY, "value": "Ship Friday."},
    )
    probe = post(
        base,
        token,
        "memory.update_by_id",
        {"org": org, "memory_id": wrote["memory_id"], "dry_run": True},
    )
    if probe.status_code != 422 or probe.json()["detail"].get("code") != "UNKNOWN_ARGUMENT":
        pytest.skip("the server applies disclosures: test_disclosure.py covers it")
    return str(wrote["memory_id"])


def test_a_base_build_stores_nothing_for_either_step(control_plane_url: str) -> None:
    org, ns = unique_org("disclose-n1"), f"dn1-{uuid.uuid4().hex[:6]}"
    token = person(org, [ns], "ana", "admin")
    memory_id = _base_build(control_plane_url, token, org, ns)
    target = {"target": ns, "disclose_items": []}
    for body in (
        {"memory_id": memory_id, "disclosure": {"target": ns}, "dry_run": True},
        {"memory_id": memory_id, "disclosure": target, "preview_sha256": "0" * 64},
    ):
        r = post(control_plane_url, token, "memory.update_by_id", {"org": org, **body})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "UNKNOWN_ARGUMENT"
    editor = {
        "org": org,
        "namespace": ns,
        "agent": "ui",
        "memory_key": "editor-note",
        "value": "Drafted in the editor.",
        "disclosure": {"target": ns},
        "dry_run": True,
    }
    out = ok(control_plane_url, token, "memory.set", editor)
    assert "disclosure" in out.get("ignored_args", []), out
    confirm = {**editor, "dry_run": False, "preview_sha256": "0" * 64}
    r = post(control_plane_url, token, "memory.set", confirm)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "UNKNOWN_ARGUMENT", r.text
    got = ok(
        control_plane_url,
        token,
        "memory.get",
        {"org": org, "namespace": ns, "agent": "ui", "memory_key": "editor-note"},
    )
    assert not got["found"]
