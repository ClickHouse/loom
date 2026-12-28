"""The labelled outputs a person reviews, in this process over HTTP on a server that
requires a token (`test_write_label_rules.served`).

Bot x's runs read `r1`, or `r1` and `r2`, and x writes into `notes`, each row stored in the
derived shadow under that label:

- the rows view of `r1` lists them to a person who reads `notes` and holds `r1`'s
  declassify role, names the cited items that person reads and counts the others, and
  gives no title for a row whose label names a namespace the person does not read; the
  dry run of a declassify gives that row a count and no title;
- a cited document's title reads `masked`, where a value it holds stood, to a holder of
  the role whose grant lacks the value's field class, as a fetch of the document does;
- an admin of `notes` who does not read `r1` gets the target's counts alone, and the rows
  view of `r1` is refused;
- with `declassify_review` on `notes`, ten rows of one run are one `labelled_output` item
  of `r1`'s worklist until a confirm declassifies them, and the holder's sign-in answers
  that it declassifies; a group named as `r1`'s declassify role gives that to its members
  and to nobody else who reads `r1`;
- a read serves a row's label to a reader of its namespaces, and a reader of `notes`
  alone gets no row and no label;
- writes of content from outside Loom are counted by writer and day, with a drill-down;
  a Declared complete write waits in the target admin's worklist until a reviewed confirm.

The cases read the stored rows from ClickHouse, so they skip under the Postgres authority.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import field_access, namespace_labels
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo, authenticate_token, mint_token
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core.field_classes import MASKED
from server.knowledge.app import (
    item_links_read,
    item_links_write,
    links_expand,
    source_profile,
    source_sync,
)
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources as sources_store
from server.memory.app import declassify, run_reads
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from tests.integration._sources import seed_source
from tests.integration.test_write_label_rules import (  # noqa: F401 — fixture reuse
    NS,
    World,
    X,
    _read,
    served,
    world,
)

pytestmark = pytest.mark.asyncio

TEXT = "The review moved to Thursday afternoon."
LIST, OP = "governance.labelled_list", "governance.declassify"


def _person(w: World, subject: str, *namespaces: str, role: str = "admin") -> str:
    """A signed-in person's token, `role` on `notes` and on `namespaces`."""
    return mint_token(
        subject=subject,
        org=w.org,
        namespaces=[NS, *namespaces],
        roles=[role],
        ttl_seconds=600,
        is_service_account=False,
    )


async def _run(w: World, run: str, *read: str) -> None:
    """Bot x's run `run`, which read `read`."""
    await run_reads.begin(w.org, run, X)
    await _read(w.org, f"run:{run}", X, *read)


async def _remember(w: World, run: str, key: str, **more: Any) -> dict[str, Any]:
    """x's memory `key` in `notes`, citing the run `run`."""
    body = {"namespace": NS, "agent": "a", "memory_key": key, "value": f"{key}: {TEXT}"}
    return dict(await w.ok(w.x, "memory.set", {**body, "derived_from_run": run, **more}))


async def _listed(w: World, token: str, namespace: str, view: str, **more: Any) -> Any:
    return await w.op(token, LIST, {"namespace": namespace, "view": view, **more})


async def _waiting(w: World, token: str, namespace: str) -> int:
    """The `labelled_output` items of `namespace`'s worklist `token` is counted."""
    body = {"namespace": namespace, "kinds": ["labelled_output"], "count_only": True}
    answer = await w.ok(token, "namespace.worklist", {**body, "fresh": True})
    (kind,) = [k for k in answer["kinds"] if k["kind"] == "labelled_output"]
    return int(kind["total"])


async def _confirm(w: World, token: str, call: dict[str, Any]) -> dict[str, Any]:
    """The dry run of `call`, then its confirm."""
    dry = await w.ok(token, OP, {**call, "dry_run": True})
    body = {**call, "dry_run": False, "preview_sha256": dry["preview_sha256"]}
    return dict(await w.ok(token, OP, body))


async def _declassifies(token: str) -> bool:
    """What the sign-in's `declassifies` answers for `token`."""
    return await namespace_labels.declassifies(await authenticate_token(token))


