"""The label rules as a table (`server.memory.domain.labels.compute`): what a write read
or declared and what holds for its target, to the label it gets, the namespaces the
removal rules drop, or its refusal. `test_labels_compute.py` runs every row of `CASES`,
and `test_labels_writer_rules.py` every row of `WRITER_RULE_CASES`: delegated, token-run,
person, person-audience and declared-complete writes. `test_label_lapse.py` runs every
row of `LAPSE_CASES`: each grant or setting change that lapses a removal, or does not.

The world: the default target `c`, restricted namespaces `r1` and `r2`, `e00` to `e09`,
which some cases grant to everyone in the org, `k` used as a default label, a collection
`p` granted to the public, the org-readable code namespace `code-a`, and an access
mirror."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from server.core.label_scope import GrantChange, LapseReason, Primitives, Removal
from server.memory.domain.labels import (
    Evidence,
    LabelSet,
    Refusal,
    TargetFacts,
    WriterKind,
    WriterRule,
)

MIRROR = "acl-0123456789abcdef01234567"
PERSONAL = "col-me-ana"


@dataclass(frozen=True)
class Case:
    id: str
    evidence: Evidence
    target: TargetFacts
    expect: LabelSet | Refusal
    rule: WriterRule = "bot"
    kind: WriterKind = "registered_bot"
    max: int = 16
    family: str = "sa:x"


def target(namespace: str = "c", **facts: Any) -> TargetFacts:
    return TargetFacts(namespace=namespace, **facts)


def read(*names: str) -> Evidence:
    """A bot run that recorded each of `names` at incarnation 0."""
    return Evidence(run=tuple(f"{n}#0" for n in names), run_recorded=True)


def label(*entries: str, removed: tuple[str, ...] = (), **kw: Any) -> LabelSet:
    return LabelSet(entries, removed, kw.pop("rule", "bot"), kw.pop("kind", "registered_bot"), **kw)


EVERYONE = {f"e{i:02}": "everyone" for i in range(10)}
RESTRICTED = tuple(f"r{i:02}" for i in range(20))

CASES: list[Case] = [
    Case("bot_reads_r1_into_c", read("r1"), target(), label("r1#0")),
    Case("bot_reads_r1_into_r1", read("r1"), target("r1"), label()),
    Case(
        "twenty_read_ten_everyone_private_target",
        read(*EVERYONE, *RESTRICTED[:10]),
        target("t", granted_everyone=EVERYONE),
        label(
            *(f"{n}#0" for n in RESTRICTED[:10]),
            removed=tuple(f"{n}#0:everyone" for n in EVERYONE),
        ),
    ),
    Case(
        "twenty_restricted",
        read(*RESTRICTED),
        target(),
        Refusal("label_too_wide", RESTRICTED, cause="width"),
    ),
    Case(
        "everyone_into_public_target",
        read("e00"),
        target(public_reachable=True, granted_everyone={"e00": "everyone"}),
        label("e00#0"),
    ),
    Case(
        "public_input_anywhere",
        read("p"),
        target(granted_public=frozenset({"p"})),
        label(removed=("p#0:public",)),
    ),
    Case(
        "org_readable_code_into_public_collection",
        read("code-a"),
        target(public_reachable=True, granted_everyone={"code-a": "org_readable"}),
        label("code-a#0"),
    ),
    Case(
        "org_readable_code_into_group_target",
        read("code-a"),
        target(granted_everyone={"code-a": "org_readable"}),
        label(removed=("code-a#0:org_readable",)),
    ),
    Case(
        "default_label_input",
        read("k", "r1"),
        target(default_label=frozenset({"k"})),
        label("r1#0", removed=("k#0:default_label",)),
    ),
    Case(
        "mirror_read",
        read(MIRROR, "r1"),
        target(mirrors=frozenset({MIRROR})),
        Refusal("derived_from_mirror", (MIRROR,)),
    ),
    Case(
        "person_twenty_repos",
        read(*RESTRICTED),
        target(),
        label(rule="person", kind="person"),
        rule="person",
        kind="person",
    ),
    Case(
        "person_personal_collection_cited",
        Evidence(derived_from=(f"{PERSONAL}#0",), derived_from_given=True),
        target(personal_collection=PERSONAL),
        label(rule="person", kind="person"),
        rule="person",
        kind="person",
    ),
    Case(
        "person_cites_restricted_item",
        Evidence(derived_from=("r1#0",), derived_from_given=True),
        target(personal_collection=PERSONAL),
        label("r1#0", rule="person", kind="person"),
        rule="person",
        kind="person",
    ),
    Case("bot_zero_read_no_declaration", Evidence(), target(), Refusal("derivation_required")),
    Case(
        "bot_labels_empty_after_r1",
        Evidence(run=("r1#0", "c#0"), run_recorded=True, labels_given=True),
        target(),
        Refusal("derivation_required", ("r1",)),
    ),
    Case(
        "bot_labels_empty_after_reading_the_target",
        Evidence(run=("c#0",), run_recorded=True, labels_given=True),
        target(),
        label(declaration="external"),
    ),
    Case(
        "bot_labels_target_zero_read",
        Evidence(declared=("c#0",), labels_given=True),
        target(),
        label(declaration="external"),
    ),
    Case(
        "bot_labels_r1_zero_read",
        Evidence(declared=("r1#0",), labels_given=True),
        target(),
        label("r1#0"),
    ),
    Case(
        "bot_cited_own_zero_read_run",
        Evidence(cited=True),
        target(),
        label(declaration="external"),
    ),
    Case(
        "bot_derived_from_target_only",
        Evidence(derived_from=("c#0",), derived_from_given=True),
        target(),
        label(declaration="external"),
    ),
    Case(
        "token_fallback_when_run_empty",
        Evidence(token_run=("r1#0",), token_recorded=True),
        target(),
        label("r1#0"),
    ),
    Case(
        "run_recorded_ignores_token",
        Evidence(run=("r1#0",), run_recorded=True, token_run=("r2#0",), token_recorded=True),
        target(),
        label("r1#0", token_run_excluded=("r2",)),
    ),
    Case(
        "width_counts_after_removals_at_the_limit",
        read(*RESTRICTED[:16], *list(EVERYONE)[:4]),
        target(granted_everyone=EVERYONE),
        label(
            *(f"{n}#0" for n in RESTRICTED[:16]),
            removed=tuple(f"{n}#0:everyone" for n in list(EVERYONE)[:4]),
        ),
    ),
    Case(
        "width_counts_after_removals_one_past",
        read(*RESTRICTED[:17], *list(EVERYONE)[:4]),
        target(granted_everyone=EVERYONE),
        Refusal("label_too_wide", RESTRICTED[:17], cause="width"),
    ),
    Case(
        "width_counts_a_namespace_once_whatever_its_incarnations",
        Evidence(run=("r1#0", "r1#2"), run_recorded=True),
        target(),
        label("r1#0", "r1#2"),
        max=1,
    ),
    Case(
        "width_refusal_names_each_namespace_once",
        Evidence(run=("r1#0", "r1#2", "r2#0"), run_recorded=True),
        target(),
        Refusal("label_too_wide", ("r1", "r2"), cause="width"),
        max=1,
    ),
    Case(
        "bot_declares_unread_everyone_collection",
        Evidence(declared=("e00#0",), labels_given=True, unread=("e00#0",)),
        target(granted_everyone=EVERYONE, default_label=frozenset({"e00"})),
        label("e00#0"),
    ),
    Case(
        "bot_declares_unread_target",
        Evidence(declared=("c#0",), labels_given=True, unread=("c#0",)),
        target(),
        label(declaration="external"),
    ),
]


def person(*entries: str, **kw: Any) -> LabelSet:
    """A person's label of `entries`."""
    return label(*entries, rule=kw.pop("rule", "person"), kind=kw.pop("kind", "person"), **kw)


