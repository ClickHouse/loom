"""Decision client — decisions as first-class records.

d = await agent.decision.record(
    category="deploy", scenario="Roll back or hotfix the 26.5 image?",
    reasoning="Rollback is 2 minutes; the fix is untested.", outcome="rollback",
    alternatives=["hotfix forward", "wait for the nightly"], confidence=0.8,
    caused_by=["ci:flaky-runner"], run_id=run["run_id"],
)
prior = await agent.decision.precedents("rollback vs hotfix on a bad image", category="deploy")
await agent.decision.outcome(d["memory_key"], "rollback took 90s; no user impact", success=True)
await agent.decision.review(memory_id, "confirm", if_match_sha256=content_sha256)
await agent.decision.review(memory_id, "decline", proposed_revision_id=revision_id)
waiting = await agent.decision.review_queue(origin="meeting", participant_mine=True)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Literal

from loom._decision_filters import DecisionOrigin, add_decision_filters
from loom.memory import SourceClass
from loom.run import current_run_id

if TYPE_CHECKING:
    from loom.agent import Agent


# The actions `review` sends.
REVIEW_ACTIONS = ("confirm", "correct", "reject", "withdraw", "accept", "decline")


class DecisionClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    async def record(
        self,
        *,
        category: str,
        scenario: str,
        reasoning: str,
        outcome: str,
        alternatives: Sequence[str] | None = None,
        confidence: float = 0.0,
        stage: Literal["decided", "proposed"] = "decided",
        decision_maker: str = "",
        caused_by: Sequence[str] | None = None,
        influenced_by: Sequence[str] | None = None,
        depends_on: Sequence[str] | None = None,
        supersedes: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        run_id: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        valid_at: datetime | None = None,
        files: Sequence[str] | None = None,
        source_resource_id: str = "",
        source_class: SourceClass | None = None,
        answered_via: str = "",
        owner: str = "",
        due: date | None = None,
        evidence: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Returns {memory_key, record_id, superseded_prior, edges_written,
        depends_on_linked, depends_on_unknown, upstream_not_live, watches_upstream,
        notes_settled, answered_via, addressed_to, superseded_keys, supersedes_skipped,
        resting_documents, resting_documents_total, people, ignored_args, degraded?,
        next}.

        `decision_maker`, `owner` and `due`: who decided, who carries the decision out
        and the date they committed to. `people` holds them as stored, each with the
        basis the server set (`stated`, `asserted`, `reviewed` or `self`): a basis is
        never sent. `evidence`: up to 10 stored turns that state them, each
        {"source_uri", "turn"} or {"source_uri", "offset_ms"}, with "namespace" for a
        document outside the agent's namespace; a field they state is `stated`, any
        other sent field `asserted`. `degraded` holds `decision_evidence: unread` when
        the evidence could not be checked. `owner`, `due` and `evidence` need this
        release on every server of the deployment: a server of an earlier release stores
        none of the three and names them in `ignored_args`, so the call raises
        `NotAppliedError` after the write, and this release refuses them with 503
        `rollout_incomplete` while a server too old to keep them is live.

        `caused_by` and `influenced_by`: what prompted or shaped the decision; never
        flagged. `depends_on`: memory keys of facts that must stay true for the decision
        to hold; each becomes a `depends_on` edge, and when one of those memories
        changes, reads of the decision say so. Naming a key again writes its edge again,
        which settles its note for every row at the decision's key (listed in
        `notes_settled`). Check `depends_on_unknown` for typos.
        `supersedes`: keys of up to 5 decisions in this namespace that this one
        replaces. Those it retired are in `superseded_keys`; each other is in
        `supersedes_skipped` with why (`unknown`, `same_key` or `not_permitted`).
        Refused with stage "proposed". `resting_documents`: the documents you can read
        that rest on a decision this call superseded or revised (at most 20, of
        `resting_documents_total`); `next` names them.
        `stage`: "proposed" for an option put forward and not yet chosen or built;
        its statement reads "Proposed ..." instead of "Decided ...".
        `files`: the repo files this decision governs; `memory.for_file` serves it
        before an edit of them. `source_resource_id`: the document, file or URL the
        decision was taken from. `source_class`: "derived", "external" or
        "imported" to declare where it came from; a request may only downgrade.
        `answered_via`: "in_session" for a question the run's person answered in the
        session, with `run_id` naming a run of that person; the server stores it only
        then, and otherwise names it in `ignored_args` and stores how the call came.
        """
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "agent": self._agent.agent,
            "category": category,
            "scenario": scenario,
            "reasoning": reasoning,
            "outcome": outcome,
            "alternatives": list(alternatives or []),
            "confidence": confidence,
            "decision_maker": decision_maker,
            "caused_by": list(caused_by or []),
            "influenced_by": list(influenced_by or []),
            "tags": list(tags or []),
        }
        if depends_on:
            payload["depends_on"] = list(depends_on)
        if supersedes:
            payload["supersedes"] = list(supersedes)
        if stage != "decided":
            payload["stage"] = stage
        if run_id or current_run_id():
            payload["run_id"] = run_id or current_run_id()
        if session_id is not None:
            payload["session_id"] = session_id
        if user_id is not None:
            payload["user_id"] = user_id
        if valid_at is not None:
            payload["valid_at"] = valid_at.isoformat()
        if isinstance(files, str):
            raise TypeError("files takes a list of paths, not one string")
        if files is not None:
            payload["files"] = list(files)
        if source_resource_id:
            payload["source_resource_id"] = source_resource_id
        if source_class is not None:
            payload["source_class"] = source_class
        if answered_via:
            payload["answered_via"] = answered_via
        if owner:
            payload["owner"] = owner
        if due is not None:
            payload["due"] = due.isoformat()
        if evidence:
            payload["evidence"] = [dict(ref) for ref in evidence]
        return await self._agent.transport.post("/v1/decision.record", payload)

    async def precedents(
        self,
        query: str,
        *,
        category: str = "",
        top_k: int = 5,
        with_outcome_only: bool = False,
        namespaces: Sequence[str] | None = None,
        owner: str | None = None,
        decision_maker: str | None = None,
        origin: DecisionOrigin | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        """Returns {precedents: [DecisionRow...], embedding_model}; each row names its
        `namespace`. `namespaces`: other namespaces you can read to search too, up to 10;
        `top_k` counts the precedents of all of them. A server that searches only the
        agent's namespace raises `NotAppliedError`.

        `owner` and `decision_maker` keep a person's decisions, the person named by a
        person address (`entity:<kind>/<key>`) or an email, never a name; `origin` keeps
        one origin (`meeting`, `chat`, `email`, `issue`, `document` or `recorded`), and
        `since` and `until` (timezone-aware) bound when a decision was said. `top_k`
        counts the decisions the filters keep. A server that does not apply a filter
        raises `NotAppliedError`."""
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "agent": "*",
            "query": query,
            "category": category,
            "top_k": top_k,
            "with_outcome_only": with_outcome_only,
        }
        if isinstance(namespaces, str):
            raise TypeError("namespaces takes a list of namespaces, not one string")
        if namespaces:
            payload["namespaces"] = list(namespaces)
        add_decision_filters(
            payload,
            owner=owner,
            decision_maker=decision_maker,
            origin=origin,
            since=since,
            until=until,
        )
        return await self._agent.transport.post("/v1/decision.precedents", payload)

    async def outcome(
        self,
        memory_key: str,
        realized_outcome: str,
        *,
        success: bool | None = None,
    ) -> dict[str, Any]:
        """Returns {memory_key, updated, memories_credited, resting_documents,
        resting_documents_total, next}."""
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "memory_key": memory_key,
            "realized_outcome": realized_outcome,
        }
        if success is not None:
            payload["success"] = success
        return await self._agent.transport.post("/v1/decision.outcome", payload)

    async def review(
        self,
        memory_id: str,
        action: Literal["confirm", "correct", "reject", "withdraw", "accept", "decline"],
        *,
        if_match_sha256: str = "",
        if_version: int | str | None = None,
        if_record_version: str | None = None,
        outcome: str | None = None,
        reasoning: str | None = None,
        alternatives: Sequence[str] | None = None,
        owner: str | None = None,
        due: date | Literal[""] | None = None,
        decision_maker: str | None = None,
        reason: str = "",
        note: str = "",
        proposed_revision_id: str = "",
    ) -> dict[str, Any]:
        """Confirm, correct, mark wrong or withdraw a decision, or accept or decline its
        proposed revision. The decision `memory_id` is found by its id in whichever
        namespace you read that holds it; the agent's namespace is only where you work.
        Only a person reviews; a service account's confirm is recorded as checked by a
        process. `confirm`, `correct`, `reject` and `accept` name the `content_sha256` you
        read (`memory.get_by_id`) in `if_match_sha256` and are refused with 409 when the
        text changed since. Read with `include_review_text=True`. Send `version_text` as
        `if_version` and `review_record_version` as `if_record_version` to catch a new
        owner or due date even when only the record changed.
        Writers of the decision's namespace confirm any decision; a
        person who took part in the item it was mined from, matched by a verified email, a
        verified alias or a person key, confirms with read access. A confirm also confirms
        the owner and decision maker it names.

        `correct` writes the `outcome`, `reasoning`, `alternatives`, `owner`, `due` or
        `decision_maker` you give as a new version under the same key and confirms it
        ('' clears a person or the due date); the category and scenario stay. An `owner`
        or `decision_maker` that is an email a Loom account holds verified, or a person
        address you can read, links the person; other text is kept as a name. `reject`
        marks the decision wrong: it leaves search and is not mined again from its quote;
        `reason` (up to 500 characters) is kept on the record, never on the memory.
        Marking wrong a decision another person confirmed or edited, or a pinned one,
        needs a namespace admin. `withdraw` undoes your own confirmation, or your own
        mark, which reopens the decision; a namespace admin's withdraw reopens a decision
        another person marked wrong. `accept` makes the pending revision
        `proposed_revision_id` (decision.review_queue, memory.get_by_id) the current
        version, confirmed as written; `decline` drops it and leaves the decision as it
        is. Writers correct, mark wrong, accept and decline. `note`: up to 500
        characters, kept on the record.

        Returns {changed, memory_id, namespace, source_class, version, content_sha256,
        status, confirmation, review_id, actor, check_flags_reviewed, sha256_before,
        participant, reopened, as_admin, stored_people}; `changed` is false for a repeat,
        which writes no record, `actor` is who the record names, `source_class` the
        decision's class when it was copied, and `stored_people` the stored owner,
        decision maker and due date after a confirm, correct or accept."""
        if action not in REVIEW_ACTIONS:
            raise ValueError(f"action is one of {', '.join(REVIEW_ACTIONS)}, not {action!r}")
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "memory_id": memory_id,
            "action": action,
        }
        if if_match_sha256:
            payload["if_match_sha256"] = if_match_sha256
        if if_version is not None:
            payload["if_version"] = if_version
        if if_record_version is not None:
            payload["if_record_version"] = if_record_version
        if proposed_revision_id:
            payload["proposed_revision_id"] = proposed_revision_id
        given = {
            "outcome": outcome,
            "reasoning": reasoning,
            "alternatives": None if alternatives is None else list(alternatives),
            "owner": owner,
            "due": due.isoformat() if isinstance(due, date) else due,
            "decision_maker": decision_maker,
        }
        if fields := {k: v for k, v in given.items() if v is not None}:
            payload["fields"] = fields
        if reason:
            payload["reason"] = reason
        if note:
            payload["note"] = note
        return await self._agent.transport.post("/v1/decision.review", payload)

    async def review_queue(
        self,
        *,
        origin: Literal["meeting", "chat", "email", "issue", "document"] | None = None,
        kind: Literal[
            "proposed_revision",
            "returned",
            "unconfirmed",
            "people_lead",
            "owner_inactive",
            "owner_unadmitted",
        ]
        | None = None,
        source: str = "",
        has_check_flags: bool | None = None,
        needs_evidence: bool | None = None,
        participant_mine: bool = False,
        window_days: int = 30,
        source_uri: str = "",
        memory_key: str = "",
        marked_wrong: bool = False,
        include_quotes: bool = False,
        limit: int = 20,
        cursor: str = "",
    ) -> dict[str, Any]:
        """The decisions of the agent's namespace that wait for a person, newest said
        first: a revision a later statement proposed, a kept version re-derived from the
        collection's other sources when its source stopped being read by the whole
        collection (at every date), a decision mined from a meeting, a chat conversation,
        an email thread, an issue or a document that no person confirmed, and an owner or
        decision maker no person confirmed. `kind` keeps one of those
        (`proposed_revision`, `returned`, `unconfirmed`, `people_lead`) or lists the open
        decisions whose owner left (`owner_inactive`, at every date) or the private
        decisions you review whose owner can no longer read them (`owner_unadmitted`, at
        every date). `origin` keeps one kind of source; `source` one source's items;
        `source_uri` one item; `memory_key` one decision. `has_check_flags` and
        `needs_evidence` keep the rows with (True) or without (False) words to check or a
        request for evidence; `participant_mine` keeps the items you took part in, the
        decisions whose owner or decision maker is linked to you and the decisions you
        confirmed. `window_days` (0: every date) bounds when each decision was said.
        `marked_wrong` lists the decisions whose mark stands instead, newest mark first,
        filtered by `origin` or `memory_key` only. `include_quotes` serves each row's
        other supporting quotes. Pass the answer's `next_cursor` back with the same
        filters for the next page.

        Returns {rows, total, participant_items, older_total, no_reviewer_count,
        no_reviewer_capped, next_cursor, degraded}; each row has the decision's
        memory_id, content_sha256 (what `review` names), outcome, kind and kinds, item,
        quote, confirmation, check_flags, its proposed_revision when one waits, and the
        review actions it offers you. `total` is an upper bound for the namespace's own
        decisions, since a page drops the rows its reviews settle, and a floor for its
        private ones: those the mirror rows that page read admit you to. A page can hold
        none while `next_cursor` names the next, and such a page counts no
        `older_total`: only an empty first page with no next page does, under a window.
        `no_reviewer_count`, to an admin of the namespace, counts the private decisions
        no person their item's list admits may review, with no content, a floor with
        `no_reviewer_capped`; 0 for anyone else."""
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "window_days": window_days,
            "limit": limit,
        }
        if has_check_flags is not None:
            payload["has_check_flags"] = has_check_flags
        if needs_evidence is not None:
            payload["needs_evidence"] = needs_evidence
        optional: dict[str, Any] = {
            "origin": origin,
            "kind": kind,
            "source": source,
            "participant_mine": participant_mine,
            "source_uri": source_uri,
            "memory_key": memory_key,
            "marked_wrong": marked_wrong,
            "include_quotes": include_quotes,
            "cursor": cursor,
        }
        payload.update({k: v for k, v in optional.items() if v not in (None, "", False)})
        return await self._agent.transport.post("/v1/decision.review_queue", payload)
