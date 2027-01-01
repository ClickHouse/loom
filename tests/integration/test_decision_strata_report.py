"""knowledge.suites.decision_sample action=report on the real schema: a fresh task reports
every figure `too_few` and nothing below the gate, and stores one report row, every
column of it as the answer, the token and the task say, which `get` reads back without
writing; forty sampled chat decisions, ten of them marked wrong, put chat below the gate
and in the gauge's count until the task closes, and change no source; the miner's
located quotes pair with gold spans a labeller marked in their turns, one turn holding
two cues of one speaker, for a recall of four of five; a mined decision quoting a linked
set's meeting and chat thread is the one pair its lineage joins; a per-item document and
the per-item decision mined from it, which its mirror holds, count only in the answer to
the report of an admin the document's list names, never in the stored report `get`
reads, and neither is named to any admin. A namespace with no task answers `none` and
writes nothing.

Documents, decisions, the items a link or a mirror adds to a task and the gauge's statement
run in-process; the ops go to the server. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS, STRATUM_ORIGINS
from server.tracker.domain.test_signal import wilson_interval
from tests.integration import _lineage as lineage
from tests.integration.test_decision_strata_draw import (
    RULE,
    _call,
    _namespace,
    _ok,
    _person,
    _rows,
)
from tests.integration.test_decision_strata_draw import client as client  # the fixture
from tests.integration.test_decision_strata_draw import org as org  # the fixture
from tests.integration.test_decision_strata_label import OP as LABEL
from tests.integration.test_decision_strata_label import _add_item, _post, _read_at, _writer

if TYPE_CHECKING:
    from server.knowledge.domain.discussion import TurnMap
    from server.memory.domain.lineage import Quote

pytestmark = pytest.mark.asyncio

# A first cue that opens each meeting's section, so no quote below is in its heading.
OPENING = ("Cy", "Good afternoon, let us begin the weekly planning.")
SHIP = "We ship the export on Friday."
DEMO = "The customer demo is on Monday."
LAUNCH = "We move the launch to May."
NO_PEOPLE = json.dumps({"maker": False, "owner": False, "due": False})


def _admin(
    mint: Callable[..., str], org: str, namespace: str, subject: str = ""
) -> tuple[str, str]:
    """A person's admin token for the namespace, for `subject` or a fresh one, and the
    subject it names."""
    subject = subject or f"owner-{uuid.uuid4().hex[:6]}@example.com"
    token = mint(
        org=org,
        namespaces=[namespace],
        roles=["admin"],
        subject=subject,
        is_service_account=False,
        first_party=True,
        session_id=f"s-{uuid.uuid4().hex}",
    )
    return token, subject


async def _label(
    client: httpx.AsyncClient, token: str, org: str, namespace: str, **body: Any
) -> dict[str, Any]:
    r = await _post(client, LABEL, token, org, namespace, **body)
    assert r.status_code == 200, r.text[:600]
    out: dict[str, Any] = r.json()
    return out


async def _below(org: str) -> list[dict[str, Any]]:
    """The org's rows of the alert runbook's query: open tasks' reports and their origins
    below the gate."""
    from server.core.ch import get_client
    from server.observability.otel_probes import DECISION_STRATA_BELOW

    got = await get_client().query_all(
        f"SELECT * FROM ({DECISION_STRATA_BELOW}) WHERE org = {{org:String}}",
        {"org": org},
        settings={"do_not_merge_across_partitions_select_final": 1},
    )
    return [dict(r) for r in got]


async def _gauge(org: str) -> dict[str, int]:
    """The gauge probe's own statement over the org's rows alone: per origin, the
    namespaces whose open task's latest report has it below the gate."""
    from server.core.ch import get_client
    from server.observability import otel_probes

    below = otel_probes.DECISION_STRATA_BELOW
    scoped = otel_probes._DECISION_STRATA_SQL.replace(
        below, f"SELECT * FROM ({below}) WHERE org = {{org:String}}"
    )
    assert scoped != otel_probes._DECISION_STRATA_SQL
    got = await get_client().query_all(scoped, {"org": org, "origins": list(STRATUM_ORIGINS)})
    counts = {str(r["origin"]): int(r["namespaces"]) for r in got}
    return {origin: counts.get(origin, 0) for origin in STRATUM_ORIGINS}