async def test_the_rows_view_names_what_its_reader_reads_and_counts_the_rest(
    world: World,  # noqa: F811
) -> None:
    w = world
    holder = _person(w, "holder@example.com", "r1")
    agenda = {"namespace": NS, "agent": "a", "memory_key": "agenda", "value": TEXT}
    await w.ok(holder, "memory.set", agenda)
    keeper = _person(w, "keeper@example.com", "r2")
    secret = {"namespace": "r2", "agent": "a", "memory_key": "zqsecret", "value": TEXT}
    await w.ok(keeper, "memory.set", secret)
    await _run(w, "lo-one", "r1")
    cited = ["memory:notes/agenda", "memory:r2/zqsecret"]
    await _remember(w, "lo-one", "summary", derived_from=cited)
    await _run(w, "lo-two", "r1", "r2")
    await _remember(w, "lo-two", "joined")

    answer = await _listed(w, holder, "r1", "rows")
    assert answer.status_code == 200, answer.text[:400]
    assert "zqsecret" not in answer.text
    rows = {r["run"]: r for r in answer.json()["rows"]}
    assert set(rows) == {"lo-one", "lo-two"}, rows
    one, two = rows["lo-one"], rows["lo-two"]
    assert (one["kind"], one["target"], one["title"]) == ("memory", NS, "summary"), one
    assert (one["label_namespaces"], one["unreadable_namespaces"]) == (["r1"], 0)
    assert [(d["kind"], d["namespace"], d["id"]) for d in one["derived_from"]] == [
        ("memory", NS, "agenda")
    ]
    assert one["derived_from_unreadable"] == 1
    # The row whose label also names r2, which the holder does not read: a count, no title.
    assert (two["title"], two["label_namespaces"], two["unreadable_namespaces"]) == (
        None,
        ["r1"],
        1,
    )
    dry = await w.ok(holder, OP, {"namespace": NS, "run": "lo-two", "drop_namespaces": ["r1"]})
    assert (dry["count"], dry["titles"]) == (1, []), dry
    assert dry["unreadable"] == [{"unreadable_namespaces": 1, "rows": 1}], dry
    assert "joined" not in str(dry)

    # notes' admin who does not read r1: the target's counts, and no rows view of r1.
    admin = _person(w, "admin@example.com")
    counts = await _listed(w, admin, NS, "target_counts")
    assert counts.status_code == 200, counts.text[:400]
    assert counts.json()["counts"] == [{"target": NS, "unreadable_rows": 2, "lapsed_rows": 0}]
    refused = await _listed(w, admin, "r1", "rows")
    assert refused.status_code == 403, refused.text[:400]
    assert "summary" not in refused.text and "joined" not in refused.text


async def test_a_labelled_output_waits_in_the_worklist_until_it_is_declassified(
    world: World,  # noqa: F811
) -> None:
    w = world
    await _run(w, "lo-ten", "r1")
    for i in range(10):
        await _remember(w, "lo-ten", f"note-{i}")
    holder = _person(w, "holder@example.com", "r1")
    review = NamespaceLabelFacts(declassify_review=True)
    await namespace_labels.put_settings(w.org, NS, review, set_by="admin@example.com")

    assert await _waiting(w, holder, "r1") == 1
    assert await _declassifies(holder) is True
    reader = _person(w, "reader@example.com", "r1", role="viewer")
    assert await _waiting(w, reader, "r1") == 0
    assert await _declassifies(reader) is False

    done = await _confirm(w, holder, {"namespace": NS, "run": "lo-ten", "drop_namespaces": ["r1"]})
    assert (done["declassified"], done["moved_to_target"]) == (10, 10), done
    assert await _waiting(w, holder, "r1") == 0


async def test_a_group_named_as_the_declassify_role_gives_it_to_its_members(
    world: World,  # noqa: F811
) -> None:
    w = world
    member, other = "member@example.com", "other@example.com"
    await w.store.insert(
        "loom.principal_groups",
        [{"org": w.org, "group_id": "reviewers", "members": [member], "version": 1}],
    )
    await _run(w, "lo-group", "r1")
    await _remember(w, "lo-group", "outline")
    group = NamespaceLabelFacts(declassify_role="group:reviewers")
    await namespace_labels.put_settings(w.org, "r1", group, set_by="admin@example.com")

    for subject, holds in ((member, True), (other, False)):
        token = _person(w, subject, "r1", role="viewer")
        assert await _declassifies(token) is holds, subject
        listed = await _listed(w, token, "r1", "rows")
        assert listed.status_code == (200 if holds else 403), (subject, listed.text[:400])
    token = _person(w, member, "r1", role="viewer")
    (row,) = (await _listed(w, token, "r1", "rows")).json()["rows"]
    assert (row["title"], row["run"]) == ("outline", "lo-group"), row


