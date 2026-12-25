"""Stewardship of a labelled memory over HTTP, on a server that enforces auth: bot x
reads restricted `r1` under a run and writes `summary` into `c`, so the row is stored in
`c`'s derived shadow with the label `[r1]`, and an admin of both puts it under
stewardship. A viewer of both lists the item; a viewer of `c` alone, whom `memory.get`
answers `found: false`, is listed no item and no count of it, `stewardship.get` answers
`found: false`, an admin of `c` alone is answered as for a key nobody holds, writing
nothing, and a person writing in `c` alone is answered as for an item not under
stewardship (docs/architecture/stewardship.md#how-a-state-is-derived). All of it holds
once x deletes the memory, whose tombstone carries the label. Skips on a server that
does not enforce auth (an auth-off server labels no write) and under the Postgres
authority, whose `live_revisions` serves no row of a shadow, so no admin can put the row
under stewardship there."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

VALUE = "The r1 incident review names three follow-ups for the platform team."


class _World:
    """One org with a restricted namespace `r1` and a target `c`, each name tagged so
    runs never share them."""

    def __init__(self, base: str, mint: Any) -> None:
        tag = uuid.uuid4().hex[:6]
        self.base, self.mint = base, mint
        self.org = unique_org("steward-label")
        self.r1, self.c = f"r1-{tag}", f"c-{tag}"
        with httpx.Client(base_url=base, timeout=30.0) as c:
            unsigned = {"org": self.org, "namespace": self.c, "memory_key": "k"}
            if c.post("/v1/memory.get", json=unsigned).status_code != 401:
                pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
            if c.get("/health").json().get("storage_authority") == "postgres":
                pytest.skip("live_revisions serves no shadow row under the Postgres authority")

    def token(self, *namespaces: str, role: str = "writer", subject: str = "") -> str:
        name = subject or f"sa:steward-label-{uuid.uuid4().hex[:6]}"
        return str(self.mint(org=self.org, namespaces=list(namespaces), roles=[role], subject=name))

    def post(self, token: str, op: str, body: dict[str, Any], run: str = "") -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        with httpx.Client(base_url=self.base, timeout=60.0) as c:
            return c.post(f"/v1/{op}", json={"org": self.org, **body}, headers=headers)

    def ok(self, token: str, op: str, body: dict[str, Any], run: str = "") -> dict[str, Any]:
        r = self.post(token, op, body, run)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def target(self, key: str) -> dict[str, str]:
        return {"namespace": self.c, "target_kind": "memory", "target_key": key, "agent": "x"}

    def listed(self, token: str) -> tuple[list[str], int]:
        out = self.ok(token, "stewardship.list", {"namespace": self.c})
        return sorted(i["target_key"] for i in out["items"]), int(out["counts"]["total"])

    def hidden_from_c(self) -> None:
        """What a caller of `c` alone is answered about `summary`, each the same as for
        `absent`, a key nobody holds and nobody assigned."""
        only_c = self.token(self.c, role="viewer")
        got = {"namespace": self.c, "agent": "x", "memory_key": "summary"}
        assert self.ok(only_c, "memory.get", got)["found"] is False
        assert self.listed(only_c) == (["plain"], 1)
        for key in ("summary", "absent"):
            told = self.ok(only_c, "stewardship.get", self.target(key))
            answer = (told["found"], told.get("item"), told.get("reviews", []))
            assert answer == (False, None, []), told
        c_admin = self.token(self.c, role="admin", subject=f"lead-{uuid.uuid4().hex[:6]}")
        person: str = self.mint(
            org=self.org,
            namespaces=[self.c],
            roles=["writer"],
            subject=f"ana-{uuid.uuid4().hex[:6]}@loom.test",
            is_service_account=False,
        )
        for key in ("summary", "absent"):
            body = {**self.target(key), "review_every_days": 60}
            r = self.post(c_admin, "stewardship.assign", body)
            assert r.status_code == 404 and f"no live memory {key} in" in r.text, r.text[:300]
            review = {**self.target(key), "result": "confirmed", "if_match_sha256": "0" * 64}
            r = self.post(person, "stewardship.review", review)
            refused = f"{key} is not under stewardship"
            assert r.status_code == 422 and refused in r.text, r.text[:300]


@pytest.mark.slow
def test_a_labelled_memorys_item_is_listed_only_to_readers_of_its_label(
    control_plane_url: str, mint_test_token: Any
) -> None:
    w = _World(control_plane_url, mint_test_token)
    x = w.token(w.r1, w.c, subject=f"sa:x-{uuid.uuid4().hex[:6]}")
    w.ok(
        x, "memory.set", {"namespace": w.r1, "agent": "x", "memory_key": "incident", "value": VALUE}
    )
    run = f"run-{uuid.uuid4().hex[:10]}"
    begin = {"namespace": w.c, "agent": "x", "run_id": run, "goal": "summarise"}
    w.ok(x, "run.begin", begin)
    incident = {"namespace": w.r1, "agent": "x", "memory_key": "incident"}
    assert w.ok(x, "memory.get", incident, run)["found"] is True
    summary = {"namespace": w.c, "agent": "x", "memory_key": "summary", "value": VALUE}
    assert w.ok(x, "memory.set", summary, run)["input_namespaces"] == [w.r1]
    plain = {
        "namespace": w.c,
        "agent": "x",
        "memory_key": "plain",
        "value": f"Plain {uuid.uuid4()}.",
    }
    assert w.ok(w.token(w.c), "memory.set", plain)["input_namespaces"] == []

    admin = w.token(w.c, w.r1, role="admin", subject=f"lead-{uuid.uuid4().hex[:6]}")
    for key in ("summary", "plain"):
        w.ok(admin, "stewardship.assign", {**w.target(key), "review_every_days": 90})
    assert w.listed(w.token(w.c, w.r1, role="viewer")) == (["plain", "summary"], 2)

    w.hidden_from_c()
    item = w.ok(admin, "stewardship.get", w.target("summary"))["item"]
    assert (item["review_every_days"], item["state"]) == (90, "never_reviewed")

    gone = w.ok(x, "memory.delete", {"namespace": w.c, "agent": "x", "memory_key": "summary"})
    assert gone["tombstoned"] is True, gone
    w.hidden_from_c()
    item = w.ok(admin, "stewardship.get", w.target("summary"))["item"]
    assert (item["review_every_days"], item["state"]) == (90, "missing")
    assert w.listed(w.token(w.c, w.r1, role="viewer")) == (["plain", "summary"], 2)