async def _task_and_report(org: str, namespace: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The namespace's task row and report row, every column."""
    from server.core.ch import get_client
    from server.knowledge.store.decision_strata import COLUMNS

    got = await get_client().query_all(
        f"""SELECT org, namespace, {", ".join(COLUMNS)}, ts, version
        FROM loom.decision_strata FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND row_kind IN ('task', 'report')
        ORDER BY row_kind DESC""",
        {"org": org, "ns": namespace},
    )
    task, stored = (dict(r) for r in got)
    return task, stored


def _check_stored(
    stored: dict[str, Any], task: dict[str, Any], out: dict[str, Any], subject: str
) -> None:
    """Fails unless the report row holds the answered report, names no item, is written
    as the token says, and shares the task's identity and expiry, so it goes with the
    task's partition and TTL."""
    body = json.loads(stored["body"])
    assert body == {
        "figures": out["figures"],
        "by_source": out["by_source"],
        "below": out["below_gate"],
    }
    at = stored["ts"] if stored["ts"].tzinfo else stored["ts"].replace(tzinfo=UTC)
    assert at == datetime.fromisoformat(out["reported_at"])
    blank = (
        "item_id",
        "labeller",
        "item_kind",
        "origin",
        "item_namespace",
        "source_uri",
        "source_name",
        "set_id",
        "memory_id",
        "memory_key",
        "state",
    )
    assert {k: stored[k] for k in (*blank, "revision", "per_item")} == {
        **dict.fromkeys(blank, ""),
        "revision": 0,
        "per_item": 0,
    }
    shared = ("org", "namespace", "task_id", "agent", "session_id", "expires_at")
    assert {k: stored[k] for k in shared} == {k: task[k] for k in shared}
    assert (stored["row_kind"], stored["actor"], stored["source_class"], stored["user_id"]) == (
        "report",
        f"human:{subject}",
        "observed",
        "-",
    )


async def _revision(org: str, namespace: str, uri: str) -> tuple[int, str, TurnMap | None]:
    """The live revision of the document at `uri`, its text and its stored turn map."""
    from server.knowledge.app.decision_strata import live_heads
    from server.knowledge.store import documents
    from server.knowledge.store.discussion_turns import turn_maps_many

    head = (await live_heads(org, [(namespace, uri)]))[(namespace, uri)]
    (doc,) = await documents.get_many_by_uris(org, namespace, [uri])
    key = (namespace, uri, head.revision)
    return head.revision, doc.content, (await turn_maps_many(org, [key])).get(key)


async def _turn_span(org: str, namespace: str, uri: str, words: str) -> dict[str, int]:
    """`words` as a labeller marks them: the 1-based turn that holds them and their
    characters in that turn's own text."""
    _, text, turn_map = await _revision(org, namespace, uri)
    assert turn_map is not None, uri
    for n, turn in enumerate(turn_map.turns, 1):
        said = text[turn.char_start : turn.char_end]
        if words in said:
            start = said.index(words)
            return {"turn": n, "start": start, "end": start + len(words)}
    raise AssertionError(f"no turn of {uri} says {words!r}")


async def _quoted(org: str, namespace: str, uri: str, words: str) -> tuple[int, Quote]:
    """The live revision of `uri`, and `words` located in its text as the miner locates a
    quote: offsets in the revision's whole text, with the turn holding their start."""
    from server.memory.domain.quote_turns import locate_quotes

    revision, text, turn_map = await _revision(org, namespace, uri)
    (quote,) = locate_quotes([words], text, turn_map)
    assert quote.char_start is not None, (words, text)
    return revision, quote


async def _mined(
    org: str, namespace: str, scenario: str, *quoted: tuple[str, str, str], collection: str = ""
) -> str:
    """A decision the extractor holds in `namespace` with an edge on each `(document
    namespace, address, words)` of `quoted` at the document's live revision, quoting the
    words as the miner located them; its key. With `collection`, `namespace` is its mirror
    and the decision is a per-item one governing from the first document quoted, as the
    extractor writes one it mined there."""
    doc_namespace, uri, words = quoted[0]
    key = await lineage.record_as_extractor(
        org,
        namespace,
        f"knowledge:{doc_namespace}/{uri}#Decisions",
        scenario,
        words,
        collection=collection,
        item=uri if collection else "",
    )
    for doc_namespace, uri, words in quoted:
        revision, quote = await _quoted(org, doc_namespace, uri, words)
        await lineage.record_mined(
            org, namespace, key, doc_namespace, uri, "Decisions", quote, doc_revision=revision
        )
    return key


def _counts(figure: dict[str, Any]) -> tuple[int, int]:
    return figure["hits"], figure["n"]


async def test_a_fresh_task_reports_nothing_below_the_gate_and_get_reads_it_back(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a fresh task's figure reads other than `too_few`, an origin is below the
    gate, the report row differs from the answer, the token or the task, a get after it
    answers other figures or writes, or a closed task's report stays in the alert's
    query."""
    ns, _ = await _namespace(org)
    admin, subject = _admin(mint_test_token, org, ns)
    drawn = await _ok(client, admin, org, ns, action="draw", rule=RULE)
    before = await _ok(client, admin, org, ns, action="get")
    assert (before["figures"], before["below_gate"], before["reported_at"]) == ({}, [], None)
    assert before["public_default_origins"] == list(RELEASED_DEFAULT_ORIGINS)

    out = await _ok(client, admin, org, ns, action="report")
    assert out["task_id"] == drawn["task_id"]
    assert list(out["figures"]) == RULE["origins"]
    for figs in out["figures"].values():
        states = {key: f["state"] for key, f in figs.items()}
        assert states == dict.fromkeys(figs, "too_few"), out["figures"]
    assert (out["below_gate"], out["by_source"]) == ([], {})
    task, stored = await _task_and_report(org, ns)
    _check_stored(stored, task, out, subject)
    assert [(r["task_id"], r["below"]) for r in await _below(org)] == [(drawn["task_id"], [])]
    assert await _gauge(org) == dict.fromkeys(STRATUM_ORIGINS, 0)

    again = await _ok(client, admin, org, ns, action="get", task_id=drawn["task_id"])
    for key in ("figures", "by_source", "below_gate", "reported_at"):
        assert again[key] == out[key], key
    _, unchanged = await _task_and_report(org, ns)
    assert unchanged["version"] == stored["version"], "a get wrote the report again"

    await _ok(client, admin, org, ns, action="close")
    assert await _below(org) == []


async def test_reviews_below_the_gate_count_chat_until_the_task_closes_and_change_nothing(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when thirty confirmed and ten marked-wrong chat decisions read other than a
    decision precision of 0.75 with its interval and `fail`, when another chat figure
    reads other than `too_few`, when an origin other than chat is below the gate, when
    the report row differs from the answer, the token or the task, when the gauge's
    statement does not count the namespace under chat alone until the task closes, or
    when the report changes a source."""
    from server.knowledge.store.sources import list_sources

    ns, _ = await _namespace(org, meetings=1, threads=0)
    admin, subject = _admin(mint_test_token, org, ns)
    drawn = await _ok(client, admin, org, ns, action="draw", rule=RULE)
    threads = [await lineage.add_thread(org, ns) for _ in range(40)]
    ids = [await lineage.thread_decision(org, ns, uri) for uri in threads]
    keys = {r["memory_id"]: key for key, r in (await lineage.rows(org, ns)).items()}
    for uri, memory_id in zip(threads, ids, strict=True):
        await _add_item(
            org,
            ns,
            drawn["task_id"],
            item_namespace=ns,
            source_uri=uri,
            key=keys[memory_id],
            item_kind="precision",
            origin="chat",
            source_name="slack",
            memory_id=memory_id,
            memory_key=keys[memory_id],
            body=NO_PEOPLE,
        )
    for n, memory_id in enumerate(ids):
        read = await _post(client, "/v1/memory.get_by_id", admin, org, ns, memory_id=memory_id)
        assert read.status_code == 200, read.text[:400]
        reviewed = await _post(
            client,
            "/v1/decision.review",
            admin,
            org,
            ns,
            memory_id=memory_id,
            action="confirm" if n < 30 else "reject",
            if_match_sha256=read.json()["content_sha256"],
        )
        assert reviewed.status_code == 200, reviewed.text[:400]
    sources = await list_sources(org, ns)

    out = await _ok(client, admin, org, ns, action="report")
    chat = out["figures"]["chat"]
    precision = chat["decision_precision"]
    assert (*_counts(precision), precision["value"], precision["state"]) == (30, 40, 0.75, "fail")
    assert (precision["ci_low"], precision["ci_high"]) == pytest.approx(wilson_interval(30, 40))
    others = {key: f["state"] for key, f in chat.items() if key != "decision_precision"}
    assert others == dict.fromkeys(others, "too_few"), chat
    assert out["below_gate"] == ["chat"]
    assert list(out["by_source"]) == ["slack"]
    assert _counts(out["by_source"]["slack"]["decision_precision"]) == (30, 40)
    assert out["origins"]["chat"]["precision_reviewed"] == 40
    assert out["public_default_origins"] == list(RELEASED_DEFAULT_ORIGINS)
    task, stored = await _task_and_report(org, ns)
    _check_stored(stored, task, out, subject)
    assert await _gauge(org) == {origin: int(origin == "chat") for origin in STRATUM_ORIGINS}
    assert await list_sources(org, ns) == sources

    await _ok(client, admin, org, ns, action="close")
    assert await _gauge(org) == dict.fromkeys(STRATUM_ORIGINS, 0)


async def test_recall_pairs_the_miners_located_quotes_with_gold_spans_in_their_turns(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a quote the miner located in a revision's whole text does not pair with
    the gold span a labeller marked in its turn, one turn holding two cues of one speaker
    among them; when five settled gold decisions with four found read other than a recall
    of 4 of 5 with its interval; or when the report drops the task's rule or its labelling
    counts."""
    ns = f"strata-{uuid.uuid4().hex[:8]}"
    said = (
        (OPENING, ("Ben", SHIP), ("Ana Ruiz", DEMO)),
        (OPENING, ("Ben", SHIP), ("Ana Ruiz", DEMO)),
        (OPENING, ("Ana Ruiz", DEMO), ("Ana Ruiz", LAUNCH)),
    )
    a, b, c = [
        await lineage.add_meeting(
            org, ns, start=lineage.MEETING_START + timedelta(hours=n), said=turns
        )
        for n, turns in enumerate(said)
    ]
    admin, _ = _admin(mint_test_token, org, ns)
    rule = {**RULE, "origins": ["meeting"], "documents_per_origin": 3}
    drawn = await _ok(client, admin, org, ns, action="draw", rule=rule)
    items = {r["source_uri"]: r["item_id"] for r in await _rows(org, ns) if r["row_kind"] == "item"}
    assert set(items) == {a, b, c}
    # Ana's two cues of the third meeting are one turn, its second.
    launch = await _turn_span(org, ns, c, LAUNCH)
    assert launch["turn"] == (await _turn_span(org, ns, c, DEMO))["turn"] == 2
    assert launch["start"] > 0
    both = [{"ref": "ship", "support": [{"turn": 2}]}, {"ref": "demo", "support": [{"turn": 3}]}]
    gold = {a: both, b: both, c: [{"ref": "launch", "support": [launch]}]}
    for who in (_person(mint_test_token, org, ns, role="writer") for _ in range(2)):
        claimed = await _label(client, who, org, ns, action="claim")
        assert {i["item_id"] for i in claimed["items"]} == set(items.values()), claimed
        for uri, decisions in gold.items():
            await _label(
                client,
                who,
                org,
                ns,
                action="label",
                item_id=items[uri],
                decisions=decisions,
                revisions=_read_at(claimed, items[uri]),
            )
    await _mined(org, ns, "export ship date in the first meeting", (ns, a, SHIP))
    await _mined(org, ns, "demo day in the first meeting", (ns, a, DEMO))
    await _mined(org, ns, "export ship date in the second meeting", (ns, b, SHIP))
    await _mined(org, ns, "launch month in the third meeting", (ns, c, LAUNCH))

    out = await _ok(client, admin, org, ns, action="report")
    recall = out["figures"]["meeting"]["decision_recall"]
    assert (*_counts(recall), recall["value"], recall["state"]) == (4, 5, 0.8, "too_few")
    assert (recall["ci_low"], recall["ci_high"]) == pytest.approx(wilson_interval(4, 5))
    assert _counts(out["by_source"]["calls"]["decision_recall"]) == (4, 5)
    assert out["rule_text"] == drawn["rule_text"]
    meeting = out["origins"]["meeting"]
    assert (meeting["labelled_twice"], meeting["adjudicated"]) == (3, 0)


async def test_lineage_counts_the_one_pair_of_a_linked_set_a_mined_decision_joins(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a mined decision quoting a linked set's meeting and chat thread is not
    one right joined pair, or when the set's three gold pairs are not each counted under
    both their documents' origins."""
    ns = f"strata-{uuid.uuid4().hex[:8]}"
    recording = await lineage.add_meeting(
        org, ns, said=(OPENING, ("Ben", SHIP), ("Ana Ruiz", DEMO))
    )
    admin, _ = _admin(mint_test_token, org, ns)
    rule = {**RULE, "origins": ["meeting", "chat", "document"], "documents_per_origin": 1}
    drawn = await _ok(client, admin, org, ns, action="draw", rule=rule)
    (meeting,) = [r["item_id"] for r in await _rows(org, ns) if r["row_kind"] == "item"]
    thread = await lineage.add_thread(org, ns)
    await lineage.add(org, ns, "design/export.md")
    linked = {"set_id": meeting, "item_kind": "labelling"}
    chat = await _add_item(
        org,
        ns,
        drawn["task_id"],
        item_namespace=ns,
        source_uri=thread,
        origin="chat",
        source_name="slack",
        **linked,
    )
    doc = await _add_item(
        org,
        ns,
        drawn["task_id"],
        item_namespace=ns,
        source_uri="design/export.md",
        origin="document",
        source_name="",
        **linked,
    )
    spans = {meeting: {"turn": 2}, chat: {"turn": 1}, doc: {"start": 0, "end": 9}}

    def decision(item: str) -> list[dict[str, Any]]:
        others = [{"item_id": o, "span": spans[o]} for o in spans if o != item]
        return [{"ref": "ship", "support": [spans[item]], "same_as": others}]

    for who in (_person(mint_test_token, org, ns, role="writer") for _ in range(2)):
        claimed = await _label(client, who, org, ns, action="claim", count=1)
        assert {i["item_id"] for i in claimed["items"]} == set(spans), claimed
        for item in spans:
            await _label(
                client,
                who,
                org,
                ns,
                action="label",
                item_id=item,
                decisions=decision(item),
                revisions=_read_at(claimed, *spans),
            )
    await _mined(org, ns, "export ship date", (ns, recording, SHIP), (ns, thread, SHIP))

    out = await _ok(client, admin, org, ns, action="report")
    figs = {o: out["figures"][o] for o in rule["origins"]}
    assert {o: _counts(f["lineage_recall"]) for o, f in figs.items()} == {
        "meeting": (1, 2),
        "chat": (1, 2),
        "document": (0, 2),
    }
    assert {o: _counts(f["lineage_precision"]) for o, f in figs.items()} == {
        "meeting": (1, 1),
        "chat": (1, 1),
        "document": (0, 0),
    }
    # Recall counts each document's gold decision: the document it does not quote is missed.
    assert {o: _counts(f["decision_recall"]) for o, f in figs.items()} == {
        "meeting": (1, 1),
        "chat": (1, 1),
        "document": (0, 1),
    }


async def test_a_per_item_document_counts_only_in_the_report_answer_of_an_admin_its_list_names(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Fails when the report of an admin a per-item document's list does not name, or a
    `get` by any admin, counts the document's settled gold or the per-item decision mined
    from it, which its mirror holds; when the stored report counts either, whichever admin
    reported; when the report of an admin the list names leaves either out of its answer
    or does not say it added them; or when a report shows the copy's address, its mirror
    or its item."""
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy
    from tests.integration._resources import seed_namespaces

    ns, _ = await _namespace(org, meetings=1, threads=0)
    admin, subject = _admin(mint_test_token, org, ns)
    rule = {**RULE, "origins": ["meeting", "document"], "documents_per_origin": 1}
    drawn = await _ok(client, admin, org, ns, action="draw", rule=rule)
    # Two labellers and an admin the copy's list names.
    listed = [f"labeller-{uuid.uuid4().hex[:6]}@example.com" for _ in range(3)]
    # The verified addresses an access list's addresses are matched on.
    seed_namespaces(
        ch_client,
        [
            {
                "org": org,
                "namespace": f"home-{uuid.uuid4().hex[:6]}",
                "owner_email": who,
                "contact_email": who,
                "active": 1,
            }
            for who in listed
        ],
    )
    named, named_subject = _admin(mint_test_token, org, ns, listed[2])
    copy = await _mirrored_copy.install(
        org, ns, "Ana: we ship the export on Friday.", AccessList(emails=tuple(listed))
    )
    per_item = await _add_item(
        org,
        ns,
        drawn["task_id"],
        item_namespace=copy.mirror,
        source_uri=copy.uri,
        origin="document",
        source_name="mirrored",
        per_item=1,
    )
    words = "we ship the export on Friday."
    start = copy.content.index(words)
    decisions = [{"ref": "ship", "support": [{"start": start, "end": start + len(words)}]}]
    for who in listed[:2]:
        token = _writer(mint_test_token, org, ns, who)
        claimed = await _label(client, token, org, ns, action="claim")
        assert per_item in {i["item_id"] for i in claimed["items"]}, claimed
        await _label(
            client,
            token,
            org,
            ns,
            action="label",
            item_id=per_item,
            decisions=decisions,
            revisions=_read_at(claimed, per_item),
        )
    await _mined(
        org,
        copy.mirror,
        "export ship date in the copy",
        (copy.mirror, copy.uri, words),
        collection=ns,
    )

    def unnamed(r: httpx.Response) -> dict[str, Any]:
        assert r.status_code == 200, r.text[:600]
        for name in (copy.public_uri, copy.mirror, per_item):
            assert name not in r.text, name
        out: dict[str, Any] = r.json()
        return out

    async def stored_counts() -> tuple[tuple[int, int], dict[str, Any]]:
        _, stored = await _task_and_report(org, ns)
        body = json.loads(stored["body"])
        return _counts(body["figures"]["document"]["decision_recall"]), body["by_source"]

    # An admin the list does not name: its report counts neither, and is the stored one.
    refused = unnamed(await _call(client, admin, org, ns, action="report"))
    assert _counts(refused["figures"]["document"]["decision_recall"]) == (0, 0), refused
    assert refused["caller_counted"] == 0
    task, stored = await _task_and_report(org, ns)
    _check_stored(stored, task, refused, subject)
    assert "mirrored" not in json.loads(stored["body"])["by_source"]
    got = await _ok(client, admin, org, ns, action="get")
    assert _counts(got["figures"]["document"]["decision_recall"]) == (0, 0)

    # An admin the list names: its answer adds the document's gold and the decision that
    # pairs with it, the two it names in `caller_counted`; the stored report adds neither.
    added = unnamed(await _call(client, named, org, ns, action="report"))
    assert _counts(added["figures"]["document"]["decision_recall"]) == (1, 1), added
    assert _counts(added["by_source"]["mirrored"]["decision_recall"]) == (1, 1)
    assert added["caller_counted"] == 2
    assert await stored_counts() == ((0, 0), {})
    _, stored = await _task_and_report(org, ns)
    assert stored["actor"] == f"human:{named_subject}"
    for token in (admin, named):
        later = await _ok(client, token, org, ns, action="get")
        assert _counts(later["figures"]["document"]["decision_recall"]) == (0, 0)
        assert (later["caller_counted"], later["by_source"]) == (0, {})


async def test_a_namespace_with_no_task_reports_none_and_a_writer_is_refused(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a get or a report on a namespace with no task answers other than `none`
    with the public default origins, or writes a row, or a writer reaches the action."""
    ns = f"strata-none-{uuid.uuid4().hex[:6]}"
    admin, _ = _admin(mint_test_token, org, ns)
    for action in ("get", "report"):
        out = await _ok(client, admin, org, ns, action=action)
        assert (out["state"], out["figures"], out["below_gate"]) == ("none", {}, []), action
        assert out["public_default_origins"] == list(RELEASED_DEFAULT_ORIGINS), action
    writer = _person(mint_test_token, org, ns, role="writer")
    refused = await _call(client, writer, org, ns, action="report")
    assert refused.status_code == 403, refused.text[:400]
    assert await _rows(org, ns, final=False) == []