async def _classed_document(
    w: World, ch: Any, monkeypatch: pytest.MonkeyPatch, uri: str, title: str, value: str
) -> None:
    """A document of `r1`'s source `plans` at `uri`, titled `title`, that holds `value`
    under the field `customer`, which the source's profile gives the class `customer_id`."""

    async def opened(*_: Any) -> bool:
        return True

    async def ready() -> None:
        return None

    # This process's writes run as on a fleet that runs the link writers and the grant column.
    for module, name in (
        (item_links_write, "links_open"),
        (item_links_write, "may_hold_rows"),
        (item_links_read, "fleet_at_cached"),
        (links_expand, "fleet_at_cached"),
    ):
        monkeypatch.setattr(module, name, opened)
    monkeypatch.setattr(field_access, "require_rollout", ready)
    seed_source(ch, w.org, "r1", "plans")
    src = await sources_store.get_source(w.org, "r1", "plans")
    assert src is not None
    rule = {"kind": "label_map", "entries": [{"match": ["cust-acme"], "value": value}]}
    facet = {"id": "customer", "field": "customer", "type": "keyword", "rule": rule}
    profile = SourceProfile.model_validate({"facets": [{**facet, "field_class": "customer_id"}]})
    admin = AuthInfo(
        subject="ops", org=w.org, namespaces=("r1",), roles=(Role.ADMIN,), is_service_account=False
    )
    bound = current_auth_var.set(admin)
    try:
        await source_profile.apply(src, profile)
    finally:
        current_auth_var.reset(bound)
    item = {"id": "one", "name": title, "modifiedTime": datetime.now(UTC).isoformat()}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(
            src,
            item,
            uri,
            f"The call with {value} moved to Thursday.\n",
            ingested_format="",
            extra_metadata={"labels": ["cust-acme"]},
        )


