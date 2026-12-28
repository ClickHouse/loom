"""Under a named audience a label the namespace's grants decide reads as that audience, as
the request spelled it, for a namespace of the request's org the audience reads alone;
every other label stays refusable, another org's `internal` reads `members`, a row kept
for one user reads `personal`, and a failed lookup still labels `unknown`."""

from __future__ import annotations

from collections.abc import Iterable

import pytest

from server.auth import audience_label as al
from server.auth import namespace_labels, reach
from server.auth.directory import ClassificationUnavailable
from server.auth.reach import Audience, parse_audience
from server.core.ifc import UNKNOWN
from server.core.principals import PERSONAL_PREFIX

ORG, OTHER_ORG = "acme", "acme-qa"
PERSONAL = PERSONAL_PREFIX + "ana"
# A person audience sent as an address, which the gate resolves to the login handle `p`.
ADDRESSED = Audience("user", name="p", sent="user:p@example.com")
AUDIENCES = {
    "self": reach.SELF,
    "public": parse_audience("public"),
    "everyone": parse_audience("everyone"),
    "group:eng": parse_audience("Group:Eng"),
    "user:p": parse_audience("user:p"),
    "user:p@example.com": ADDRESSED,
}
# The label each base label reads as under each audience.
REFINED = {
    "self": {},
    "public": dict.fromkeys(["members", "labelled", "restricted:x"], "public"),
    "everyone": dict.fromkeys(["members", "labelled", "restricted:x"], "internal"),
    "group:eng": dict.fromkeys(["members", "labelled", "restricted:x"], "group:eng"),
    "user:p": dict.fromkeys(["members", "labelled", "restricted:x"], "user:p"),
    "user:p@example.com": dict.fromkeys(
        ["members", "labelled", "restricted:x"], "user:p@example.com"
    ),
}
BASE_LABELS = [
    "members",
    "labelled",
    "restricted:x",
    "public",
    "internal",
    "unknown",
    "personal",
    "item_access",
]


@pytest.mark.parametrize("audience", list(AUDIENCES))
@pytest.mark.parametrize("label", BASE_LABELS)
def test_refine_reads_only_a_grant_decided_label_as_the_audience(label: str, audience: str) -> None:
    """Fails when a label that says the item is the asker's own, read through its own
    access list or unread becomes the audience: one that arrives under an audience is a
    narrowing that failed upstream and must stay refusable."""
    assert al.refine(label, AUDIENCES[audience]) == REFINED[audience].get(label, label)


@pytest.mark.parametrize("audience", ["group:eng", "user:p", "user:p@example.com"])
def test_a_named_audience_is_labelled_as_the_request_spelled_it(audience: str) -> None:
    """Fails when the label names the resolved login handle (`wire`), which no answer
    carries, so a client comparing it with the audience it sent would refuse every row."""
    target = AUDIENCES[audience]
    assert al.audience_target(target) == target.echo()
    assert al.audience_target(ADDRESSED) != ADDRESSED.wire()


def test_the_caller_alone_names_no_target() -> None:
    assert al.audience_target(reach.SELF) is None
    assert al.audience_target(AUDIENCES["everyone"]) == "internal"
    assert al.audience_target(AUDIENCES["public"]) == "public"


def test_a_row_kept_for_one_user_reads_personal() -> None:
    assert al.row_label("group:eng", "alice") == "personal"
    assert al.row_label("internal", "-") == "internal"
    assert al.row_label("internal", "") == "internal"


class _Settings:
    """Stub reach settings: the public reads `open`, everyone `all-hands`; the rest is
    members-only. A named audience reads `reads` in every org, and `asked` counts each
    read of it."""

    reads: frozenset[str] = frozenset({"team", "vault", "all-hands"})
    asked: int = 0

    async def restricted_set(self, org: str) -> frozenset[str]:
        return frozenset({"vault"})

    def config_classification(self, org: str, namespace: str) -> str:
        return "standard"

    async def audience_reads(
        self, org: str, namespaces: Iterable[str], audience: Audience
    ) -> frozenset[str]:
        read = {"public": {"open"}, "everyone": {"all-hands", "open"}}.get(audience.kind, set())
        return frozenset(namespaces) & read

    async def hidden_names(self, org: str) -> list[str]:
        return []

    async def audience_namespaces(self, org: str, audience: Audience) -> frozenset[str]:
        self.asked += 1
        return self.reads


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> _Settings:
    stub = _Settings()
    monkeypatch.setattr(al, "directory", lambda: stub)
    monkeypatch.setattr(reach, "audience_reads", stub.audience_reads)
    monkeypatch.setattr(reach, "_namespaces", stub.audience_namespaces)
    monkeypatch.setattr(namespace_labels, "hidden_names", stub.hidden_names)
    return stub


