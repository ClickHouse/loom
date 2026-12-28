"""A person's disclosure of a kept or labelled row, and of a new write, to the readers of
its own target, in this process over HTTP (`disclosure_world`).

The preview names the items the server fills from the row, counts the target's readers
and how many of them read it for the first time, and stores nothing. The confirm with the
preview's hash and every item stores the row without its items: a labelled row in place,
a kept row as a copy into the target, the kept row as it was. It is audited, journalled
and listed under the target's Disclosures, which names the items only to a viewer every
item's list admits; the audit row names none. The target is the row's own, bound before
any check. Each refusal stores nothing and names no item. A write that declares its
derivation complete after an item read is kept as any write drawn from that read is: the
declaration covers namespaces, not items.
"""

from __future__ import annotations

import json
import time
import uuid

import pytest

from server.auth import machines, namespace_labels
from server.auth.jwt import mint_token
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import label_scope
from server.core.errors import (
    DISCLOSURE_RIGHTS_TEXT,
    DISCLOSURE_TARGET_TEXT,
    DISCLOSURE_WRITER_TEXT,
)
from server.identity.app.readers import READERS_EXPAND_MAX
from server.memory.app import run_reads
from server.memory.app.disclose_row import DRY_RUN_ALONE_TEXT
from server.memory.domain.labels import Claims, principal_of
from server.memory.domain.run_reads import ITEM
from server.settings import settings
from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SESSION,
    SHADOW,
    TEXT,
    Disclosing,
    detail,
    disclosing,
    item_id,
    kept_entries,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

# A second target, which x writes and l administers.
T2 = "eng-two"


def _refused(r, status: int, **expected: str) -> dict:
    assert r.status_code == status, r.text
    got = detail(r)
    assert expected.items() <= got.items(), got
    assert "knowledge:" not in r.text
    return got