async def test_a_cited_documents_title_reads_masked_to_a_holder_whose_grant_lacks_its_field_class(
    world: World,  # noqa: F811
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rows view answers a cited document's title with a value the document
    holds under a field class to a holder of the declassify role whose grant lacks the
    class, when it withholds the title from an admin, who reads every class, or when a
    title under the statements' bound in characters and over it in bytes is not answered as
    stored."""
    w = world
    uri, value = "doc://made-up/one", "ACME-7"
    title = f"Call with {value} " + "é" * 120  # 137 characters, 257 bytes
    await _classed_document(w, ch_client, monkeypatch, uri, title, value)
    await _run(w, "lo-classed", "r1")
    await _remember(w, "lo-classed", "digest", derived_from=[f"knowledge:r1/{uri}"])

    holder = _person(w, "holder@example.com", "r1")
    (row,) = (await w.ok(holder, LIST, {"namespace": "r1", "view": "rows"}))["rows"]
    assert row["derived_from"] == [
        {"kind": "knowledge", "namespace": "r1", "id": uri, "title": title}
    ], row

    member = "member@example.com"
    await w.store.insert(
        "loom.principal_groups",
        [{"org": w.org, "group_id": "reviewers", "members": [member], "version": 1}],
    )
    group = NamespaceLabelFacts(declassify_role="group:reviewers")
    await namespace_labels.put_settings(w.org, "r1", group, set_by="admin@example.com")
    token = _person(w, member, "r1", role="viewer")
    listed = await _listed(w, token, "r1", "rows")
    assert listed.status_code == 200, listed.text[:400]
    assert value not in listed.text, listed.text[:400]
    (row,) = listed.json()["rows"]
    assert (row["title"], row["run"]) == ("digest", "lo-classed"), row
    masked = f"Call with {MASKED} " + "é" * 120
    assert row["derived_from"] == [
        {"kind": "knowledge", "namespace": "r1", "id": uri, "title": masked}
    ], row
    # The document holds the value in this world: a fetch masks it for the same reader.
    fetched = await w.ok(token, "knowledge.get", {"namespace": "r1", "source_uri": uri})
    assert MASKED in fetched["content"] and value not in str(fetched), fetched


async def test_a_read_serves_the_label_to_a_reader_of_its_namespaces_only(
    world: World,  # noqa: F811
) -> None:
    w = world
    await _run(w, "lo-read", "r1")
    await _remember(w, "lo-read", "plan")
    doc = {"namespace": NS, "source_uri": "notes/plan.md", "content": f"# Plan\n\n{TEXT}\n"}
    await w.ok(w.x, "knowledge.upsert", {**doc, "derived_from_run": "lo-read"})
    # No dashboard session and no item in the label: a read offers neither Publish nor Share,
    # and the row is not kept, so it offers no publication request.
    label = {
        "namespaces": ["r1"],
        "person_only": False,
        "lapsed": [],
        "can_disclose": False,
        "disclosure_target": None,
        "can_share": False,
        "can_request_publication": False,
    }
    memory = {"namespace": NS, "agent": "a", "memory_key": "plan"}
    document = {"namespace": NS, "source_uri": "notes/plan.md"}

    got = await w.ok(w.p1, "memory.get", memory)
    assert (got["found"], got.get("label")) == (True, label), got
    got = await w.ok(w.p1, "knowledge.get", document)
    assert got.get("label") == label, got

    by_score = {"namespace": NS, "agent": "a", "sort_by": "score"}
    listed = await w.ok(w.p1, "memory.list", by_score)
    assert [(e["memory_key"], e.get("label")) for e in listed["entries"]] == [("plan", label)]
    hidden_list = await w.ok(w.y, "memory.list", by_score)
    assert (hidden_list["total"], hidden_list["entries"]) == (0, [])

    hidden = await w.ok(w.y, "memory.get", memory)
    assert (hidden["found"], "label" in hidden) == (False, False), hidden
    absent = await w.op(w.y, "knowledge.get", document)
    assert "r1" not in absent.text and "label" not in absent.json(), absent.text[:400]


async def test_external_content_is_counted_by_writer_and_day_with_a_drill_down(
    world: World,  # noqa: F811
) -> None:
    w = world
    for i in range(5):
        key = f"feed-{i}"
        body = {"namespace": NS, "agent": "a", "memory_key": key, "value": f"{key}: {TEXT}"}
        wrote = await w.ok(w.x, "memory.set", {**body, "labels": []})
        assert wrote["input_namespaces"] == [], wrote
    admin = _person(w, "admin@example.com")
    counted = await _listed(w, admin, NS, "external_content")
    assert counted.status_code == 200, counted.text[:400]
    (group,) = counted.json()["external"]
    today = datetime.now(UTC).date().isoformat()
    writer = group["writer"]  # x's actor, as its writes' audit rows name it
    assert writer.endswith(":sa:x") and (group["day"], group["writes"]) == (today, 5), group

    drill = await _listed(w, admin, NS, "external_content", writer=writer, day=today)
    assert drill.status_code == 200, drill.text[:400]
    titles = sorted(r["title"] for r in drill.json()["declared"])
    assert titles == [f"feed-{i}" for i in range(5)], drill.json()


async def test_a_declared_complete_write_waits_for_its_targets_review(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On one server a write's audit row lands within its flush window, before the review
    # that follows reads it: the review need not leave out the last minute's writes.
    monkeypatch.setattr(declassify, "LANDED_S", 0)
    w = world
    flags = {"declares_derivation": True}
    declares = mint_token("sa:d", w.org, [NS], ["writer"], ttl_seconds=600, bot_flags=flags)
    body = {"namespace": NS, "agent": "a", "memory_key": "brief", "value": TEXT}
    await w.ok(declares, "memory.set", {**body, "labels": [], "derived_from_complete": True})
    admin = _person(w, "admin@example.com")
    review = NamespaceLabelFacts(declassify_review=True)
    await namespace_labels.put_settings(w.org, NS, review, set_by="admin@example.com")

    assert await _waiting(w, admin, NS) == 1
    listed = {"namespace": NS, "kinds": ["labelled_output"]}
    (entry,) = (await w.ok(admin, "namespace.worklist", listed))["entries"]
    assert (entry["target_kind"], entry["ref"]) == ("declared_complete", ""), entry
    done = await _confirm(w, admin, {"namespace": NS, "run": "", "reviewed": True})
    assert done["count"] == 1, done
    assert await _waiting(w, admin, NS) == 0
