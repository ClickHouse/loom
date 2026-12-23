"""An ingest write's label against a real ClickHouse (`labels.label_for_write` with
`Declared.implicit_empty()`, as `knowledge.source.worker.put` declares an upload of a
plain source): with no read recorded for its run or its token it is stored unlabelled and
declared `implicit`, counted by its op once its copy is stored and not when the label is
computed; once its token or its run read a namespace, that read labels it in place of
the implicit declaration, and a child run carries its parent's reads. The cases that
compute the label in this process write the run records to ClickHouse, so they skip under
the Postgres authority; the worker's put through a running server stores its copy in the
source's namespace with no label and audits the implicit declaration."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines, namespace_labels
from server.core import ch, pg
from server.memory.app import labels, run_reads
from server.memory.domain.labels import Claims, principal_of
from server.observability import run_context
from tests.integration._resources import unique_org
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    _assigned,
    _claimed,
    _copy_row,
    _post,
    _upload,
)

WORKER = principal_of(Claims("sa:sync", token_id="jti-sync", is_service_account=True))
PUT = SimpleNamespace(name="knowledge.source.worker.put", maturity="experimental", ingest=True)


async def _no_machine(name: str, **_: Any) -> None:
    return None


async def _ready() -> bool:
    return True


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    if pg.enabled():
        pytest.skip("the cases write the run records to ClickHouse")
    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(machines, "get", _no_machine)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", _ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", _ready)
    run_reads._families.clear()
    yield connected
    run_reads._families.clear()
    await connected.disconnect()


async def _read(org: str, key: str, *names: str) -> None:
    ident = run_reads.Ident(actor=WORKER.subject)
    await run_reads.store.insert(
        [run_reads._row(org, key, "read", n, 0, "", WORKER, ident) for n in names]
    )


async def _put_label(org: str) -> Any:
    ctx = labels.WriteContext(org, "c", PUT, None, WORKER, "")
    return await labels.label_for_write(ctx, labels.Declared.implicit_empty())


async def test_an_upload_no_run_read_for_is_declared_implicit_and_counted_once_stored(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        labels.metrics,
        "count_write_label_declared_empty",
        lambda op, declaration: counted.append((op, declaration)),
    )
    org = unique_org("ingest")
    got = await _put_label(org)
    assert (got.checked, got.entries, got.declaration) == (True, (), "implicit")
    assert labels.audit_fields(got, ())["declaration"] == "implicit"
    assert counted == []
    labels.count_declaration(PUT.name, got)
    assert counted == [(PUT.name, "implicit")]


async def test_a_read_of_the_workers_token_labels_its_upload(client: Any) -> None:
    org = unique_org("ingest")
    await _read(org, "tok:jti-sync::", "r1")
    got = await _put_label(org)
    assert ([e.split("#", 1)[0] for e in got.entries], got.declaration) == (["r1"], "")


async def test_a_child_run_carries_its_parents_reads(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("ingest")
    await run_reads.begin(org, "x0", WORKER)
    await _read(org, "run:x0", "r1")
    await run_reads.begin(org, "x1", WORKER, parent="x0")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "x1")
    got = await _put_label(org)
    assert [e.split("#", 1)[0] for e in got.entries] == ["r1"]
    assert got.declaration == ""


def test_a_plain_sources_put_is_stored_unlabelled_in_its_home_and_audited_implicit(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a worker's upload of a source whose options do not say `derived`, under
    a token no run of which recorded a read, is stored outside the source's namespace or
    with a label, or leaves no audit row declaring the implicit `labels: []`. The counter
    of implicit declarations lives in the server's process; the put's unit tests count
    it once the copy is stored (`test_source_worker_ops.py`)."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "ingest-put"
    )
    turn = _claimed(control_plane_url, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    text = "# Harbour rota\n\nThe tide bell is rung at noon by the harbour keeper."
    put = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.put",
        {**mine, **_upload("page-1", text)},
    )
    assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
    row = _copy_row(ch_client, org, put.json()["source_uri"])
    assert (row["namespace"], list(row["input_namespaces"])) == (HOME, [])
    assert (int(row["label_set_id"]), list(row["reach_removed"])) == (0, [])
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    ((subject,),) = ch_client.query(
        "SELECT subject FROM loom.audit_log WHERE org = {org:String} AND namespace = "
        "{ns:String} AND event_type = 'knowledge.source.worker.put'",
        parameters={"org": org, "ns": HOME},
    ).result_rows
    audited = json.loads(subject)
    assert (audited["declaration"], audited["label_checked"]) == ("implicit", True)
    assert audited["source_id"] == turn["source"]["source_id"]
