"""erasure.export pages every section through continuations, on the real schema.

A user's seven memories, exported two a page, are followed through each section's `next`
to its last page: every row once, in key order, the same rows one call with a page large
enough answers, and every continuation answers its one section as of the first page. A
continuation sent with another principal's token is refused as not issued, and one sent
by a requester who lost the org admin role is refused before its cursor is read.

A person speaks in three meetings of one namespace. An org admin previews them by email
and exports the preview's request one row a page: each meeting is one item, once, holding
the person's passages alone, the person's fields on the first page alone, every page as of
the first, and the export of a person who is no Loom user holds no per-user section.

Read receipts naming the user and the person sit in a namespace and in another, one just
past the receipt retention and one just inside it. A `namespace`, a `namespace_list`, a
`user_id` and the person's `speaker` export, each followed to its last page, hold every
receipt once and the same receipts `audit.reads` answers for that namespace, user or
person over the export's window (`as_of` less the retention), compared in (ts,
receipt_id) order: the one inside the window in each, the one past it in none, the other
namespace's only where the scope reaches it.

A defect these fail on: a page that repeats or drops a row at its edge, a continuation
read as of its own time or answering another section, a cursor that reads for another
caller, a walk that outlives the requester's role, an item served with another speaker's
words, a person export that pages its record but not its documents, and a receipts
section that reads another scope, another window or another filter than `audit.reads`.

CI runs the file under the ClickHouse memory authority; the Postgres authority's memory
and thread pages are walked in tests/unit/test_erasure_export_pg_pages.py. Skips without
LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from loom.erasure import speaker_request_from_preview

from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
REQUESTER = "ops@acme.test"
USER_SECTIONS = (
    "memory",
    "knowledge",
    "conversations",
    "conversation_threads",
    "agent_events",
    "audit_log",
)
PERSON_SECTIONS = ("items", "derived_rows", "decisions", "added_rows")
SECTIONS = (*PERSON_SECTIONS, *USER_SECTIONS, "read_receipts")
# Before any receipt kept: `audit.reads` starts such a window at the oldest one kept.
EPOCH = "1971-01-01T00:00:00Z"
RECEIPT_COLUMNS = ["org", "namespace", "kind", "item_key", "ts", "operation", "request_id"]
RECEIPT_COLUMNS += ["actor", "person", "user_id"]


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _walk(url: str, token: str, org: str, first: dict[str, Any]) -> dict[str, list[Any]]:
    """Each section's rows over every page, its `next` followed to the last with the
    cursor of the call before as `last_cursor`, as a client walks it. Every continuation
    answers its one section as of the first page."""
    held: dict[str, list[Any]] = {}
    last = ""
    for name in SECTIONS:
        section = first.get(name)
        if section is None:
            continue
        held[name] = list(section["rows"])
        while (call := section["next"]) is not None:
            assert call["op"] == "erasure.export"
            body = {"org": org, **call["arguments"]}
            page = _post(
                url, token, "erasure.export", {**body, "last_cursor": last} if last else body
            )
            assert page["as_of"] == first["as_of"]
            assert [s for s in SECTIONS if page.get(s) is not None] == [name]
            last = call["arguments"]["cursor"]
            section = page[name]
            held[name] += section["rows"]
    return held


def test_a_user_export_followed_to_its_last_page_holds_each_row_once(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    url = control_plane_url
    org = unique_org("export-pages")
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    ns, user = f"eng-{uuid.uuid4().hex[:8]}", f"ana-{uuid.uuid4().hex[:6]}"
    for i in range(7):
        scope = {"org": org, "namespace": ns, "agent": "w", "user_id": user}
        _post(url, admin, "memory.set", {**scope, "memory_key": f"k{i}", "value": f"v{i}"})
    body = {"org": org, "scope_type": "user_id", "scope_value": user, "requester": REQUESTER}

    whole = _post(url, admin, "erasure.export", {**body, "section_limit": 1000})
    first = _post(url, admin, "erasure.export", {**body, "section_limit": 2})
    assert [s for s in SECTIONS if first.get(s) is not None] == [*USER_SECTIONS, "read_receipts"]
    assert first["memory"]["count"] == 2 and first["memory"]["next"] is not None
    held = _walk(url, admin, org, first)
    assert [r["memory_key"] for r in held["memory"]] == [f"k{i}" for i in range(7)]
    assert held["memory"] == whole["memory"]["rows"]
    # The ledger and the audit log grow with every call; the walk holds each row once.
    for name in ("agent_events", "audit_log"):
        rows = [json.dumps(r, sort_keys=True) for r in held[name]]
        assert len(rows) == len(set(rows)), name

    # Another principal's continuation reads as not issued; a requester who lost the org
    # admin role is refused before the cursor is read.
    cursor = first["memory"]["next"]["arguments"]
    bo = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="bo")
    foreign = _call(url, bo, "erasure.export", {"org": org, **cursor})
    assert foreign.status_code == 422, foreign.text[:500]
    demoted = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    refused = _call(url, demoted, "erasure.export", {"org": org, **cursor})
    assert refused.status_code == 403, refused.text[:500]


def _meetings(org: str, ns: str) -> list[str]:
    """Three meetings of `ns` where the person speaks between Ben's lines; their
    addresses."""
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> list[str]:
        await sources_store.insert_source(weekly)
        return [
            await _speakers.meeting(
                weekly,
                f"Weekly planning {n}",
                [("Ana Ruiz", f"Item {n} ships Friday."), ("Ben Ortiz", f"Demo {n} then.")],
                [ANA, BEN],
            )
            for n in range(3)
        ]

    return run(seed)


def test_a_person_export_pages_the_previews_items_one_at_a_time(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    url = control_plane_url
    org = unique_org("export-person-pages")
    ns = f"eng-{uuid.uuid4().hex[:8]}"
    uris = _meetings(org, ns)
    org_admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    answer = _post(url, org_admin, "erasure.speaker_preview", request)
    body = speaker_request_from_preview({"request": request, "answer": answer}, requester=REQUESTER)
    export = {"org": org, **{k: body[k] for k in ("scope_type", "scope_value", "requester")}}

    first = _post(url, org_admin, "erasure.export", {**export, "section_limit": 1})
    # Ana is no Loom user: the person's sections and the receipts, no per-user section.
    assert [s for s in SECTIONS if first.get(s) is not None] == [*PERSON_SECTIONS, "read_receipts"]
    assert first["scope"]["namespaces"] == [ns] and first["scope"]["user_ids"] == []
    assert first["unchecked"] == [] and first["scope_sentence"] and first["matched_ids"] is not None
    assert first["items"]["count"] == 1 and first["items"]["next"] is not None
    held = _walk(url, org_admin, org, first)
    assert sorted(item["source_uri"] for item in held["items"]) == sorted(uris)
    said = []
    for item in held["items"]:
        assert item["namespace"] == ns
        [passage] = item["passages"]
        assert "Demo" not in passage["text"]
        said.append(passage["text"].strip())
    assert sorted(said) == [f"Item {n} ships Friday." for n in range(3)]


def _instant(text: str) -> datetime:
    """An instant an answer carries, as naive UTC."""
    at = datetime.fromisoformat(text)
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def _all_reads(url: str, token: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    """Every receipt `audit.reads` answers for `body`, its `next` followed to the last page."""
    page = _post(url, token, "audit.reads", {"limit": 500, **body})
    rows = list(page["rows"])
    while (call := page["next"]) is not None:
        page = _post(url, token, call["op"], call["arguments"])
        rows += page["rows"]
    return rows


def _in_order(rows: Iterable[dict[str, Any]]) -> list[tuple[datetime, str, str, str]]:
    """Receipts as (ts, receipt_id, namespace, item_key), in (ts, receipt_id) order."""
    return sorted((_instant(r["ts"]), r["receipt_id"], r["namespace"], r["item_key"]) for r in rows)


def test_every_scope_exports_the_read_receipts_audit_reads_answers(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    url = control_plane_url
    org = unique_org("export-receipts")
    ns, other = f"eng-{uuid.uuid4().hex[:8]}", f"ops-{uuid.uuid4().hex[:8]}"
    user = f"ana-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    _meetings(org, ns)  # the preview record the person export reads
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    answer = _post(url, admin, "erasure.speaker_preview", request)
    asked = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester=REQUESTER
    )

    # The receipt retention, as the server clamps a window to it.
    probe = _post(url, admin, "audit.reads", {"org": org, "since": EPOCH, "limit": 1})
    until = _instant(probe["until"])
    kept = until - _instant(probe["since"])
    recent = until - timedelta(minutes=5)

    def receipt(
        key: str,
        at: datetime,
        *,
        namespace: str = ns,
        person: str = "",
        user_id: str = "-",
        request_id: str = "r1",
    ) -> list[Any]:
        return [org, namespace, "memory", key, at, "memory.get", request_id, "reader", person,
                user_id]  # fmt: skip

    ch_client.insert(
        "loom.read_receipts",
        [
            # Past the window of any export that starts after this.
            receipt("past", until - kept - timedelta(seconds=1), person=EMAIL, user_id=user),
            # Inside the window of an export that starts within ten minutes.
            receipt("edge", until - kept + timedelta(minutes=10), person=EMAIL, user_id=user),
            # Two reads of one item in one second tie on the key and share a page.
            receipt("person", recent, person=EMAIL, request_id="r1"),
            receipt("person", recent, person=EMAIL, request_id="r2"),
            receipt("unmapped", recent, person=f"unmapped:{EMAIL}"),
            receipt("user", recent, user_id=user),
            receipt("other-reader", recent),
            receipt("elsewhere", recent, namespace=other, person=EMAIL, user_id=user),
        ],
        column_names=RECEIPT_COLUMNS,
    )

    def exported(scope_type: str, scope_value: str) -> tuple[str, list[dict[str, Any]]]:
        """The export's `as_of` and its receipts, followed one page at a time."""
        body = {"org": org, "scope_type": scope_type, "scope_value": scope_value}
        first = _post(
            url, admin, "erasure.export", {**body, "requester": REQUESTER, "section_limit": 1}
        )
        held = _walk(url, admin, org, first)["read_receipts"]
        ids = [r["receipt_id"] for r in held]
        assert len(ids) == len(set(ids)), scope_type
        return first["as_of"], held

    def shown(as_of: str, **filters: str) -> list[dict[str, Any]]:
        """What `audit.reads` answers over the export's window."""
        return _all_reads(url, admin, {"org": org, "since": EPOCH, "until": as_of, **filters})

    def keys(rows: list[dict[str, Any]]) -> list[str]:
        return sorted(r["item_key"] for r in rows)

    as_of, held = exported("namespace", ns)
    assert _in_order(held) == _in_order(shown(as_of, namespace=ns))
    assert keys(held) == ["edge", "other-reader", "person", "person", "unmapped", "user"]

    as_of, held = exported("namespace_list", json.dumps([ns, other]))
    both = [*shown(as_of, namespace=ns), *shown(as_of, namespace=other)]
    assert _in_order(held) == _in_order(both)
    assert "elsewhere" in keys(held) and "past" not in keys(held)

    as_of, held = exported("user_id", user)
    assert _in_order(held) == _in_order(shown(as_of, person=user))
    assert keys(held) == ["edge", "elsewhere", "user"]

    as_of, held = exported(asked["scope_type"], asked["scope_value"])
    # The person's receipts by each id the preview matched: the email, and the email as
    # an unmapped id.
    by_id = {
        r["receipt_id"]: r
        for named in (EMAIL, f"unmapped:{EMAIL}")
        for r in shown(as_of, namespace=ns, person=named)
    }
    assert _in_order(held) == _in_order(by_id.values())
    assert keys(held) == ["edge", "person", "person", "unmapped"]
