"""`knowledge.links.audit` against a ClickHouse server, through the profile, sync write,
audit, links read, worklist and erasure calls in this process: an extractor held inline
in a source's profile derives links from synced items, a sample drawn by a person who
administers the namespace, on their own HTTP call, shows them with the span that matched
in each item's text, and each label counts toward the version's interval and leaves the
sample out of the next draw. A service account's admin token over HTTP is refused sample
and label, so nothing is drawn and no label is written, while status answers it. Until
the labels pass a version whose links a trust entry stores strong, a links read serves
them as leads and the admins' worklist lists it; once they pass, both change at the next
read. A shipped rule's links read strong until labels put it below the floor, then as
leads, counted for the alert, and stay leads when a new version is applied before any
backfill; once the backfill derives the new version's links and their labels pass it,
they read strong again. A person who administers another org, or another namespace, with
a source of the same name, who names a sample gets the answer for a sample nobody drew and
labels nothing; an end in a namespace the sampling person does not read is never sampled;
and the labelling person's erasure, then the namespace's, leave no label.

A defect these fail on: a token that stands for no person shown item text or writing a
label, a draw statement ClickHouse refuses or that misses the version's live links, a
span cut from other text than the one the derive matched, a sample drawn twice, a sample
or label keyed without the namespace or org, a links read that serves an unaudited
extractor's links strong, or a passing one's as leads, a shipped rule below the floor
whose links still read strong, an old version's links read strong once the profile runs
another, a label no erasure finds. The other wire cases, a person's call over MCP among
them, are the unit tests' (`test_link_audits_app.py`). Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, NotFoundError
from server.erasure.app import saga_steps
from server.erasure.store import steps_item_links
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_link_audits import (
    KnowledgeLinksAuditInput,
    KnowledgeLinksAuditOutput,
)
from server.knowledge.api.models_links import LinksRequest
from server.knowledge.app import (
    item_derive,
    item_links_read,
    item_links_write,
    link_audits,
    links_expand,
    source_profile,
    source_sync,
)
from server.knowledge.app import worklist as knowledge_worklist
from server.knowledge.domain import reference_rules
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import documents as documents_store
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.observability import invocation
from server.operations.base import Role
from server.settings import settings
from tests.integration._in_process import drain, stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
OTHER_NS = "ops"
NAME = "tickets"
ERROR_CODES: dict[str, Any] = {
    "id": "error_codes",
    "pattern": r"\berror (?P<code>[0-9]{1,5})\b",
    "address": {"template": "error:{code}", "context": "none"},
    "output": [{"type": "mention", "entity_kind": "error_code", "capture": "code"}],
}
PROFILE = SourceProfile.model_validate({"extractors": [ERROR_CODES]})
TICKETS: dict[str, Any] = {
    "id": "ticket_refs",
    "pattern": r"\bACME-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/acme/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}
# `mentions` links are leads whatever the trust policy says; the trust entry stores the
# ticket extractor's `references` links strong, so they read strong once it passes.
TRUSTED = SourceProfile.model_validate(
    {"extractors": [TICKETS], "trust": [{"id": "refs", "rule": TICKETS["id"]}]}
)
# The shipped issue-link rule, its links stored strong; then the same rule held inline at
# version 2, a deployment extractor with no label.
URL_REFS = "url_references"
SHIPPED = SourceProfile.model_validate(
    {"extractors": [{"default": URL_REFS}], "trust": [{"id": "refs", "rule": URL_REFS}]}
)
INLINE_V2 = SourceProfile.model_validate(
    {
        "extractors": [
            {
                **json.loads(
                    reference_rules.canonical_json(reference_rules.default_rule(URL_REFS))
                ),
                "version": 2,
            }
        ],
        "trust": [{"id": "refs", "rule": URL_REFS}],
    }
)
URI = "https://tracker.example.com/acme/41"
# The subject of every call: the person who samples and labels, whose erasure finds their
# labels.
LABELLER = "ops@example.com"
TEXT = "The deploy failed with error 62."
NOBODY = "0" * 16


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    yield


async def _as[T](org: str, ns: str, call: Callable[[], Awaitable[T]], *, person: bool = False) -> T:
    """`call()` awaited as LABELLER, an admin of `org` in `ns` alone: by default on a
    service account's token, as an agent holds, under the transport the caller bound; with
    `person`, on a person's token over their own HTTP call."""
    caller = AuthInfo(
        subject=LABELLER,
        org=org,
        namespaces=(ns,),
        roles=(Role.ADMIN,),
        is_service_account=not person,
    )
    token = current_auth_var.set(caller)
    try:
        if not person:
            return await call()
        with invocation.bind({"transport": "http"}):
            return await call()
    finally:
        current_auth_var.reset(token)