WRITER_RULE_CASES: list[Case] = [
    Case("delegated_write_after_r1", read("r1"), target(), label("r1#0")),
    Case("delegated_no_run_no_decl", Evidence(), target(), Refusal("derivation_required")),
    Case(
        "public_client_after_r1",
        read("r1"),
        target(),
        person(kind="public_client"),
        rule="person",
        kind="public_client",
    ),
    Case(
        "public_client_cites_own_run",
        Evidence(cited_run=("r1#0",), cited=True),
        target(),
        person("r1#0", kind="public_client"),
        rule="person",
        kind="public_client",
    ),
    Case(
        "run_y_reads_c_token_read_r1",
        Evidence(run=("c#0",), run_recorded=True, token_run=("r1#0",), token_recorded=True),
        target(),
        label(token_run_excluded=("r1",)),
    ),
    Case(
        "no_run_after_r1",
        Evidence(token_run=("r1#0",), token_recorded=True),
        target(),
        label("r1#0"),
    ),
    Case(
        "fresh_run_after_r1",
        Evidence(run_present=True, token_run=("r1#0",), token_recorded=True),
        target(),
        label("r1#0"),
    ),
    Case(
        "group_audience_adds_no_person",
        Evidence(token_run=("c#0",), token_recorded=True, request_audience="group:e"),
        target(),
        label(),
    ),
    Case("person_default", read("r1"), target(), person(), rule="person", kind="person"),
    Case(
        "person_label_person_writes",
        Evidence(run=(f"{PERSONAL}#0", "r1#0"), run_recorded=True, run_present=True),
        target(personal_collection=PERSONAL, label_person_writes=True),
        person("r1#0"),
        rule="person",
        kind="person",
    ),
    Case(
        "person_lpw_incomplete",
        Evidence(run=("r1#0",), run_recorded=True, run_present=True, run_incomplete=True),
        target(label_person_writes=True),
        Refusal("derivation_pending"),
        rule="person",
        kind="person",
    ),
    Case(
        "person_incomplete_run_without_lpw",
        Evidence(run_present=True, run_incomplete=True),
        target(),
        person(),
        rule="person",
        kind="person",
    ),
    Case(
        "personal_agent_lpw_no_run",
        Evidence(),
        target(label_person_writes=True),
        Refusal("derivation_required", setting="label_person_writes"),
        rule="person",
        kind="personal_agent",
    ),
    Case(
        "personal_agent_lpw_with_labels",
        Evidence(declared=("r1#0",), labels_given=True),
        target(label_person_writes=True),
        person("r1#0", kind="personal_agent"),
        rule="person",
        kind="personal_agent",
    ),
    Case(
        "personal_agent_lpw_with_run",
        Evidence(run=("r1#0",), run_recorded=True, run_present=True),
        target(label_person_writes=True),
        person("r1#0", kind="personal_agent"),
        rule="person",
        kind="personal_agent",
    ),
    Case(
        "complete_k_after_mirror",
        Evidence(
            run=(f"{MIRROR}#0", "k#0"),
            run_recorded=True,
            derived_from=("k#0",),
            derived_from_given=True,
            complete=True,
        ),
        target(mirrors=frozenset({MIRROR})),
        label("k#0", declaration="complete", excluded_reads=(MIRROR,)),
    ),
    Case(
        "complete_excluded_skips_removed",
        Evidence(
            run=("c#0", "e00#0", "r1#0"),
            run_recorded=True,
            labels_given=True,
            complete=True,
        ),
        target(granted_everyone={"e00": "everyone"}),
        label(declaration="complete", excluded_reads=("r1",)),
    ),
    Case(
        "complete_without_items",
        Evidence(run=("k#0",), run_recorded=True, complete=True),
        target(),
        Refusal("derivation_required"),
    ),
    Case(
        "complete_under_person_audience",
        Evidence(
            run=("r1#0",),
            run_recorded=True,
            run_audiences=("user:p1",),
            declared=("r1#0",),
            labels_given=True,
            request_audience="user:p1",
            complete=True,
        ),
        target(),
        label("r1#0", declaration="complete"),
    ),
    Case(
        "person_audience_read",
        Evidence(run=("c#0",), run_recorded=True, run_audiences=("", "user:p1")),
        target(),
        label("user:p1/sa:x"),
    ),
    Case(
        "person_audience_write",
        Evidence(token_run=("c#0",), token_recorded=True, request_audience="user:P1"),
        target(),
        label("user:p1/sa:x"),
    ),
    Case(
        "person_audience_labels_empty",
        Evidence(labels_given=True, request_audience="user:p1"),
        target(),
        label("user:p1/sa:x"),
    ),
    Case(
        "companion_cites_person_audience_run",
        Evidence(cited_run=("c#0",), cited=True, cited_audiences=("user:p1",)),
        target(),
        label("user:p1"),
        family="sa:y",
    ),
    Case(
        "item_of_another_bots_person_entry",
        Evidence(derived_from=("user:p1/sa:y",), derived_from_given=True),
        target(),
        label("user:p1"),
    ),
    Case(
        # An older build appends `#0` to a person entry it labels a write with from a run
        # this build recorded: the entry is still the person's, in its form.
        "item_of_an_older_builds_person_entries",
        Evidence(derived_from=("r1#0", "user:p1/sa:x#0", "user:P1#0"), derived_from_given=True),
        target(),
        label("r1#0", "user:p1", "user:p1/sa:x"),
    ),
    Case(
        "declared_person_entries_lower_cased",
        Evidence(declared=("user:P1", "user:P1/sa:x"), labels_given=True),
        target(),
        label("user:p1", "user:p1/sa:x"),
    ),
    Case(
        "two_persons",
        Evidence(run=("c#0",), run_recorded=True, run_audiences=("user:p1", "user:p2")),
        target(),
        Refusal("label_too_wide", ("user:p1/sa:x", "user:p2/sa:x"), cause="persons"),
    ),
    Case(
        "person_entry_counts_toward_width",
        Evidence(
            run=tuple(f"{n}#0" for n in RESTRICTED[:16]),
            run_recorded=True,
            run_audiences=("user:p1",),
        ),
        target(),
        Refusal("label_too_wide", (*RESTRICTED[:16], "user:p1/sa:x"), cause="width"),
    ),
    Case(
        "token_excluded_skips_removed",
        Evidence(
            run=("r1#0",), run_recorded=True, token_run=("e00#0", "r2#0"), token_recorded=True
        ),
        target("t", granted_everyone={"e00": "everyone"}),
        label("r1#0", token_run_excluded=("r2",)),
    ),
]


