"""Why a person can or cannot read one item, as the closed reason codes
`knowledge.access.explain` answers: never a title, a text, a name or a count. Pure: the
handler reads the evidence and `list_reasons` judges a mirrored copy's list with the
rules a read admits it by (`access_list.allows`) and search and listing show it by
(`access_list.discoverable`); `presenter_code` says why the person's own presenter row
admits no observed copy; and `admission_codes` why a bot's read under a group audience
admits a copy or not, never naming the member or person a list leaves out."""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial
from typing import Literal, get_args

from server.core.principals import AGENT, EVERYONE, GROUP, SERVICE_ACCOUNT
from server.knowledge.domain.access_list import AccessList, allows, discoverable
from server.knowledge.domain.audience_admission import BindingCode
from server.knowledge.domain.observed import FirstListingState, PresenterState, joined

# Each code once, in the order an answer lists them.
AccessCode = Literal[
    # No such item in the namespace, or one the caller may not explain.
    "item_not_found",
    # A grant gives the person viewer on the namespace (on a shared collection a group's or
    # everyone's counts too, there or above), or the namespace is their personal one.
    "namespace_grant",
    # No grant, but the person is an org admin: viewer on a namespace that is not
    # restricted, a repository or a shared collection.
    "org_admin",
    # No grant, but the deployment names the person a platform admin: viewer on a namespace
    # that is not restricted, or is a configured repository.
    "platform_admin",
    # Neither a grant nor an admin role gives the person viewer on the namespace.
    "no_namespace_grant",
    # A bot, an agent or a group: an access list admits people, so only `anyone` admits it.
    "not_a_person",
    # The address ties to more than one account, so nothing is judged for it.
    "identity_ambiguous",
    # The person has no verified email: email, domain and group entries cannot match.
    "no_verified_email",
    # Reads leave the item out: a copy of a source assigned to a worker whose connection
    # nobody verified within the bound, or whose copies a switch to mirrored access left in
    # the namespace, a document of a source set to withhold whose deletion clock is past
    # its bound, a copy or a document of a source read collection-wide past the deadline of
    # an acknowledgement or an `upstream_rights` declaration it lacks, any mirrored copy
    # while sign-in is off, or a connected or crawl source's copy while mirrored sources
    # are off. Nobody reads it, whatever its list says.
    "copy_withheld",
    # The copy has no current access list: nobody reads it.
    "list_unread",
    # The copy's list, or its source's listing, is older than the source's bound.
    "list_stale",
    # An observed copy: the person does not present to its source (they never presented,
    # or stopped, or the source stopped listing them).
    "not_presenting",
    # An observed copy: the person presented, and their first complete listing has not
    # ended yet, or waits for the source's listing budget.
    "listing_in_progress",
    # An observed copy: the person's last complete listing ended past the source's bound,
    # or their listing failed with none complete within it.
    "listing_stale",
    # An observed source stores no copy of the item: the person's current listing alone
    # holds it, and they did not opt in to storing what only they can open.
    "single_presenter_not_opted_in",
    # The list admits anyone.
    "anyone",
    # The person owns the copy.
    "listed_owner",
    # A verified email of the person is on the list.
    "listed_email",
    # The person's verified domain is on the list.
    "listed_domain",
    # The person is in a listed group, its membership read within the bound.
    "listed_group",
    # A listed group holds the person, but its membership was read past the bound.
    "membership_stale",
    # A listed group holds the person, but they are in more of the source's groups than
    # the deployment's per-reader bound, so only an entry that names them admits them.
    "group_cap_exceeded",
    # A listed group holds the person, but the source's count of the readers past that
    # bound is not known for them (before its first count, after a count that failed, or
    # with more readers past it than the count names), so only an entry that names them
    # admits them.
    "group_cap_unknown",
    # No entry of the list names the person, or the copy is a worker's for its owner alone.
    "not_listed",
    # The list admits the person, but search and listing leave the copy out for them: an
    # org-wide or link-shared copy, of a source that does not set `discover_org_wide`, whose
    # owner, email and group entries do not name them. A fetch by its address serves it.
    "not_discoverable",
    # The codes below explain a bot's read under a group audience. No grant gives the
    # group viewer on the namespace, there or above, so a read under it is cut from the
    # namespace whatever the bot's own grant.
    "audience_no_namespace_grant",
    # No binding of the copy's source names the bot and that group.
    "audience_unbound",
    # The group resolves to more members than a binding admits
    # (`knowledge_audience_admission_max_members`).
    "audience_too_large",
    # The group resolves to fewer members than a binding admits
    # (`knowledge_audience_admission_min_members`).
    "audience_too_small",
    # The group's membership was not read within the source's bound.
    "audience_stale",
    # A binding's conversation has no member list synced within the bound that identifies
    # every member, and the binding is not host-enforced.
    "conversation_unverified",
    # A binding's conversation's synced member list holds someone outside the group.
    "conversation_member_outside_group",
    # A binding's accountable person is not an active person of the org.
    "accountable_person_inactive",
    # The copy's list leaves out a member of the group, or on an observed source a member
    # does not present it with a fresh listing. The member is not named.
    "audience_member_not_listed",
    # The copy's list leaves out a binding's accountable person, or on an observed source
    # they do not present it with a fresh listing.
    "accountable_person_not_listed",
]
ACCESS_CODES: tuple[AccessCode, ...] = get_args(AccessCode)