async def _source(
    ch_client: Any, org: str, ns: str, profile: SourceProfile = PROFILE
) -> KnowledgeSource:
    """The source NAME of `ns`, its profile `profile`, applied by a service account's
    admin token."""
    seed_source(ch_client, org, ns, NAME)
    src = await sources_store.get_source(org, ns, NAME)
    assert src is not None
    await _as(org, ns, lambda: source_profile.apply(src, profile))
    return src


async def _synced(src: KnowledgeSource, uri: str = URI, text: str = TEXT) -> None:
    """`uri` written as the source's sync writes an item, its links derived."""
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    item = {"id": uri.rsplit("/", 1)[-1], "name": "Ticket", "modifiedTime": now}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(src, item, uri, text, ingested_format="")
    await drain()


# 13 items that each name the next five: 65 links of the ticket extractor, each item a
# start and every end an item of the source.
ITEMS = [f"https://tracker.example.com/acme/{100 + i}" for i in range(13)]
# As many issues, each naming the next five by their web links, which the shipped rule
# links to the issues' addresses.
ISSUES = [f"github://acme/web/issues/{100 + i}" for i in range(13)]
ISSUE_LINK = "https://github.com/acme/web/issues/{}"


async def _many(src: KnowledgeSource, uris: list[str] = ITEMS, ref: str = "ACME-{}") -> None:
    """Each of `uris` written naming the next five, each by its number in `ref`."""
    for i, uri in enumerate(uris):
        refs = ", ".join(ref.format(100 + (i + n) % len(uris)) for n in range(1, 6))
        await _synced(src, uri, f"Blocked by {refs}.")


async def _label_next(
    org: str, n: int, label: str = "correct", extractor: str = TICKETS["id"]
) -> list[KnowledgeLinksAuditOutput]:
    """Label `n` samples of `extractor` `label`, drawing as they run out: each label's
    answer."""
    out: list[KnowledgeLinksAuditOutput] = []
    while len(out) < n:
        drawn = await _audit(org, NS, extractor, action="sample", count=min(20, n - len(out)))
        assert drawn.samples, f"no sample left after {len(out)} labels"
        for sample in drawn.samples[: n - len(out)]:
            out.append(
                await _audit(
                    org, NS, extractor, action="label", sample_id=sample.sample_id, label=label
                )
            )
    return out


async def _extractor_links(
    org: str, authority: str = "strong", uris: list[str] = ITEMS
) -> dict[str, set[str]]:
    """The authority a links read serves each of `uris`' extractor links at, by item, as
    `knowledge.get` reads them on LABELLER's service account admin token."""
    out: dict[str, set[str]] = {}
    rows = await documents_store.get_many_by_uris(org, NS, uris)
    for seed in rows:
        body = KnowledgeGetInput(
            org=org,
            namespace=NS,
            source_uri=seed.source_uri,
            links=LinksRequest(authority=authority),
        )
        walk = await _as(org, NS, lambda b=body, d=seed: item_links_read.read_links(b, d, call={}))
        out[seed.source_uri] = {
            e.authority
            for e in walk.graph().edges
            if any(a.startswith("extractor:") for a in e.asserters)
        }
    return out


async def _due(org: str) -> list[Any]:
    _, _, entries = await knowledge_worklist.extractors_due(org, NS, 10, None)  # type: ignore[arg-type]
    return entries