def _bound(audience: Audience) -> reach.Reach:
    return reach.Reach(org=ORG, mode="delegated", bot="svc:bot", person="ana", audience=audience)


async def test_labels_read_under_a_bound_audience_name_it(settings: _Settings) -> None:
    """Fails when a namespace the audience does not read takes the audience's label, which
    the gate never checked for it, or when a shadow whose target the audience reads does
    not: its rows are served only where the audience holds every entry of their label."""
    names = ["team", "vault", "all-hands", "team~derived", "side", "side~derived", PERSONAL]
    with reach.bound(_bound(AUDIENCES["group:eng"])):
        labels = await al.audience_labels(ORG, names)
        await al.audience_labels(ORG, ["team"])
    assert labels == {
        "team": "group:eng",
        "vault": "group:eng",
        "all-hands": "internal",
        "team~derived": "group:eng",
        "side": "members",
        "side~derived": "labelled",
        PERSONAL: "personal",
    }
    assert settings.asked == 1
    assert await al.audience_labels(ORG, ["team", "vault"]) == {
        "team": "members",
        "vault": "restricted:vault",
    }


async def test_a_watch_notes_the_targets_whose_labelled_label_reads_as_the_audience(
    settings: _Settings,
) -> None:
    """Fails when a shadow whose rows read as the audience is not noted, so a caller that
    checks the served labels again takes the audience's label for the rows' label set,
    or when a label left `labelled`, or another label refined, is noted."""
    names = ["team", "vault", "team~derived", "side~derived"]
    with reach.bound(_bound(AUDIENCES["group:eng"])):
        with al.watch_refined_labelled() as outer:
            with al.watch_refined_labelled() as noted:
                labels = await al.audience_labels(ORG, names)
            await al.audience_labels(ORG, ["vault"])
        await al.audience_labels(ORG, names)
    assert (labels["team~derived"], labels["side~derived"]) == ("group:eng", "labelled")
    assert noted == {"team"}
    assert outer == set(), "a watch inside another keeps what is made inside it"


@pytest.mark.parametrize("audience", ["self", "group:eng"])
async def test_another_orgs_labels_are_not_read_as_the_audience(
    settings: _Settings, audience: str
) -> None:
    """Fails when a namespace of another org, such as a tracker a code scope names, reads
    as the request's audience: the audience was resolved in the request's org, and a
    group or person of that name in the other org is another one. Fails too when one all
    of that org's members read reads `internal`, which a client posts to any audience of
    the request's org, with an audience or without one."""
    with reach.bound(_bound(AUDIENCES[audience])):
        labels = await al.audience_labels(OTHER_ORG, ["team", "vault", "all-hands", "open"])
        asked = settings.asked
        own = await al.audience_labels(ORG, ["all-hands"])
    assert labels == {
        "team": "members",
        "vault": "restricted:vault",
        "all-hands": "members",
        "open": "public",
    }
    assert own == {"all-hands": "internal"}
    assert asked == 0


async def test_an_audience_naming_the_person_read_as_reads_no_audience_set(
    settings: _Settings,
) -> None:
    """Fails when an audience that narrows nothing, the person the request reads as, reads
    the audience's namespaces: every namespace served is one that person reads."""
    with reach.bound(_bound(Audience("user", name="ana", sent="user:ana"))):
        labels = await al.audience_labels(ORG, ["team", "side"])
    assert labels == {"team": "user:ana", "side": "user:ana"}
    assert settings.asked == 0


async def test_a_failed_lookup_under_an_audience_stays_unknown(
    settings: _Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(org: str) -> frozenset[str]:
        raise ClassificationUnavailable("unread")

    monkeypatch.setattr(settings, "restricted_set", unread)
    with reach.bound(_bound(AUDIENCES["group:eng"])):
        labels = await al.audience_labels(ORG, ["team", "all-hands"])
    assert labels == {"team": UNKNOWN, "all-hands": UNKNOWN}