# --- Lapse cases (`label_scope.lapsed` over `grant_facts`, `with_change`, `lapse_reason`) --
#
# The world: target `t` with default label `k`; collection `n` granted to everyone; `p`
# granted to everyone with the child `n2`, which holds no grant of its own, and the child
# `n3`, which holds its own; collection `c` granted to the public; the org-readable code
# namespace `code-a`, whose audience grants name the public; and the working namespace
# `w`, whose default label is `x`.
LAPSE_WORLD = Primitives(
    everyone_direct=frozenset({"n", "p", "n3"}),
    public_direct=frozenset({"c"}),
    parent={"n2": "p", "n3": "p", "p": ""},
    code=frozenset({"code-a"}),
    org_readable=frozenset({"code-a"}),
    audience_public=frozenset({"code-a"}),
    default_label={"t": ("k",), "w": ("x",)},
    working_for=frozenset({"w"}),
)


@dataclass(frozen=True)
class LapseCase:
    """`entry` holds under `world`; after `change` it lapses (`lapses`) for `reason`."""

    id: str
    entry: Removal
    change: GrantChange | None
    lapses: bool
    reason: LapseReason | None = None
    world: Primitives = LAPSE_WORLD


LAPSE_CASES: list[LapseCase] = [
    LapseCase(
        "revoke_everyone",
        Removal("t", "n", 0, "everyone", est_rows=4),
        GrantChange("revoke", "n", subject="everyone"),
        True,
        "everyone_revoked",
    ),
    LapseCase(
        "revoke_everyone_on_the_parent",
        Removal("t", "n2", 0, "everyone"),
        GrantChange("revoke", "p", subject="everyone"),
        True,
        "everyone_revoked",
    ),
    LapseCase(
        "a_child_with_its_own_grant_keeps_it",
        Removal("t", "n3", 0, "everyone"),
        GrantChange("revoke", "p", subject="everyone"),
        False,
    ),
    LapseCase(
        "detach_from_the_parent",
        Removal("t", "n2", 0, "everyone"),
        GrantChange("move", "n2", parent=""),
        True,
        "everyone_revoked",
    ),
    LapseCase(
        "move_under_a_parent_without_the_grant",
        Removal("t", "n2", 0, "everyone"),
        GrantChange("move", "n2", parent="q"),
        True,
        "everyone_revoked",
    ),
    LapseCase(
        "move_under_another_granted_parent",
        Removal("t", "n2", 0, "everyone"),
        GrantChange("move", "n2", parent="n"),
        False,
    ),
    LapseCase(
        "revoke_public",
        Removal("t", "c", 0, "public"),
        GrantChange("revoke", "c", subject="public"),
        True,
        "public_revoked",
    ),
    LapseCase(
        "drop_public_from_the_audience_grants",
        Removal("t", "code-a", 0, "public"),
        GrantChange("audience", "code-a", audience_public=False),
        True,
        "audience_public_dropped",
    ),
    LapseCase(
        "clear_org_readable",
        Removal("t", "code-a", 0, "org_readable"),
        GrantChange("org_readable", "code-a", org_readable=False),
        True,
        "org_readable_cleared",
    ),
    LapseCase(
        "grant_public_on_the_target",
        Removal("t", "n", 0, "everyone"),
        GrantChange("grant", "t", subject="public"),
        True,
        "target_public",
    ),
    LapseCase(
        "a_working_namespace_whose_default_label_becomes_public",
        Removal("w", "n", 0, "everyone"),
        GrantChange("grant", "x", subject="public"),
        True,
        "target_public",
    ),
    LapseCase(
        "a_namespace_made_a_working_one_whose_default_label_is_public",
        Removal("t", "n", 0, "everyone"),
        GrantChange("default_label", "t", default_label=("c",), working_for=True),
        True,
        "target_public",
    ),
    LapseCase(
        "a_default_label_change_that_keeps_working_for_as_it_is",
        Removal("t", "n", 0, "everyone"),
        GrantChange("default_label", "t", default_label=("c",)),
        False,
    ),
    LapseCase(
        "narrow_the_default_label",
        Removal("t", "k", 0, "default_label"),
        GrantChange("default_label", "t", default_label=()),
        True,
        "default_label_narrowed",
    ),
    LapseCase(
        "widen_the_default_label",
        Removal("t", "k", 0, "default_label"),
        GrantChange("default_label", "t", default_label=("k", "m")),
        False,
    ),
    LapseCase(
        "a_grant_of_everyone_lapses_nothing",
        Removal("t", "n", 0, "everyone"),
        GrantChange("grant", "q", subject="everyone"),
        False,
    ),
    LapseCase(
        "a_cleared_entry_still_lapses",
        Removal("t", "n", 0, "everyone", cleared=True),
        GrantChange("revoke", "n", subject="everyone"),
        True,
        "everyone_revoked",
    ),
    LapseCase(
        "an_erased_incarnation",
        Removal("t", "n", 0, "everyone"),
        None,
        True,
        "namespace_erased",
        world=replace(LAPSE_WORLD, incarnations={"n": 1}),
    ),
]