def is_person(principal: str) -> bool:
    """Whether a list entry can name `principal`: not a service account, an agent, a
    group or everyone."""
    lowered = principal.lower()
    return lowered not in ("", "*", EVERYONE) and not lowered.startswith(
        (SERVICE_ACCOUNT, AGENT, GROUP)
    )


def list_reasons(
    access: AccessList,
    *,
    fresh: bool,
    subject: str,
    canonical_owner: str = "",
    emails: frozenset[str] = frozenset(),
    domains: frozenset[str] = frozenset(),
    groups: frozenset[str] = frozenset(),
    stale_groups: frozenset[str] = frozenset(),
    capped: bool = False,
    uncounted: bool = False,
    opted_in: bool = False,
    classified: bool = False,
) -> tuple[bool, list[AccessCode]]:
    """Whether a mirrored copy's `access` admits the person `subject`, and the codes that
    say why, in `ACCESS_CODES` order. `fresh`: the copy's evidence (its own list's read
    time, or its source's listing) is within its source's bound. `groups` are the listed
    groups whose membership, read within the bound, holds one of the person's verified
    `emails`; `stale_groups` those read past it. `capped`: the copy's source holds the
    person past its per-reader group bound; `uncounted`: its count of the readers past
    that bound is not known for the person. Either way no group admits them. An empty
    `subject` is no person, whom only `anyone` admits. Admission is `allows` on the same
    inputs, as a read judges it. `opted_in`: the copy's source sets `discover_org_wide`;
    `classified`: its writer classes its lists. With them, an admitted copy that search
    and listing leave out (`access_list.discoverable`) adds `not_discoverable`."""
    if access.unread:
        return False, ["list_unread"]
    if not fresh:
        return False, ["list_stale"]
    held = capped or uncounted
    admits = partial(
        allows,
        subject=subject,
        emails=emails,
        domains=domains,
        groups=frozenset() if held else groups,
        canonical_owner=canonical_owner,
    )
    reads = admits(access)
    hidden = reads and not discoverable(
        access, opted_in=opted_in, classified=classified, admits=admits
    )
    person = bool(subject)
    in_listed = person and not (groups | stale_groups).isdisjoint(access.groups)
    hits: tuple[tuple[AccessCode, bool], ...] = (
        ("no_verified_email", person and not emails),
        ("anyone", access.anyone),
        (
            "listed_owner",
            person
            and bool(access.owner and canonical_owner)
            and canonical_owner.lower() == subject.lower(),
        ),
        ("listed_email", person and not emails.isdisjoint(access.emails)),
        ("listed_domain", person and not domains.isdisjoint(access.domains)),
        ("listed_group", person and not held and not groups.isdisjoint(access.groups)),
        ("membership_stale", person and not held and not stale_groups.isdisjoint(access.groups)),
        ("group_cap_exceeded", in_listed and capped),
        ("group_cap_unknown", in_listed and uncounted),
        ("not_listed", not reads),
        ("not_discoverable", hidden),
    )
    return reads, [code for code, hit in hits if hit]


def presenter_code(
    state: str | None, first_listing_state: str, complete: bool, fresh: bool
) -> AccessCode | None:
    """Why the person's own presenter row on an observed source admits none of its copies,
    from the row's `state` (None: they never presented), its `first_listing_state`,
    whether it holds a `complete` listing and whether that listing is `fresh` as a read
    judges it (`observed.fresh`); None when it admits, and the copy's presenter set
    decides."""
    if state is None or not joined(state):
        return "not_presenting"
    if fresh:
        return None
    if state == PresenterState.WAITING or (
        not complete and first_listing_state != FirstListingState.FAILED
    ):
        return "listing_in_progress"
    return "listing_stale"


def admission_codes(
    binding: BindingCode | None,
    *,
    members_admitted: bool,
    accountable_admitted: bool,
) -> tuple[bool, list[AccessCode]]:
    """Whether a bot's read under a group audience admits a copy whose list is current,
    and the codes that say why not: the `binding` code when the bindings of its source
    admit none, else a member of the group the list leaves out and an accountable person
    it leaves out. No code names whom."""
    if binding is not None:
        return False, [binding]
    hits: Iterable[tuple[AccessCode, bool]] = (
        ("audience_member_not_listed", not members_admitted),
        ("accountable_person_not_listed", not accountable_admitted),
    )
    codes: list[AccessCode] = [code for code, hit in hits if hit]
    return not codes, codes


__all__ = [
    "ACCESS_CODES",
    "AccessCode",
    "admission_codes",
    "is_person",
    "list_reasons",
    "presenter_code",
]