async def _audit(
    org: str, ns: str, extractor: str = ERROR_CODES["id"], **args: Any
) -> KnowledgeLinksAuditOutput:
    """`knowledge.links.audit` of an extractor, inline or shipped, as a person who
    administers `org` in `ns`, LABELLER, on their own HTTP call: only a person samples and
    labels."""
    body = KnowledgeLinksAuditInput(org=org, namespace=ns, source=NAME, extractor=extractor, **args)
    return await _as(org, ns, lambda: link_audits.handle_knowledge_links_audit(body), person=True)


async def _tickets(org: str, **args: Any) -> KnowledgeLinksAuditOutput:
    return await _audit(org, NS, TICKETS["id"], **args)


async def _missing(org: str, ns: str, sample_id: str) -> str:
    """The message a label of `sample_id` is refused with."""
    with pytest.raises(NotFoundError) as e:
        await _audit(org, ns, action="label", sample_id=sample_id, label="correct")
    return str(e.value.to_detail()["message"])


async def test_an_admin_samples_and_labels_a_link(ch_client: Any, gate_open: None) -> None:
    org = unique_org("audit-label")
    async with stores():
        src = await _source(ch_client, org, NS)
        await _synced(src)
        drawn = await _audit(org, NS, action="sample", count=5)
        (sample,) = drawn.samples
        labelled = await _audit(
            org, NS, action="label", sample_id=sample.sample_id, label="correct"
        )
        again = await _audit(org, NS, action="sample", count=5)
    assert (drawn.origin, drawn.serving, drawn.labels) == ("deployment", "lead", 0)
    assert (sample.relation, sample.owner.address, sample.to.address) == (
        "mentions",
        URI,
        "entity:error_code/62",
    )
    assert sample.span is not None and sample.span.text == "error 62"
    assert (labelled.labels, labelled.correct, labelled.unlabelled) == (1, 1, 0)
    assert again.samples == [] and again.correct == 1


async def test_a_service_account_admin_is_refused_samples_and_labels(
    ch_client: Any, gate_open: None
) -> None:
    """A service account's admin token over HTTP, as an agent holds, is refused sample and
    label before any read, so nothing is drawn and no label is written; status answers it,
    with counts, the interval and the serving state, no item text. Fails when a token that
    stands for no person is shown item text or labels a link."""
    org = unique_org("audit-agent")
    async with stores():
        src = await _source(ch_client, org, NS)
        await _synced(src)
        refused = []
        with invocation.bind({"transport": "http"}):
            for args in (
                {"action": "sample", "count": 5},
                {"action": "label", "sample_id": NOBODY, "label": "correct"},
            ):
                body = KnowledgeLinksAuditInput(
                    org=org, namespace=NS, source=NAME, extractor=ERROR_CODES["id"], **args
                )
                with pytest.raises(AuthInsufficientError) as e:
                    await _as(org, NS, lambda b=body: link_audits.handle_knowledge_links_audit(b))
                refused.append(e.value.extra)
            status_body = KnowledgeLinksAuditInput(
                org=org, namespace=NS, source=NAME, extractor=ERROR_CODES["id"]
            )
            status = await _as(
                org, NS, lambda: link_audits.handle_knowledge_links_audit(status_body)
            )
        rows = await _rows(ch_client, org)
    assert refused == [{"reason": "person_only", "refused_action": "link_audit"}] * 2
    assert (status.labels, status.unlabelled) == (0, 0) and rows == []


async def test_knowledge_links_audit_out_of_reach_answers_as_missing(
    ch_client: Any, gate_open: None
) -> None:
    """A person who administers another org, and one who administers another namespace of
    this org, each with a source of the same name and profile, name this namespace's
    sample. Fails when the answer differs from the one for a sample nobody drew, or a label
    lands anywhere."""
    org, other = unique_org("audit-home"), unique_org("audit-other")
    async with stores():
        src = await _source(ch_client, org, NS)
        await _synced(src)
        (sample,) = (await _audit(org, NS, action="sample", count=5)).samples
        await _source(ch_client, other, NS)
        await _source(ch_client, org, OTHER_NS)
        refused = {
            (o, ns): (await _missing(o, ns, sample.sample_id), await _missing(o, ns, NOBODY))
            for o, ns in ((other, NS), (org, OTHER_NS))
        }
        theirs = await _audit(other, NS)
        next_door = await _audit(org, OTHER_NS)
        home = await _audit(org, NS)
    for named, nobody in refused.values():
        assert named.replace(sample.sample_id, NOBODY) == nobody
    assert theirs.labels == next_door.labels == home.labels == 0
    assert home.unlabelled == 1


