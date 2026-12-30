"""Audit client. Surfaces tenant-scoped rows from loom.audit_log, and the read
receipts of the namespaces the caller administers.

page = await admin.audit.list(event_type="memory.delete", limit=100)
for row in page["rows"]:
    ...
while page.get("next_cursor"):
    # send the same filters with the cursor: other filters are refused 422 CURSOR_INVALID
    page = await admin.audit.list(
        event_type="memory.delete", cursor=page["next_cursor"], limit=100
    )

async for receipt in admin.audit.reads(bot="desk", since=week_ago):
    ...
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from loom.agent import Agent

# The kinds of team vocabulary term `audit.list` takes as `term_kind`.
TermKind = Literal["entity_type", "relation_verb", "attribute"]


class AuditClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    async def list(
        self,
        *,
        event_type: str | None = None,
        resolver_memory_ids: list[str] | None = None,
        actor: list[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        cursor: str | None = None,
        fields: list[str] | None = None,
        document: str | None = None,
        document_source: str | None = None,
        document_day: date | None = None,
        term_kind: TermKind | None = None,
        term_name: str | None = None,
        mirror_purges: bool = False,
    ) -> dict[str, Any]:
        """One page of audit rows, newest first. `term_kind` (`entity_type`,
        `relation_verb` or `attribute`) keeps only the rows of ontology terms of that kind,
        and `term_name` with it only those of the term with that exact name.
        `mirror_purges` (a platform admin's) adds the `knowledge.document.purged` rows of
        the namespace's mirrors, each under the namespace with `mirror: true`."""
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "limit": limit,
        }
        if event_type is not None:
            payload["event_type"] = event_type
        if resolver_memory_ids is not None:
            payload["resolver_memory_ids"] = resolver_memory_ids
        if actor is not None:
            # Exact actors, at most 20; pass them again with every cursor.
            payload["actor"] = actor
        if since is not None:
            payload["since"] = since.isoformat()
        if until is not None:
            # Only rows before this instant.
            payload["until"] = until.isoformat()
        if cursor is not None:
            payload["cursor"] = cursor
        if fields:
            # The row fields to return; unset, every field.
            payload["fields"] = list(fields)
        if document is not None:
            # One document's rows, by its address or a Drive or Slack link (namespace admins).
            payload["document"] = document
        if document_source is not None:
            payload["document_source"] = document_source
        if document_day is not None:
            # With document_source: the rows of its documents whose item time falls on this UTC day.
            payload["document_day"] = document_day.isoformat()
        if term_kind is not None:
            payload["term_kind"] = term_kind
        if term_name is not None:
            payload["term_name"] = term_name
        if mirror_purges:
            payload["mirror_purges"] = True
        return await self._agent.transport.post("/v1/audit.list", payload)

    async def reads(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        namespace: str | None = None,
        actor: Sequence[str] | None = None,
        bot: str | None = None,
        person: str | None = None,
        source_id: str | None = None,
        item: dict[str, str] | None = None,
        request_id: str | None = None,
        run: str | None = None,
        limit: int = 50,
    ) -> AsyncIterator[dict[str, Any]]:
        """Every read receipt the caller may see, newest first, one page at a time.

        Unlike `list()`, which sends the agent's namespace, this sends none unless
        `namespace` is given: the server then reads every namespace the caller
        administers in the org. With no `since` the server reads the last 24 hours
        before `until` (now when unset). `actor` holds exact reader principals, at most
        20; `person` matches a subject or an email as the reader, the person read for or
        an audience member; `item` is `{"kind": ..., "key": ...}`; `run` lists the
        receipts of one run. Each later page is sent as the server's `next` names it,
        until a page names none.
        """
        page = await self.reads_page(
            since=since,
            until=until,
            namespace=namespace,
            actor=actor,
            bot=bot,
            person=person,
            source_id=source_id,
            item=item,
            request_id=request_id,
            run=run,
            limit=limit,
        )
        while True:
            for row in page.get("rows") or []:
                yield row
            follow = page.get("next")
            if not follow:
                return
            page = await self._agent.transport.post(
                "/v1/audit.reads", dict(follow.get("arguments") or {})
            )

    async def reads_page(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        namespace: str | None = None,
        actor: Sequence[str] | None = None,
        bot: str | None = None,
        person: str | None = None,
        source_id: str | None = None,
        item: dict[str, str] | None = None,
        request_id: str | None = None,
        run: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """One page of `reads()`: `{rows, since, until, private_read, next}`. Send a
        later page's call as `next.arguments` holds it: the window and filters it names
        are the ones its cursor was issued for. The server reads the last 24 hours with
        no `since`, and the namespaces the caller administers with no `namespace`."""
        payload: dict[str, Any] = {"org": self._agent.org, "limit": limit}
        optional: dict[str, Any] = {
            "namespace": namespace,
            "actor": list(actor) if actor is not None else None,
            "bot": bot,
            "person": person,
            "source_id": source_id,
            "item": item,
            "request_id": request_id,
            "run": run,
            "since": since.isoformat() if since is not None else None,
            "until": until.isoformat() if until is not None else None,
            "cursor": cursor,
        }
        payload |= {key: value for key, value in optional.items() if value is not None}
        return await self._agent.transport.post("/v1/audit.reads", payload)
