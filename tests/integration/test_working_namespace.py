"""A bot's working namespace in the runs it makes for a person, on the stores a server uses,
through the real routes in this process (docs/architecture/labels.md#a-bots-runs-for-people).

Ada holds `k` and `r` but not `w`, and approves bots x and y on the page before `w` is
active, so her consents name `k` and `r` alone. An org admin names x in the `working_for`
of `w`, whose default label is `k`, with the dry run and its confirm; x's next token,
exchanged from her consent, carries `w` at x's role in its working claim, writes a row
there and reads it back, and its MCP `loom_search`, which names no namespace, reads it.
Under an audience that does not read `k` the namespace is withheld for its label: missing
on `memory.get`, and counted withheld for its label in a search of every namespace the run
reads; under one that reads `k` and holds no grant on `w`, it is read. Ada's own token, bot
y's run for her and x's run once `working_for` is cleared read `w` as missing, and x's run
cannot register `w`, as the rule never grants admin. Bot x's own token, under a group that
reads the collection `w`'s default label names and holds no grant on `w`, reads `w` too,
and a row of `w` labelled with another collection only under a group that reads both.
"""

from __future__ import annotations

import uuid

import jwt as pyjwt
import pytest

from tests.integration._working import OWNER, World, group, note
from tests.integration._working import served as served  # the fixture
from tests.integration._working import world as world  # the fixture

pytestmark = pytest.mark.asyncio

# The note x writes in a run that has read nothing: content from outside Loom.
ROTA = {"value": "Ship the rota on Monday.", "labels": []}


async def _found(w: World, token: str, **headers: str) -> int | bool:
    """`memory.get` of the plan note on `w`: whether it was found, or the refusal's status."""
    r = await w.op(token, "memory.get", note(w), **headers)
    return bool(r.json()["found"]) if r.status_code == 200 else r.status_code


async def test_a_bots_run_for_a_person_reads_and_writes_its_working_namespace(
    world: World,
) -> None:
    w = world
    preview = await w.label(working_for=[w.x], default_label=[w.k])
    assert preview["working_for_rows"] == 0 and preview["working_for_delegators_capped"] is False

    token = await w.delegated(w.x)
    claims = pyjwt.decode(token, options={"verify_signature": False})
    # Ada approved what she reads, `k` and `r`; the exchange gives `w` at x's own role in a
    # claim of its own, which only the working rule reads.
    assert claims["ns_roles"] == {w.k: "viewer", w.r: "viewer"}
    assert claims["ns_working"] == {w.w: "writer"}

    rota = {**note(w), **ROTA, "wait_for_verdict": True}
    stored = await w.ok(token, "memory.set", rota)
    assert stored["namespace"] == w.w, stored
    assert await _found(w, token) is True

    # Ada herself holds no grant on `w`: her own read answers as for a missing namespace.
    ada = w.own(w.ada, w.k, w.r)
    absent = await w.op(ada, "memory.get", {**note(w), "namespace": f"none-{w.w}"})
    own = await w.op(ada, "memory.get", note(w))
    assert own.status_code == absent.status_code == 403, own.text[:300]
    assert own.json()["detail"]["code"] == absent.json()["detail"]["code"]

    # `loom_search` names no namespace and reads every one the run reads (`all_mine`): MCP
    # addresses it among them before it binds the call's reach, and `w` is among them.
    # The query repeats the note: with the test embedder one word of it scores under the
    # similarity `loom_search` asks of a memory in any namespace (`apply_precision_floor`).
    served = await w.mcp(token, "loom_search", {"query": "Ship the rota on Monday"})
    assert [hit["memory_key"] for hit in served["memory"]["results"]] == ["plan"], served

    # A bot `working_for` does not name reads it as missing in its run for ada too.
    other = await w.delegated(w.y)
    assert "ns_working" not in pyjwt.decode(other, options={"verify_signature": False})
    assert await _found(w, other) == 403

    # The rule never grants admin: the run cannot change `w`'s settings.
    register = {"namespace": w.w, "owner_email": OWNER, "description": "x's own"}
    refused = await w.op(token, "namespace.register", register)
    assert refused.status_code == 403, refused.text[:300]


