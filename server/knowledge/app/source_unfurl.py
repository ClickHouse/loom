"""A source's unfurl option: its update, sent alone by a namespace admin, and the view a
source read answers (docs/features/knowledge.md#unfurling-links-to-allowlisted-hosts).

The option lives in the source's controls row (`knowledge_source_controls.unfurl_json`),
written under the sources lease with every other control carried. A source that takes
one is one this build syncs into its namespace or one assigned to a worker
(`domain.takes_unfurl`).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from server.auth import machines
from server.core import ch, hosts
from server.core.errors import BadConfigError, OverloadedError, ValidationError
from server.knowledge.api.models_sources import (
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
    UnfurlInput,
    UnfurlLimitsView,
    UnfurlStoredView,
    UnfurlView,
)
from server.knowledge.app import unfurl as unfurl_app
from server.knowledge.domain import sources as domain
from server.knowledge.domain import unfurl
from server.knowledge.domain.source_controls import ControlsUnreadable
from server.knowledge.domain.sources import KnowledgeSource
from server.memory.app.provenance import writer_actor
from server.settings import settings
from server.settings.catalog import ascii_host, is_bare_host

if TYPE_CHECKING:
    from server.knowledge.app.source_controls import GovernanceView

# The name of the setting each limit is held to after `knowledge_unfurl_`, by its field.
_LIMIT_SETTINGS = {
    "per_item": "links_per_item_max",
    "timeout_s": "timeout_s",
    "max_chars": "max_chars",
}


async def _require_unfurl_fleet() -> None:
    """The option is stored once every live replica runs UNFURL_MIGRATION: an older
    build's controls write would drop it."""
    if not await machines.fleet_at(ch.get_client(), unfurl.UNFURL_MIGRATION):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )


def _hosts(sent: Sequence[str]) -> tuple[str, ...]:
    """The hosts as stored: each a bare host name or IP literal as a host list names it
    (`ascii_host`, `is_bare_host`: no scheme, port, path or wildcard), distinct, and each
    one the outbound host allowlist admits, which bounds them only under
    `outbound_hosts_mode=enforce` (`hosts.egress_check`); 422 naming its place."""
    out: list[str] = []
    for i, raw in enumerate(sent):
        field = f"unfurl.hosts[{i}]"
        try:
            host = ascii_host(raw)
        except ValueError:
            host = ""
        if not is_bare_host(host):
            raise ValidationError(
                f"Not saved: {raw!r} is not a host name or IP literal (no scheme, port, path "
                "or wildcard).",
                reason="invalid_host",
                field=field,
            )
        if host in out:
            raise ValidationError(
                f"Not saved: {host} is listed twice.", reason="duplicate_host", field=field
            )
        if hosts.egress_check(host, component="unfurl"):
            raise ValidationError(
                f"Not saved: {host} is not on this deployment's outbound host allowlist; an "
                "operator adds it to outbound_hosts_allowlist first.",
                reason="host_not_allowlisted",
                field=field,
            )
        out.append(host)
    return tuple(out)


def _check_limits(sent: UnfurlInput) -> None:
    """A limit above its setting is refused, naming the setting."""
    limits = _limits()
    for name, setting in _LIMIT_SETTINGS.items():
        value, most = getattr(sent, name), getattr(limits, name)
        if value is not None and value > most:
            raise BadConfigError(
                f"Not saved: unfurl.{name} is at most {most} on this deployment "
                f"(knowledge_unfurl_{setting}).",
                reason="out_of_range",
                field=f"unfurl.{name}",
            )


def _check_key_patterns(sent: Sequence[str]) -> None:
    """A key pattern RE2 refuses is refused, naming its place."""
    for i, pattern in enumerate(sent):
        try:
            unfurl_app.compile_key_pattern(pattern)
        except ValidationError as e:
            raise ValidationError(
                f"Not saved: unfurl.key_patterns[{i}]: {e.message}",
                **{**e.extra, "field": f"unfurl.key_patterns[{i}]"},
            ) from None


def stored_value(sent: UnfurlInput) -> str:
    """The `unfurl_json` an update stores for `sent`: '' for no host. ValidationError or
    BadConfigError for a host, a limit or a key pattern this deployment refuses."""
    listed = _hosts(sent.hosts)
    _check_limits(sent)
    _check_key_patterns(sent.key_patterns)
    if not listed:
        return ""
    return unfurl.StoredUnfurl(
        hosts=listed,
        per_item=sent.per_item,
        timeout_s=sent.timeout_s,
        max_chars=sent.max_chars,
        key_patterns=tuple(sent.key_patterns),
    ).json()