async def test_a_labelled_row_is_previewed_then_published_in_place(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    memory_id = await d.labelled("labelled-note", w.item_p)
    assert not await d.writes.served("r", "labelled-note")
    r = await d.preview(memory_id)
    assert r.status_code == 200, r.text
    out = r.json()
    preview = out["disclosure_preview"]
    assert (out["updated"], out["dry_run"]) == (False, True)
    assert preview["items"] == [item_id(w.item_p)] and preview["item_count"] == 1
    # x, l and r read `eng`; `P`'s list leaves r out.
    assert (preview["target_readers"], preview["newly_reading"]) == (3, 1)
    assert not await d.writes.served("r", "labelled-note")
    assert await d.audit_rows() == []

    done = await d.confirm(memory_id, preview)
    assert done.status_code == 200 and done.json()["updated"] is True, done.text
    assert await d.writes.served("r", "labelled-note")
    (head,) = await d.writes.heads("labelled-note")
    assert int(head["item_set_id"] or 0) == 0
    (audited,) = await d.audit_rows()
    subject = json.loads(audited["subject"])
    assert "knowledge:" not in audited["subject"] and "items" not in subject
    assert (subject["target"], subject["item_count"]) == (ENG, 1)
    assert await d.writes.items_of(int(subject["item_set"])) == {w.item_p}
    # A copy under a random id: the items' own set id is a digest a guess can be checked
    # against.
    assert int(subject["item_set"]) != label_scope.item_set_id([w.item_p])
    assert subject["person"] == "x" and subject["from_memory_id"] == memory_id
    assert [(j["effect"], j["namespace"]) for j in await d.journal_rows()] == [("widening", ENG)]
    # r reads `eng`'s audit rows, and `P`'s list leaves r out.
    seen = await d.call("r", "audit.list", {"namespace": ENG, "event_type": "memory.disclosed"})
    assert seen.status_code == 200 and len(seen.json()["rows"]) == 1, seen.text
    assert "knowledge:" not in seen.text
    view = {"namespace": ENG, "view": "disclosures"}
    listed = await d.call("xd", "governance.labelled_list", view)
    assert listed.status_code == 200, listed.text
    (row,) = listed.json()["disclosures"]
    assert row["item_count"] == 1 and row["items"][0]["id"] == item_id(w.item_p)
    # Another admin of `eng`, whom `P`'s list leaves out, gets the source's count alone.
    await d.grant("r", ENG, "admin", version=2)
    counted = await d.call(d.dashboard("r", ENG), "governance.labelled_list", view)
    assert counted.status_code == 200, counted.text
    (row,) = counted.json()["disclosures"]
    assert row["items"] is None and sum(s["count"] for s in row["sources"]) == 1, row
    assert "knowledge:" not in counted.text


async def test_a_kept_row_is_published_as_a_copy_and_stays_kept(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    memory_id = await d.kept("kept-note", w.item_p)
    for who in ("l", "r"):
        assert not await d.writes.served(who, "kept-note", user_id="x"), who
    preview = await d.disclose(memory_id)
    assert preview["items"] == [item_id(w.item_p)]
    heads = await d.writes.heads("kept-note")
    kept = [h for h in heads if kept_entries(h["entries"])]
    copies = [h for h in heads if not kept_entries(h["entries"])]
    assert len(kept) == 1 and len(copies) == 1, heads
    assert int(copies[0]["item_set_id"] or 0) == 0
    assert kept_entries(kept[0]["entries"]) == ["user:x#kept"]
    for who in ("l", "r"):
        assert await d.writes.served(who, "kept-note", user_id="x"), who


@pytest.mark.parametrize(
    ("more", "stored"),
    [
        (
            {"source_class": "external", "source_trace": "https://wiki.example.com/plan"},
            ("external", ""),
        ),
        ({"source_trace": "conversation:s1"}, ("extracted", "conversation:")),
    ],
)
async def test_a_published_copy_keeps_its_class_and_names_no_source(
    disclosing: Disclosing,  # noqa: F811
    more: dict[str, str],
    stored: tuple[str, str],
) -> None:
    d, w = disclosing, disclosing.w
    await d.writes.read(w.item_p)
    kept = await d.writes.ok("sourced-note", TEXT, **more)
    assert kept["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, kept
    await d.disclose(str(kept["memory_id"]))
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "sourced-note", "user_id": "x"}
    got = await w.ok("l", "memory.get", body)
    assert (got["source_class"], got["source_trace"] or "") == stored, got


async def test_a_new_write_is_previewed_then_stored_without_its_items(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    await d.writes.read(w.item_p)
    body = {
        "namespace": ENG,
        "agent": AGENT,
        "memory_key": "new-note",
        "value": TEXT,
        "disclosure": {"target": ENG},
        "dry_run": True,
    }
    r = await d.call("xd", "memory.set", body)
    assert r.status_code == 200, r.text
    preview = r.json()["disclosure_preview"]
    assert preview["items"] == [item_id(w.item_p)]
    assert await d.writes.heads("new-note") == []
    confirm = {
        **{k: v for k, v in body.items() if k != "dry_run"},
        "disclosure": {"target": ENG, "disclose_items": preview["items"]},
        "preview_sha256": preview["preview_sha256"],
    }
    done = await d.call("xd", "memory.set", confirm)
    assert done.status_code == 200, done.text
    (head,) = await d.writes.heads("new-note")
    assert int(head["item_set_id"] or 0) == 0 and kept_entries(head["entries"]) == []
    assert await d.writes.served("r", "new-note", user_id=head["user_id"])


async def test_a_confirm_that_omits_an_item_is_refused(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    memory_id = await d.kept("two-items", w.item_p, w.item_q)
    preview = (await d.preview(memory_id)).json()["disclosure_preview"]
    assert sorted(preview["items"]) == sorted([item_id(w.item_p), item_id(w.item_q)])
    r = await d.confirm(memory_id, preview, items=[item_id(w.item_p)])
    got = _refused(r, 422, reason="disclosure_incomplete")
    assert got["omitted"] == 1
    assert len(await d.writes.heads("two-items")) == 1 and await d.audit_rows() == []


async def test_a_confirm_after_the_readers_changed_is_refused(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    from server.core.datetimes import naive_utc_now
    from tests.integration._resources import grant_rows

    d, w = disclosing, disclosing.w
    memory_id = await d.labelled("moved-note", w.item_p)
    preview = (await d.preview(memory_id)).json()["disclosure_preview"]
    now = naive_utc_now()
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    await grant_rows(
        w.store,
        [
            {
                "org": w.org,
                "namespace": ENG,
                "subject": "n",
                "role": "viewer",
                "version": 1,
                **granted,
            }
        ],
    )
    _refused(await d.confirm(memory_id, preview), 409, reason="preview_changed")
    assert not await d.writes.served("r", "moved-note") and await d.audit_rows() == []


async def test_off_the_dashboard_a_disclosure_is_refused(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    memory_id = await d.labelled("cli-note", w.item_p)
    # x's writer token, which no dashboard sign-in minted, as a CLI login's.
    _refused(await d.preview(memory_id, who="xw"), 403, reason="disclosure_not_allowed")
    assert not await d.writes.served("r", "cli-note") and await d.audit_rows() == []


async def test_without_the_declassify_role_a_disclosure_is_refused(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    from server.auth.jwt import mint_token
    from server.core.datetimes import naive_utc_now
    from tests.integration._resources import grant_rows

    d, w = disclosing, disclosing.w
    memory_id = await d.labelled("role-note", w.item_p)
    # l is on `P`'s list and writes `eng`, but does not administer it.
    now = naive_utc_now()
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    await grant_rows(
        w.store,
        [
            {
                "org": w.org,
                "namespace": ENG,
                "subject": "l",
                "role": "writer",
                "version": 2,
                **granted,
            }
        ],
    )
    w.tokens["ld"] = mint_token(
        subject="l",
        org=w.org,
        namespaces=[ENG],
        roles=["writer"],
        is_service_account=False,
        session_id="s-l-dashboard",
        first_party=True,
        sign_in_client="dashboard",
    )
    _refused(await d.preview(memory_id, who="ld"), 403, reason="disclosure_not_allowed")
    assert not await d.writes.served("r", "role-note")


async def test_a_declared_complete_write_after_an_item_read_is_still_kept(
    disclosing: Disclosing,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d, w = disclosing, disclosing.w
    # A bot registered to declare what its writes derive from, writing for x under x's
    # consent, as the token exchange mints its token.
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    bot, consent, now = f"decl{uuid.uuid4().hex[:6]}", uuid.uuid4().hex, int(time.time())
    trust = {
        "name": bot,
        "org": w.org,
        "ns_roles": [(ENG, "writer")],
        "public_keys": "",
        "issuer": "",
        "audience": "",
        "claims": {},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 1,
        "max_access_token_s": machines.TOKEN_TTL,
        "platform_admin": False,
        "declares_derivation": True,
    }
    await machines.save(trust, by="it", active=True)  # type: ignore[arg-type]
    w.tokens["bx"] = mint_token(
        "x",
        w.org,
        [ENG],
        [],
        ns_roles={ENG: "writer"},
        ttl_seconds=300,
        is_service_account=False,
        issued_at=now,
        parents=[consent],
        parent_subjects=[f"sa:{bot}"],
        parent_iats=[now],
        creator="x",
        reads_as_creator=True,
        ceiling_bound=True,
        act=f"sa:{bot}",
        delegation_id=consent,
        jti="jti-bx",
    )
    # The bot's run read `P` for x.
    run = f"declared-{uuid.uuid4().hex[:8]}"
    acting = principal_of(Claims("x", token_id="jti-bx", act=f"sa:{bot}"))
    assert acting is not None
    await run_reads.begin(w.org, run, acting)
    read = run_reads._row(
        w.org,
        f"run:{run}",
        ITEM,
        w.item_p.mirror,
        0,
        "",
        acting,
        run_reads.Ident(actor="x"),
        item=w.item_p.source_uri,
        reader_person="x",
        delegator="x",
    )
    await run_reads.store.insert([read])

    body = {
        "namespace": ENG,
        "agent": AGENT,
        "memory_key": "declared-note",
        "value": TEXT,
        "labels": [],
        "derived_from_complete": True,
    }
    # Accepted: only a bot registered to declare may send `derived_from_complete`.
    out = await w.ok("bx", "memory.set", body, **{"X-Loom-Run-Id": run})
    held = out["withheld"]
    assert held["reason"] == "derived_from_mirror", out
    assert held["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
    (head,) = await d.writes.heads("declared-note")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "x")
    assert kept_entries(head["entries"]) == ["user:x#kept"]
    assert await d.writes.items_of(int(head["item_set_id"])) == {w.item_p}
    for who in ("l", "r"):
        assert not await d.writes.served(who, "declared-note", user_id="x"), who


async def test_a_source_that_allows_no_disclosure_refuses_it(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    memory_id = await d.labelled("off-note", w.item_p)
    r = await d.call(
        "admin",
        "knowledge.source.update",
        {"namespace": ENG, "name": "mirrored", "disclosure": "off"},
    )
    assert r.status_code == 200 and not r.json().get("ignored_args"), r.text
    # A read of the source answers the option its controls store.
    seen = await d.call("admin", "knowledge.source.inspect", {"namespace": ENG, "name": "mirrored"})
    assert seen.status_code == 200 and seen.json()["disclosure"] == "off", seen.text
    listed = await d.call("admin", "knowledge.source.list", {"namespace": ENG})
    assert listed.status_code == 200, listed.text
    assert {s["name"]: s["disclosure"] for s in listed.json()["sources"]}["mirrored"] == "off"
    _refused(await d.preview(memory_id), 403, reason="disclosure_not_allowed")
    assert not await d.writes.served("r", "off-note")


async def test_the_target_is_the_rows_own(disclosing: Disclosing) -> None:  # noqa: F811
    d, w = disclosing, disclosing.w
    memory_id = await d.labelled("bound-note", w.item_p)
    for step in ("preview", "confirm"):
        if step == "preview":
            r = await d.preview(memory_id, target="elsewhere")
        else:
            fake = {"items": [item_id(w.item_p)], "preview_sha256": "0" * 64}
            r = await d.confirm(memory_id, fake, target="elsewhere")
        got = _refused(r, 422, field="disclosure.target")
        assert got["message"] == DISCLOSURE_TARGET_TEXT.format(target=ENG)
    body = {
        "namespace": ENG,
        "agent": AGENT,
        "memory_key": "bound-write",
        "value": TEXT,
        "disclosure": {"target": "elsewhere"},
        "dry_run": True,
    }
    _refused(await d.call("xd", "memory.set", body), 422, field="disclosure.target")
    assert await d.audit_rows() == [] and await d.journal_rows() == []


async def test_the_target_binds_before_the_writer_check(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    memory_id = await d.labelled("bound-reviewer", w.item_p)
    # l holds `eng`'s declassify role through a group, and writes `t2` but only reads `eng`.
    await w.store.insert(
        "loom.principal_groups",
        [{"org": w.org, "group_id": "reviewers", "members": ["l"], "version": 1}],
    )
    group = NamespaceLabelFacts(declassify_role="group:reviewers")
    await namespace_labels.put_settings(w.org, ENG, group, set_by="ops")
    await d.grant("l", T2, "writer")
    ld = d.dashboard("l", ENG, T2)
    fake = {"items": [item_id(w.item_p)], "preview_sha256": "0" * 64}
    for r in (
        await d.preview(memory_id, target=T2, who=ld),
        await d.confirm(memory_id, fake, target=T2, who=ld),
    ):
        got = _refused(r, 422, field="disclosure.target")
        assert got["message"] == DISCLOSURE_TARGET_TEXT.format(target=ENG)
    for r in (await d.preview(memory_id, who=ld), await d.confirm(memory_id, fake, who=ld)):
        got = _refused(r, 403, reason="disclosure_not_allowed")
        assert got["message"] == DISCLOSURE_WRITER_TEXT.format(target=ENG)
    body = {
        "namespace": T2,
        "agent": AGENT,
        "memory_key": "bound-elsewhere",
        "value": TEXT,
        "disclosure": {"target": ENG},
        "dry_run": True,
    }
    got = _refused(await d.call(ld, "memory.set", body), 422, field="disclosure.target")
    assert got["message"] == DISCLOSURE_TARGET_TEXT.format(target=T2)
    assert not await d.writes.served("r", "bound-reviewer")
    assert await d.audit_rows() == [] and await d.journal_rows() == []


async def test_the_role_on_the_target_alone_does_not_disclose(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    for subject, role in (("x", "writer"), ("l", "admin"), ("r", "viewer")):
        await d.grant(subject, T2, role)
    w.tokens["xw"] = mint_token(
        subject="x",
        org=w.org,
        namespaces=[ENG, T2],
        roles=["writer"],
        is_service_account=False,
        session_id=SESSION,
        first_party=True,
    )
    xd, ld = d.dashboard("x", ENG, T2, session=SESSION), d.dashboard("l", ENG, T2)
    await d.writes.read(w.item_p)
    out = await d.writes.ok("t2-labelled", TEXT, namespace=T2, per_item_outcome="labelled")
    assert out["withheld"] is None, out
    labelled = str(out["memory_id"])
    out = await d.writes.ok("t2-kept", TEXT, namespace=T2)
    assert out["withheld"]["kept_in"] == {"namespace": T2, "user_id": "x"}, out
    kept = str(out["memory_id"])
    # l administers `t2`, so holds its declassify role, but not `eng`'s, the collection
    # `P`'s mirror mirrors.
    refused = await d.preview(labelled, target=T2, who=ld)
    got = _refused(refused, 403, reason="disclosure_not_allowed")
    assert got["message"] == DISCLOSURE_RIGHTS_TEXT.format(target=T2)
    allowed = await d.preview(labelled, target=T2, who=xd)
    assert allowed.status_code == 200, allowed.text
    # x's row kept in `t2`'s shadow is published to `t2`, though x writes `eng` too.
    got = _refused(await d.preview(kept, target=ENG, who=xd), 422, field="disclosure.target")
    assert got["message"] == DISCLOSURE_TARGET_TEXT.format(target=T2)
    assert await d.audit_rows() == [] and await d.journal_rows() == []


async def test_a_target_whose_readers_cannot_all_be_named_is_published_uncounted(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    memory_id = await d.labelled("agent-read", w.item_p)
    # An agent's grant on `eng`: the agent's end users are people no list names.
    await d.grant("agent:helper", ENG, "viewer")
    r = await d.preview(memory_id)
    assert r.status_code == 200, r.text
    preview = r.json()["disclosure_preview"]
    assert preview.get("target_readers") is None and preview.get("newly_reading") is None
    assert preview["readers_over"] == READERS_EXPAND_MAX
    done = await d.confirm(memory_id, preview)
    assert done.status_code == 200 and done.json()["updated"] is True, done.text
    assert await d.writes.served("r", "agent-read")


async def test_a_dry_run_without_a_disclosure_is_refused(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    memory_id = await d.kept("dry-kept", w.item_p)
    body = {"memory_id": memory_id, "value": "A revision.", "dry_run": True}
    got = _refused(await d.call("xd", "memory.update_by_id", body), 422, field="dry_run")
    assert got["message"] == DRY_RUN_ALONE_TEXT
    (head,) = await d.writes.heads("dry-kept")
    assert kept_entries(head["entries"]) == ["user:x#kept"]
    decision = {
        "namespace": ENG,
        "agent": AGENT,
        "category": "pricing",
        "scenario": "The list price for next quarter.",
        "reasoning": "The supplier raised its rates.",
        "outcome": "Raise the list price four percent.",
        "dry_run": True,
    }
    r = await d.call("xd", "decision.record", decision)
    assert r.status_code == 422 and detail(r)["code"] == "UNKNOWN_ARGUMENT", r.text
