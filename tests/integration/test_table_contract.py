"""A table source of contract 1 against this run's ClickHouse and a running server: a
table that marks its deletions in a column keeps the copy of a row it no longer holds
and retires the copy of a row it marks, and a snapshot table's copy of a row it no
longer holds is retired at the end of a whole listing.

The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from typing import Any, Literal

import pytest
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import HttpLoom
from loom_source_worker.service_backend import ServiceBackend, parse_profile

from tests.integration._resources import unique_org
from tests.integration.test_service_worker_turn import (
    _WORDS,
    DOCS,
    NAME,
    REPOSITORY,
    SERVICE,
    _Records,
    _until_idle,
)
from tests.integration.test_source_worker_turn_ch import HOST, _post


@pytest.mark.parametrize("mode", ["column", "snapshot"])
async def test_a_row_the_table_no_longer_holds_loses_its_copy_only_in_snapshot_mode(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    ch_client: Any,
    tmp_path: Path,
    mode: Literal["column", "snapshot"],
) -> None:
    """Fails when a full turn over a column table retires the copy of a row the table no
    longer holds, a column table keeps the copy of a row it marks deleted, or a full
    turn over a snapshot table keeps the copy of a row the table no longer holds."""
    base = control_plane_url
    org = worker_source_org(unique_org(f"table-{mode}"))
    records = _Records(ch_client, tmp_path)
    try:
        for number, word in enumerate(_WORDS, start=1):
            records.write(number, f"The {word} pump is primed before each shift.", minute=number)
        profile = parse_profile(json.dumps({**records.profile(), "deletion_mode": mode}).encode())
        backend = ServiceBackend([profile])
        administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
        made = _post(
            base,
            administrator,
            "knowledge.source.worker_assign",
            {
                "org": org,
                "namespace": DOCS,
                "name": NAME,
                "worker_subject": SERVICE,
                "reader": "table",
                "ref": "records",
                "generation": 1,
                "profile_digest": profile.digest,
                "selection": "listed",
                "changed_since": True,
                "items": [{"id": REPOSITORY}],
            },
        )
        assert made.status_code == 200 and made.json()["created"], made.text[:300]
        token = tmp_path / "loom-token"
        token.write_text(
            mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE)
        )
        token.chmod(0o400)
        loom = HttpLoom(origin=base, org=org, token=partial(read_token, token))
        reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")

        def shown() -> dict[str, Any]:
            listed = _post(base, reader, "knowledge.source.list", {"org": org, "namespace": DOCS})
            assert listed.status_code == 200, listed.text[:300]
            (source,) = listed.json()["sources"]
            return dict(source["sync"])

        def found(number: int) -> bool:
            """Whether a reader of the namespace finds the copy of record `number`."""
            query = f"{_WORDS[number - 1]} pump"
            search = {"org": org, "namespace": DOCS, "query": query, "top_k": 5}
            answer = _post(base, reader, "knowledge.search", search)
            assert answer.status_code == 200, answer.text[:300]
            return any(
                (hit.get("synced_from") or {}).get("document_id") == f"{REPOSITORY}#{number}"
                for hit in answer.json()["results"]
            )

        async def turn(*, full: bool) -> dict[str, Any]:
            at = {"org": org, "namespace": DOCS, "name": NAME, "full": full}
            asked = _post(base, writer, "knowledge.source.sync_now", at)
            assert asked.status_code == 200, asked.text[:300]
            await _until_idle(loom, backend)
            return shown()

        try:
            await _until_idle(loom, backend)
            sync = shown()
            assert (sync["status"], sync["documents_seen"], sync["changed"]) == ("ok", 30, 30)
            assert found(30)

            # Two rows leave the table, fewer than the share of a source one turn may
            # retire: a whole listing names neither.
            ch_client.command(
                f"ALTER TABLE {records.table} DELETE WHERE item_id IN {{gone:Array(String)}}",
                parameters={"gone": [f"{REPOSITORY}#29", f"{REPOSITORY}#30"]},
                settings={"mutations_sync": 2},
            )
            sync = await turn(full=True)
            assert (sync["status"], sync["documents_seen"]) == ("ok", 28)
            if mode == "snapshot":
                assert sync["removed"] == 2 and not found(30)
                return
            assert sync["removed"] == 0 and found(30)

            # A row the table marks deleted loses its copy at the next turn.
            records.write(1, "The quillfen pump is retired.", minute=60, deleted=1)
            sync = await turn(full=False)
            assert (sync["status"], sync["removed"]) == ("ok", 1)
            assert not found(1) and found(30)
        finally:
            await loom.aclose()
            await backend.aclose()
    finally:
        records.drop()
