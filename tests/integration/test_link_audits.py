"""`knowledge.links.audit` against a ClickHouse server, through the profile, sync write
and audit calls in this process: an extractor held inline in a source's profile derives a
`mentions` link from a synced item, an admin's sample draws that link with the span that
matched in the item's text, and a label counts toward the version's interval and leaves
the sample out of the next draw; another org's admin, or an admin of another namespace,
with a source of the same name, who names that sample gets the answer for a sample
nobody drew and labels nothing.

A defect these fail on: a draw statement ClickHouse refuses or that misses the version's
live links, a span cut from other text than the one the derive matched, a sample drawn
twice, and a sample or label keyed without the namespace or org. The wire cases are the
unit tests' (`test_link_audits_app.py`). Skips without LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.errors import NotFoundError
from server.knowledge.api.models_link_audits import (
    KnowledgeLinksAuditInput,
    KnowledgeLinksAuditOutput,
)
from server.knowledge.app import (
    item_links_read,
    item_links_write,
    link_audits,
    links_expand,
    source_profile,
    source_sync,
)
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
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
URI = "https://tracker.example.com/acme/41"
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


async def _as[T](org: str, ns: str, call: Callable[[], Awaitable[T]]) -> T:
    """`call()` awaited as an admin of `org` in `ns` alone."""
    caller = AuthInfo(
        subject="ops@example.com",
        org=org,
        namespaces=(ns,),
        roles=(Role.ADMIN,),
        is_service_account=True,
    )
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


async def _source(ch_client: Any, org: str, ns: str) -> KnowledgeSource:
    """The source NAME of `ns`, its profile the inline extractor."""
    seed_source(ch_client, org, ns, NAME)
    src = await sources_store.get_source(org, ns, NAME)
    assert src is not None
    await _as(org, ns, lambda: source_profile.apply(src, PROFILE))
    return src


async def _synced(src: KnowledgeSource) -> None:
    """URI written as the source's sync writes an item, its links derived."""
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    item = {"id": URI.rsplit("/", 1)[-1], "name": "Ticket", "modifiedTime": now}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(src, item, URI, TEXT, ingested_format="")
    await drain()


async def _audit(org: str, ns: str, **args: Any) -> KnowledgeLinksAuditOutput:
    """`knowledge.links.audit` of the inline extractor, as an admin of `org` in `ns`."""
    body = KnowledgeLinksAuditInput(
        org=org, namespace=ns, source=NAME, extractor=ERROR_CODES["id"], **args
    )
    return await _as(org, ns, lambda: link_audits.handle_knowledge_links_audit(body))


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


async def test_knowledge_links_audit_out_of_reach_answers_as_missing(
    ch_client: Any, gate_open: None
) -> None:
    """Another org's admin, and an admin of another namespace of this org, each with a
    source of the same name and profile, name this namespace's sample. Fails when the
    answer differs from the one for a sample nobody drew, or a label lands anywhere."""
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