async def update(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput
) -> KnowledgeSourceUpdateOutput:
    """Store the unfurl option an update sends, whole, sent with no other change (422
    `unfurl_alone`), for a namespace administrator, on a source that takes one (422
    `not_governable`), once every live replica writes controls and runs UNFURL_MIGRATION
    (503 `rollout_incomplete`). Written into the source's controls under the sources lease,
    its other controls carried; a value the source already holds writes nothing, and
    controls this build cannot read refuse the change (`stored_for_change`)."""
    from server.knowledge.app import source_controls, sources  # they import this module

    assert input.unfurl is not None  # the caller's branch
    domain.changed_alone(input, {"unfurl"}, reason="unfurl_alone")
    await sources.require_source_admin(src.org, src.namespace)
    if not domain.takes_unfurl(src):
        raise unfurl.not_unfurlable(src.name)
    await source_controls.require_controls_fleet()
    await _require_unfurl_fleet()
    value = stored_value(input.unfurl)
    async with sources.sources_lease(src.org, src.namespace):
        fresh = await sources.fresh_under_lease(src, "knowledge.source.update")
        stored = await source_controls.stored_for_change(fresh, "its unfurl option is unchanged")
        if stored.controls.unfurl_json != value:
            await source_controls.write_controls(
                fresh,
                dataclasses.replace(stored.controls, unfurl_json=value),
                actor=writer_actor(),
                raw_scope=stored.raw_scope,
            )
    return KnowledgeSourceUpdateOutput(
        name=fresh.name, **await sources.card_update_registration(fresh)
    )


def _limits() -> UnfurlLimitsView:
    return UnfurlLimitsView(
        per_item=settings.knowledge_unfurl_links_per_item_max,
        timeout_s=settings.knowledge_unfurl_timeout_s,
        max_chars=settings.knowledge_unfurl_max_chars,
    )


def _unreadable_view() -> UnfurlView:
    """The view of an option this build cannot read: nothing is unfurled."""
    limits = _limits()
    return UnfurlView(
        hosts=[],
        per_item=0,
        timeout_s=limits.timeout_s,
        max_chars=limits.max_chars,
        key_pattern_count=0,
        limits=limits,
        readable=False,
        active=False,
    )


def view_of(raw: str, *, admin: bool) -> UnfurlView | None:
    """The view of the stored option `raw`: None for none; the unreadable view for a value
    this build cannot read; else the hosts with each limit as in force, `active` false
    while what a write applies of it is nothing (`unfurl_app.in_force`: a per-item limit
    of 0 in force). `stored` is the option as stored, for a namespace `admin` alone: the
    key patterns are the admin's."""
    if not raw:
        return None
    st = unfurl.stored_of(raw)
    if st is None:
        return _unreadable_view()
    limits = _limits()
    cfg = unfurl_app.in_force(st)
    return UnfurlView(
        hosts=list(st.hosts),
        per_item=cfg.per_item if cfg is not None else 0,
        timeout_s=unfurl.limit_in_force(st.timeout_s, limits.timeout_s),
        max_chars=unfurl.limit_in_force(st.max_chars, limits.max_chars),
        key_pattern_count=len(st.key_patterns),
        limits=limits,
        active=cfg is not None,
        stored=UnfurlStoredView(
            hosts=list(st.hosts),
            per_item=st.per_item,
            timeout_s=st.timeout_s,
            max_chars=st.max_chars,
            key_patterns=list(st.key_patterns),
        )
        if admin
        else None,
    )


async def view(
    src: KnowledgeSource,
    admin: Callable[[], Awaitable[bool]],
    governed: GovernanceView | None = None,
) -> UnfurlView | None:
    """The source's unfurl view for a read, made only for a source that takes the option:
    None when it takes none or stores none, the unreadable view when its controls cannot
    be read. `governed`: the source's governance view, whose controls read holds the
    option (a served source's); without one (an assigned source's) the controls are read
    here once. `admin` is asked only for a stored option."""
    from server.knowledge.app import source_controls  # it imports the sources module

    if not domain.takes_unfurl(src):
        return None
    if governed is not None:
        if governed.controls_unreadable:
            return _unreadable_view()
        raw = governed.unfurl_json
    else:
        try:
            raw = (await source_controls.stored_controls(src)).controls.unfurl_json
        except ControlsUnreadable:
            return _unreadable_view()
    if not raw:
        return None
    return view_of(raw, admin=await admin())
