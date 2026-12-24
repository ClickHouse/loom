"""The label rules as a table (`server.memory.domain.labels.compute`): what a write read
or declared and what holds for its target, to the label it gets, the namespaces the
removal rules drop, or its refusal. `test_labels_compute.py` runs every row.

The world: the default target `c`, restricted namespaces `r1` and `r2`, `e00` to `e09`,
which some cases grant to everyone in the org, `k` used as a default label, a collection
`p` granted to the public, the org-readable code namespace `code-a`, and an access
mirror."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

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
        label("r1#0"),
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