async def test_an_audience_that_does_not_read_the_label_withholds_the_working_namespace(
    world: World,
) -> None:
    w = world
    await w.label(working_for=[w.x], default_label=[w.k])
    token = await w.delegated(w.x)
    await w.ok(token, "memory.set", {**note(w), **ROTA})
    shared = {"namespace": w.r, "agent": "desk", "memory_key": "plan", "wait_for_verdict": True}
    await w.ok(w.admin(), "memory.set", {**shared, "value": "The rota is shared."})

    # Bob reads `r` but not `k`, so for him the run reads `r` and not `w`.
    bob = {"X-Loom-Audience": f"user:{w.bob}"}
    assert await _found(w, token, **bob) == 403
    assert await _found(w, token) is True

    search = {"namespace": w.r, "query": "rota", "namespace_scope": "all_mine"}
    search |= {"coverage": "full"}
    served = await w.ok(token, "memory.search", search, **bob)
    assert {hit["namespace"] for hit in served["results"]} == {w.r}, served["results"]
    assert w.w not in served["namespaces_searched"], served["namespaces_searched"]
    withheld = served["coverage"].get("withheld") or {}
    assert withheld.get("labelled_namespace") == 1, served["coverage"]
    alone = await w.ok(token, "memory.search", search)
    assert {w.w, w.r} <= set(alone["namespaces_searched"]), alone["namespaces_searched"]

    # Carol reads `k` and holds no grant on `w`: for her the run reads `w` through its label.
    carol = {"X-Loom-Audience": f"user:{w.carol}"}
    assert await _found(w, token, **carol) is True
    # She does not read `r` either, so her search is addressed to `k`: the gate refuses a
    # namespace the audience does not read.
    for_carol = await w.ok(token, "memory.search", {**search, "namespace": w.k}, **carol)
    assert w.w in for_carol["namespaces_searched"], for_carol["namespaces_searched"]


async def test_a_bot_taken_out_of_working_for_reads_its_namespace_as_missing(
    world: World,
) -> None:
    w = world
    await w.label(working_for=[w.x], default_label=[w.k])
    token = await w.delegated(w.x)
    await w.ok(token, "memory.set", {**note(w), **ROTA})

    await w.label(working_for=[])
    # The token still carries `w` in its working claim, which only the rule reads.
    assert await _found(w, token) == 403
    renewed = await w.delegated(w.x)
    assert "ns_working" not in pyjwt.decode(renewed, options={"verify_signature": False})
    assert await _found(w, renewed) == 403


async def test_a_bots_own_read_for_a_group_reads_its_working_namespace_through_its_label(
    world: World,
) -> None:
    """`w`'s default label names the collection `kc`. Bot x reads `kc` and `rc` by grants,
    and its own token writes a note in `w` and a row labelled `rc`. One group reads `kc`,
    one `rc` and one both; none holds a grant on `w`."""
    w = world
    admin = w.admin()
    tag = uuid.uuid4().hex[:6]
    kc, rc = f"col-kc-{tag}", f"col-rc-{tag}"
    reads_label, reads_other, reads_both = [await group(w, w.carol) for _ in range(3)]
    readers = {kc: (reads_label, reads_both), rc: (reads_other, reads_both)}
    for col, groups in readers.items():
        await w.ok(admin, "collection.create", {"namespace": col})
        for subject in (f"sa:{w.x}", *(f"group:{g}" for g in groups)):
            share = {"namespace": col, "subject": subject, "role": "viewer"}
            await w.ok(admin, "grants.create", share)
    await w.label(working_for=[w.x], default_label=[kc])

    own = await w.bot_token(w.x, role="writer")
    stored = await w.ok(own, "memory.set", {**note(w), **ROTA, "wait_for_verdict": True})
    assert stored["namespace"] == w.w, stored
    vendor = {"value": "Keep the vendor contract in the shared drive.", "labels": [rc]}
    await w.ok(own, "memory.set", {**note(w, "vendor"), **vendor, "wait_for_verdict": True})

    # The group reads `kc`: `w` is read through its label, its row labelled `rc` is not.
    for_label = {"X-Loom-Audience": f"group:{reads_label}"}
    assert await _found(w, own, **for_label) is True
    vendor_row = await w.ok(own, "memory.get", note(w, "vendor"), **for_label)
    assert vendor_row["found"] is False, vendor_row
    search = {"query": "rota", "namespace_scope": "all_mine", "coverage": "full"}
    served = await w.ok(own, "memory.search", {**search, "namespace": kc}, **for_label)
    assert w.w in served["namespaces_searched"], served["namespaces_searched"]
    assert not (served["coverage"].get("withheld") or {}).get("labelled_namespace")
    arguments = {"query": "Ship the rota on Monday", "audience": f"group:{reads_label}"}
    found = await w.mcp(own, "loom_search", arguments)
    assert [hit["memory_key"] for hit in found["memory"]["results"]] == ["plan"], found
    # Bot y, which `working_for` does not name, is withheld `w` under the same group.
    assert await _found(w, await w.bot_token(w.y), **for_label) == 403

    # The group reads `rc` alone: `w` is withheld for its label.
    for_other = {"X-Loom-Audience": f"group:{reads_other}"}
    assert await _found(w, own, **for_other) == 403
    cut = await w.ok(own, "memory.search", {**search, "namespace": rc}, **for_other)
    assert w.w not in cut["namespaces_searched"], cut["namespaces_searched"]
    assert (cut["coverage"].get("withheld") or {}).get("labelled_namespace") == 1, cut

    # The group reads both: the row labelled `rc` is served too.
    for_both = {"X-Loom-Audience": f"group:{reads_both}"}
    vendor_row = await w.ok(own, "memory.get", note(w, "vendor"), **for_both)
    assert vendor_row["found"] is True, vendor_row