async def test_twelve_then_thirty_eight_labels_promote_and_settle(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At a floor of 0.90, 12 correct labels leave the ticket extractor serving leads: the
    worklist lists it and a read of strong links leaves its links out. 38 more, the lower
    bound rising with each, pass it: the entry settles and the links read strong."""
    monkeypatch.setattr(settings, "knowledge_extractor_precision_floor", 0.90)
    org = unique_org("audit-promote")
    async with stores():
        src = await _source(ch_client, org, NS, TRUSTED)
        await _many(src)
        first = await _label_next(org, 12)
        due = await _due(org)
        strong_before = await _extractor_links(org)
        every_before = await _extractor_links(org, "all")
        rest = await _label_next(org, 38)
        due_after = await _due(org)
        strong_after = await _extractor_links(org)
    assert (first[-1].labels, first[-1].serving, first[-1].labels_to_promote) == (12, "lead", 38)
    [entry] = due
    assert (entry.ref, entry.state) == ("tickets/ticket_refs@1", "too_few_labels")
    assert entry.label.endswith("38 more correct labels to promote")
    assert all(not a for a in strong_before.values())
    assert set().union(*every_before.values()) == {"lead"}
    bounds = [a.lower_bound or 0.0 for a in [*first, *rest]]
    assert bounds == sorted(bounds)
    assert (rest[-1].labels, rest[-1].verdict, rest[-1].serving) == (50, "passing", "strong")
    assert rest[-1].labels_to_promote is None and due_after == []
    assert set().union(*strong_after.values()) == {"strong"}


def _extractor_versions(ch_client: Any, org: str) -> set[str]:
    """The versions of the extractors that assert a live link of `org`."""
    rows = ch_client.query(
        "SELECT DISTINCT asserter FROM loom.item_links FINAL "
        "WHERE org = {org:String} AND removed = 0 AND startsWith(asserter, 'extractor:')",
        parameters={"org": org},
    ).result_rows
    return {str(r[0]).rsplit("@", 1)[1] for r in rows}


async def test_a_shipped_rule_below_the_floor_reads_lead_until_a_new_version(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shipped issue-link rule's links, stored strong, read strong while it has no
    label. 51 correct labels of 60 put it below the floor: its links read as leads, a read
    of strong links leaves them out, the worklist names why and the floor leg counts it.
    The rule applied inline at version 2, before any backfill, leaves version 1's links
    leads, since no current version serves them, and lists version 2 for its labels. The
    backfill derives version 2's links, and 50 correct labels at a floor of 0.90 pass it:
    its links read strong and the worklist settles."""
    org = unique_org("audit-floor")
    async with stores():
        src = await _source(ch_client, org, NS, SHIPPED)
        await _many(src, ISSUES, ISSUE_LINK)
        before = await _extractor_links(org, uris=ISSUES)
        await _label_next(org, 51, extractor=URL_REFS)
        labelled = await _label_next(org, 9, "incorrect", extractor=URL_REFS)
        every = await _extractor_links(org, "all", ISSUES)
        strong = await _extractor_links(org, uris=ISSUES)
        due = await _due(org)
        index = await link_audits.read_index(org)
        counted = await link_audits.below_floor_count(stop_at=float("inf"))
        await _as(org, NS, lambda: source_profile.apply(src, INLINE_V2))
        link_audits._serving.clear()  # read as once the index's 30 s are past
        every_v2 = await _extractor_links(org, "all", ISSUES)
        strong_v2 = await _extractor_links(org, uris=ISSUES)
        due_v2 = await _due(org)
        monkeypatch.setattr(sources_store, "all_active_sources", AsyncMock(return_value=[src]))
        for _ in range(10):  # each pass derives a page of the source's lap
            await item_derive.run_pass(deadline_s=60)
            if _extractor_versions(ch_client, org) == {"2"}:
                break
        await drain()
        backfilled = _extractor_versions(ch_client, org)
        monkeypatch.setattr(settings, "knowledge_extractor_precision_floor", 0.90)
        promoted = await _label_next(org, 50, extractor=URL_REFS)
        strong_after = await _extractor_links(org, uris=ISSUES)
        due_after = await _due(org)
    assert set().union(*before.values()) == {"strong"}
    last = labelled[-1]
    assert (last.origin, last.correct, last.incorrect, last.verdict, last.serving) == (
        "default",
        51,
        9,
        "below_floor",
        "lead",
    )
    assert set().union(*every.values()) == {"lead"} and all(not a for a in strong.values())
    [entry] = due
    assert (entry.ref, entry.state) == ("tickets/url_references@1", "below_floor")
    assert [a.ref for a in index.versions if a.serving.verdict == "below_floor"] == [
        "tickets/url_references@1"
    ]
    assert counted >= 1
    assert set().union(*every_v2.values()) == {"lead"} and all(not a for a in strong_v2.values())
    assert [(e.ref, e.state) for e in due_v2] == [("tickets/url_references@2", "too_few_labels")]
    assert backfilled == {"2"}
    assert (promoted[-1].version, promoted[-1].origin, promoted[-1].verdict) == (
        2,
        "deployment",
        "passing",
    )
    assert promoted[-1].serving == "strong" and due_after == []
    assert set().union(*strong_after.values()) == {"strong"}


SECRET = "https://tracker.example.com/acme/99"
NEXT_DOOR = "https://tracker.example.com/acme/42"


async def test_an_end_the_admin_cannot_read_is_never_sampled(
    ch_client: Any, gate_open: None
) -> None:
    """An item of the source links to one stored in a namespace the sampling person, an
    admin of the source's namespace alone, does not read, and to one they read. Only the
    readable link is sampled, and nothing of the other item, not its title, is answered."""
    org = unique_org("audit-reach")
    async with stores():
        seed_source(ch_client, org, "restricted", "vault")
        vault = await sources_store.get_source(org, "restricted", "vault")
        assert vault is not None
        await _synced(vault, SECRET, "Secret plan for the launch.")
        seed_source(ch_client, org, NS, NAME)
        src = await sources_store.get_source(org, NS, NAME)
        assert src is not None
        await _as(org, NS, lambda: source_profile.apply(src, TRUSTED))
        await _synced(src, NEXT_DOOR, "The login page times out.")
        await _synced(src, URI, "Blocked by ACME-99 and ACME-42.")
        drawn = await _tickets(org, action="sample", count=10)
    assert [(s.owner.address, s.to.address) for s in drawn.samples] == [(URI, NEXT_DOOR)]
    shown = drawn.model_dump_json()
    assert "restricted" not in shown and "Secret plan" not in shown and SECRET not in shown


async def _rows(ch_client: Any, org: str) -> list[tuple[str, str]]:
    """Every version of every audit row of `org`, as (sample id, label)."""
    return [
        (str(r[0]), str(r[1]))
        for r in ch_client.query(
            "SELECT sample_id, toString(label) FROM loom.link_audit_labels WHERE org = {org:String}",
            parameters={"org": org},
        ).result_rows
    ]


async def test_erasure_removes_labels(ch_client: Any, gate_open: None) -> None:
    """The labelling person's erasure finds the sample they labelled by their principal and
    deletes every version of it; the namespace's erasure deletes the rest."""
    org = unique_org("audit-erase")
    async with stores():
        src = await _source(ch_client, org, NS, TRUSTED)
        await _many(src)
        drawn = await _tickets(org, action="sample", count=3)
        labelled = drawn.samples[0].sample_id
        await _tickets(org, action="label", sample_id=labelled, label="correct")
        before = await _rows(ch_client, org)
        await saga_steps._step_delete_link_audits_by_user(org, LABELLER)
        after_user = await _rows(ch_client, org)
        await steps_item_links.delete_audits_by_namespace(org, NS)
        after_namespace = await _rows(ch_client, org)
    assert (labelled, "correct") in before and len({s for s, _ in before}) == 3
    assert labelled not in {s for s, _ in after_user}
    assert {s for s, _ in after_user} == {s.sample_id for s in drawn.samples[1:]}
    assert after_namespace == []
