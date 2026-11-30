"""memory.for_file against live ClickHouse: a stored file reference serves a row for the
path it names (that path, a tail of it, or an absolute path ending in it), never for
another directory's file of the same name."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

PATH = "django/contrib/auth/models.py"
# key -> the `files` its row is written with
ROWS = {
    "exact": [PATH],
    "bare": ["models.py"],
    "tail": ["auth/models.py"],
    "absolute": ["/home/u/src/django/django/contrib/auth/models.py"],
    "same-name": ["django/db/migrations/operations/models.py"],
    "same-tail": ["tests/auth/models.py"],
    "longer": ["vendor/django/contrib/auth/models.py"],
    "root": ["Makefile"],
    "below-root": ["frontend/Makefile"],
    "absolute-below-root": ["/home/u/src/frontend/Makefile"],
}


def _served(base: str, token: str, org: str, namespace: str, path: str) -> set[str]:
    r = httpx.post(
        f"{base}/v1/memory.for_file",
        json={"org": org, "namespace": namespace, "path": path, "top_k": 50},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    assert r.status_code == 200, r.text
    return {h["memory_key"] for h in r.json()["hits"]}


def test_a_stored_reference_serves_its_row_for_the_path_it_names(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, namespace = unique_org("for-file-paths"), f"dev-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    for key, files in ROWS.items():
        r = httpx.post(
            f"{control_plane_url}/v1/memory.set",
            json={
                "org": org,
                "namespace": namespace,
                "agent": "claude-code",
                "memory_key": key,
                "value": f"The {key} note keeps its lock while it retries.",
                "files": files,
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0,
        )
        assert r.status_code == 200, r.text

    def served(path: str) -> set[str]:
        return _served(control_plane_url, token, org, namespace, path)

    # the path itself, a tail of it and an absolute path ending in it; neither another
    # directory's file of the same name nor a longer relative path
    named = {"exact", "bare", "tail", "absolute"}
    wait_until(lambda: served(PATH) == named, description=f"{PATH} to serve {sorted(named)}")
    assert served("./" + PATH) == named
    # another file of the same name is served the row that names a file by name alone
    assert served("django/db/models.py") == {"bare"}
    assert served("django/db/migrations/operations/models.py") == {"same-name", "bare"}
    # a path with no directory is the root's file: an absolute path may end in any
    # directory's file of that name
    assert served("Makefile") == {"root"}
    assert served("frontend/Makefile") == {"below-root", "root", "absolute-below-root"}
    assert served("models.py") == {"bare"}
