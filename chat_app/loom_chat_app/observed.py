"""The observed sources an asker could present their own account to, for the connect
lines after a direct-message answer and the sources command.

An observed source reads each item through the accounts of the people who present to
it, so an item reaches a reader only while they present. `knowledge.source.list` with
`presentable: true` lists the observed sources on the collections the caller reads,
each with the caller's presenter state. The app reads it under the asker's delegated
token, on a declaring agent, or acting for them; a person's own state comes only with
their token, and acting for them every state reads ''. A Loom that does not list by
presenter names the field in `ignored_args`, or refuses it, and is read as listing
nothing: a namespace's sources in its place would offer sources the asker cannot present
to.

A listing is kept per member and way of reading for `PRESENTABLE_CACHE_S` in this
process, never shared between people, as the catalogue is. A failed read is not kept.
No line names or counts what a source holds: the listing names sources only.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal
from urllib.parse import urlencode

from loom.errors import LoomError
from loom.session_protection import SessionProtectionUnavailable

from loom_chat_app import logs
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import Asker, LoomClient, LoomFailure
from loom_chat_app.private_lines import safe_link
from loom_chat_app.ttl_cache import TtlCache

# The most connect lines one answer sends: each is its own notification in the asker's
# direct conversation, and the rest wait for a later answer.
CONNECT_LINES_PER_ANSWER: Final = 2
# How long a member's listing is shown before it is read again.
PRESENTABLE_CACHE_S: Final = 600.0
CACHE_MAX_ENTRIES: Final = 10_000
OP: Final = "knowledge.source.list"
_FIELD: Final = "presentable"
# How the listing was read: under the asker's delegated token, or acting for them.
Mode = Literal["delegated", "acting_for"]
# Whose listing is kept: the platform, workspace and member, and the way it was read.
Key = tuple[str, str, str, Mode]


@dataclass(frozen=True)
class ObservedSource:
    source_id: str
    name: str
    kind: str
    namespace: str  # the collection the source is registered in
    presenting: bool  # whether the asker presents to it


@dataclass(frozen=True)
class Presentable:
    sources: tuple[ObservedSource, ...]  # by name


class ListingUnavailable(Exception):
    """The listing failed: the connect lines send nothing, and the sources command says
    the listing could not be read."""


def _refuses_field(e: Exception) -> bool:
    """Whether Loom refused the request for the `presentable` field itself, as a build
    that does not know it may."""
    if not isinstance(e, LoomError | LoomFailure):
        return False
    return 400 <= e.status < 500 and e.detail.get("field") == _FIELD


def parsed(answer: Mapping[str, Any]) -> Presentable | None:
    """The listing in `answer`, by name; None when Loom named `presentable` in
    `ignored_args` or answered no list of it."""
    ignored = answer.get("ignored_args")
    if isinstance(ignored, list) and _FIELD in ignored:
        return None
    rows = answer.get(_FIELD)
    if not isinstance(rows, list):
        return None
    sources = (
        ObservedSource(
            str(row["id"]),
            str(row.get("name") or row["id"]),
            str(row.get("kind") or ""),
            str(row.get("namespace") or ""),
            row.get("presenter_state") == "presenting",
        )
        for row in rows
        if isinstance(row, Mapping) and row.get("id")
    )
    return Presentable(
        tuple(sorted(sources, key=lambda s: (s.name.casefold(), s.namespace, s.source_id)))
    )


async def presentable(read: Callable[[], Awaitable[Mapping[str, Any]]]) -> Presentable | None:
    """The listing `read` answers: None when Loom refuses the field or names it in
    `ignored_args`. Any other refusal or failure, and `SessionProtectionUnavailable`,
    which a declaring agent raises and which is no `LoomError`, is logged at warning by
    its class alone and raised as `ListingUnavailable`."""
    try:
        answer = await read()
    except (LoomError, LoomFailure, SessionProtectionUnavailable) as e:
        if _refuses_field(e):
            return None
        logs.warning("presentable_unavailable", error=type(e).__name__)
        raise ListingUnavailable(type(e).__name__) from e
    return parsed(answer)


def connect_targets(p: Presentable, namespaces_read: Collection[str]) -> list[ObservedSource]:
    """The sources the asker does not present to, on a collection the answer read, by
    name."""
    return [s for s in p.sources if not s.presenting and s.namespace in namespaces_read]


def connect_link(cfg: ChatAppConfig, source: ObservedSource) -> str:
    """The dashboard's Connected accounts page for the source's kind, where the asker
    connects their account and presents; '' without `ui.dashboard_url`, or with one a
    line may not carry (`private_lines.safe_link`)."""
    base = cfg.ui.dashboard_url
    if not base:
        return ""
    link = f"{base}/settings/connected-accounts?{urlencode({'kind': source.kind})}"
    return link if safe_link(link) else ""


class Listings:
    """Each member's listing, read when asked and kept `PRESENTABLE_CACHE_S` by the
    `monotonic` clock, which a step of the wall clock never moves."""

    def __init__(
        self,
        cfg: ChatAppConfig,
        loom: LoomClient,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._loom = loom
        # Each listing in a tuple of one, so a Loom that lists nothing is kept too.
        self._kept: TtlCache[Key, tuple[Presentable | None]] = TtlCache(
            PRESENTABLE_CACHE_S, CACHE_MAX_ENTRIES, clock=monotonic
        )

    def _body(self) -> dict[str, Any]:
        # The op authorizes on a namespace the caller reads: the home one.
        return {"org": self._cfg.loom.org, "namespace": self._cfg.loom.namespace, _FIELD: True}

    async def _kept_or(
        self, key: Key, read: Callable[[], Awaitable[Mapping[str, Any]]]
    ) -> Presentable | None:
        if (hit := self._kept.get(key)) is not None:
            return hit[0]
        found = await presentable(read)
        self._kept.put(key, (found,))
        return found

    async def delegated(
        self, member: tuple[str, str, str], bearer: str, *, request_id: str
    ) -> Presentable | None:
        """The listing under the person's delegated token `bearer`, on an agent built for
        the read, which declares session protection as every read under that token does."""

        async def read() -> Mapping[str, Any]:
            async with self._loom.declared(bearer, request_id=request_id) as agent:
                result = await agent.transport.post_with_meta(
                    f"/v1/{OP}", self._body(), request_id=request_id
                )
            return result.data

        return await self._kept_or((*member, "delegated"), read)

    async def acting_for(
        self, member: tuple[str, str, str], asker: Asker, *, request_id: str
    ) -> Presentable | None:
        """The listing acting for `asker`, on the app's own credential, which declares
        nothing: only the sources on collections both the app and the asker read."""

        async def read() -> Mapping[str, Any]:
            return await self._loom.call(
                OP,
                self._body(),
                request_id=request_id,
                on_behalf_of=asker.on_behalf_of,
                unmapped_person=asker.unmapped_person,
            )

        return await self._kept_or((*member, "acting_for"), read)
