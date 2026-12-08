"""`import-okf` counts a failed write against its one concept, link or batch
and carries on, so the client raises RuntimeError for every failure: no
answer, a non-200 (named by the error envelope, never the raw body, which
quotes the concept back) and a body that is not JSON."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from server.cli import okf


def _client(handler: Any) -> okf._Client:
    c = okf._Client("http://loom", "tok")
    c._c = httpx.AsyncClient(base_url="http://loom", transport=httpx.MockTransport(handler))
    return c


@pytest.mark.parametrize(
    ("handler", "want"),
    [
        (
            lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=req)),
            "memory.set → no answer (ReadTimeout",
        ),
        (
            lambda req: httpx.Response(
                422,
                json={"detail": [{"msg": "Field required", "input": {"value": "SECRET"}}]},
            ),
            "memory.set → HTTP 422 validation_error: Field required",
        ),
        (lambda req: httpx.Response(200, text="<html>login</html>"), "not a JSON answer"),
    ],
)
async def test_every_failed_post_is_a_runtime_error_without_the_body(
    handler: Any, want: str
) -> None:
    c = _client(handler)
    try:
        with pytest.raises(RuntimeError) as ei:
            await c.post("memory.set", {"value": "SECRET"})
    finally:
        await c.close()
    assert want in str(ei.value)
    assert "SECRET" not in str(ei.value)


async def test_a_json_object_comes_back() -> None:
    c = _client(lambda req: httpx.Response(200, json={"status": "ok"}))
    try:
        assert await c.post("memory.set", {}) == {"status": "ok"}
    finally:
        await c.close()


async def test_a_suite_refusal_is_counted_and_names_the_hash(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a concept a required regression suite refused is printed without its
    whole hash (the capped error line cuts it after a long key), is not counted apart
    from other failures, or stops the import of the concepts after it."""
    import argparse
    import json

    from server.core.errors import ChecksRequiredError
    from server.memory.domain import okf_bundle
    from server.memory.domain.suite_gate import Held

    key, sha = "deploy_" + "window_" * 30, "c" * 64
    held = Held(key, "deploys", 3, "missing", 0, 0, 0, sha, False, ("o", "n", "a", "-", "-", key))
    refusal = ChecksRequiredError([held]).mark_value_carried()

    def _handler(req: httpx.Request) -> httpx.Response:
        if json.loads(req.content)["memory_key"] == key:
            return httpx.Response(409, json={"detail": refusal.to_detail()})
        return httpx.Response(200, json={"conflict_verdict": "clear"})

    def _planned(memory_key: str, path: str) -> tuple[okf_bundle.Concept, dict[str, Any]]:
        concept = okf_bundle.Concept(id=path, type="note", title=path, description="")
        payload = {"memory_key": memory_key, "session_id": "-", "memory_type": "semantic"}
        return concept, {**payload, "tags": []}

    args = argparse.Namespace(dry_run=False, verify=False, namespace="n", no_links=True)
    args.prune = False
    c = _client(_handler)
    try:
        n = await okf._import_concepts(
            c, "o", args, [_planned(key, "ops/deploys"), _planned("coffee", "me/coffee")], {}
        )
    finally:
        await c.close()

    assert (n["failed"], n["checks_required"], n["written"]) == (1, 1, 1)
    line = capsys.readouterr().err
    assert "ops/deploys.md: held by required regression suite 'deploys' (revision 3)" in line
    assert f"content hash {sha} " in line
    # The capped line alone would not have carried it.
    assert sha not in str(refusal.message)[:200]
    okf._print_import_summary(n, args, "o", 2, 0, 0, prune_skipped=False)
    assert "1 failed (1 refused by a required suite)" in capsys.readouterr().out
