"""The token revocations an absorb carries, leaves behind or refuses on
(`server/cli/absorb_revocations.py`)."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace

import pytest

from server import cli
from server.auth import revocation
from server.cli import absorb_revocations as ar
from server.cli import consolidate_ch as cc
from tests.unit import test_admin_revoke_subject as admin_revoke
from tests.unit.test_admin_revoke_subject import _Store

# This deployment's revocations, which `loom revoke-token` writes through
# `server.auth.revocation`: the admin revocation tests' store.
store = admin_revoke.store

_AT = datetime(2026, 1, 1)
_LATER = datetime(2026, 6, 1)
_OA = revocation.CUTOFF_PREFIX + revocation.ORG_ADMIN_PREFIX
_TOKEN = "0123456789abcdef0123456789abcdef"
_UUID = "0123456789ab4def8123456789abcdef"  # an undashed UUID, version 4


def _row(
    key: str,
    cutoff: datetime | None = None,
    *,
    expires_at: datetime = _LATER,
    revoked_at: datetime = _AT,
    reason: str = "",
    revoked_by: str = "",
    version: int = 1,
) -> ar.Row:
    return ar.Row(key, cutoff, expires_at, revoked_at, reason, revoked_by, version)


@pytest.mark.parametrize(
    ("key", "cutoff", "want"),
    [
        # An end user of an absorbed org, under its own key, a cutoff's and SCIM's.
        ("acme/user:u-1", None, True),
        (revocation.CUTOFF_PREFIX + "acme/user:u-2", _AT, True),
        (revocation.SCIM_PREFIX + "acme/user:u-3", None, True),
        # Another org's, which this deployment may hold under the same name.
        ("globex/user:u-1", None, False),
        # An org admin removal and an org SCIM token's deactivation, by the org they name.
        (_OA + "acme/al@acme.example", _AT, True),
        (_OA + "globex/al@acme.example", _AT, False),
        (revocation.ORG_SCIM_PREFIX + "acme/bob@acme.example", None, True),
        # A subject's revocation in one org, and its cutoff, by the org its key encodes: an
        # org named `acme/eu` is not `acme`.
        (revocation.in_org_key("acme", "ann@acme.example"), None, True),
        (revocation.CUTOFF_PREFIX + revocation.in_org_key("acme", "bob@acme.example"), _AT, True),
        (revocation.in_org_key("globex", "ann@acme.example"), None, False),
        (revocation.in_org_key("acme/eu", "ann@acme.example"), None, False),
        # A carried bot's subject and its agents', in any letter case.
        ("sa:acme-ci", None, True),
        ("sa:acme-ci:agent-1", None, True),
        (revocation.CUTOFF_PREFIX + "sa:ACME-CI", _AT, True),
        # A bot the absorb does not carry, and a token the source minted for a person.
        ("sa:taken-here", None, False),
        ("sa:ann-1a2b3c", None, False),
        # A cutoff naming neither ends only tokens issued before it, and an issuer both
        # deployments trust signs tokens that verify here too.
        (revocation.CUTOFF_PREFIX + "bob@acme.example", _AT, True),
        ("bob@acme.example", _AT, True),
        # A token id of Loom's form revokes nothing else here.
        (_TOKEN, None, True),
        # SCIM's deactivation of a person, which lands in each absorbed org (`carried`).
        (revocation.SCIM_PREFIX + "cy@acme.example", None, True),
        # A person revoked outright by name, and another issuer's token id.
        ("ann@acme.example", None, None),
        ("jti-from-an-idp", None, None),
    ],
)
def test_the_absorb_copies_the_revocations_that_name_its_orgs_or_bots(
    key: str, cutoff: datetime | None, want: bool | None
) -> None:
    assert ar.verdict(_row(key, cutoff), ["acme"], ["acme-ci"]) is want


def test_a_token_id_revoked_for_good_that_reads_as_an_undashed_uuid_refuses() -> None:
    """Loom's token ids and an issuer's undashed-UUID subjects share a form, and the row
    records no kind. A key revoked for good that reads as an undashed UUID may be a person
    revoked for good, so it refuses as a person's outright revocation does; any other key
    of the form, and one that lapses, is copied as a token id."""
    forever = revocation.revocation_expiry(None)
    assert ar.verdict(_row(_UUID, expires_at=forever), ["acme"], []) is None
    assert ar.verdict(_row(_UUID), ["acme"], []) is True
    assert ar.verdict(_row(_TOKEN, expires_at=forever), ["acme"], []) is True
    # A cutoff of such a subject ends only tokens issued before it, and is copied.
    assert ar.verdict(_row(_UUID, _AT, expires_at=forever), ["acme"], []) is True
    why = ar.refusal([_row(_UUID, expires_at=forever)], ["acme"], [], [])
    assert why is not None and "32 hex characters may be a person's subject" in why
    # A SCIM deactivation is a person's, whatever the subject's form: it lands in the org.
    scim = _row(revocation.SCIM_PREFIX + _TOKEN, expires_at=forever)
    assert ar.refusal([scim], ["acme"], [], []) is None
    assert [r.key for r in ar.carried([scim], ["acme"], [])] == [
        revocation.in_org_key("acme", _TOKEN)
    ]
    assert all(ar.UUID_FORM.fullmatch(uuid.uuid4().hex) for _ in range(100))


def test_an_org_admin_removal_is_carried_for_every_org_its_key_can_name() -> None:
    """An org name from before the DNS-label rule may hold `/`, so an org admin removal's
    key names every org it starts with."""
    removal = _row(_OA + "team/a/al@acme.example", _AT)
    assert ar.verdict(removal, ["team/a"], []) is True
    assert ar.verdict(removal, ["team"], []) is True
    assert ar.verdict(removal, ["team/b", "tea"], []) is False
    assert ar.verdict(_row(_OA + "/al@acme.example", _AT), ["acme"], []) is False


def test_a_person_the_source_revoked_outright_refuses_until_revoked_here() -> None:
    rows = [_row("Ann@acme.example"), _row("cy@acme.example")]
    why = ar.refusal(rows, ["acme"], [], [])
    assert why is not None
    assert "2 subject(s)" in why and "'Ann@acme.example'" in why and "'cy@acme.example'" in why
    assert "loom revoke-token --jti <subject>" in why
    # Revoked here outright on the same key, as written, each clears. In another case it
    # does not, as the token gates match a key exactly; nor does SCIM's key of the subject,
    # which this deployment's IdP lifts on its own, nor a cutoff, as a token minted after
    # it stays valid.
    here = [
        _row("ann@acme.example"),
        _row(revocation.SCIM_PREFIX + "cy@acme.example"),
        _row("cy@acme.example", _AT),
    ]
    why = ar.refusal(rows, ["acme"], [], here) or ""
    assert "'Ann@acme.example'" in why and "'cy@acme.example'" in why
    here = [_row("Ann@acme.example"), _row("cy@acme.example")]
    assert ar.refusal(rows, ["acme"], [], here) is None
    # What the absorb copies or leaves behind never refuses.
    assert ar.refusal([_row("acme/user:u-1"), _row("globex/user:u-1")], ["acme"], [], []) is None


def test_a_revocation_here_that_lapses_first_does_not_clear_the_refusal() -> None:
    """Fails when a revocation here that lapses before the source's clears it: the source's
    row is not copied, so the person's tokens would verify here once it lapsed."""
    forever = revocation.revocation_expiry(None)
    rows = [_row("ann@acme.example", expires_at=forever), _row("cy@acme.example")]
    sooner = [_row("ann@acme.example", expires_at=_LATER), _row("cy@acme.example", expires_at=_AT)]
    why = ar.refusal(rows, ["acme"], [], sooner) or ""
    assert "'ann@acme.example'" in why and "'cy@acme.example'" in why
    # Until as late, or for good, clears it.
    here = [
        _row("ann@acme.example", expires_at=forever),
        _row("cy@acme.example", expires_at=_LATER),
    ]
    assert ar.refusal(rows, ["acme"], [], here) is None
    # A store that reads its times with their zone compares the same.
    aware = [_row("ann@acme.example", expires_at=forever.replace(tzinfo=UTC)), here[1]]
    assert ar.refusal(rows, ["acme"], [], aware) is None


def test_a_scim_deactivation_lands_as_a_revocation_in_each_absorbed_org() -> None:
    """Fails when SCIM's deactivation of a subject that names no org refuses, lands under
    its own key (every org here), misses an absorbed org or loses SCIM's reason: the
    source's IdP deactivated the person in its deployment, and another org's account of
    that name here is another person's."""
    forever = revocation.revocation_expiry(None)
    scim = _row(
        revocation.SCIM_PREFIX + "jo@corp.example",
        expires_at=forever,
        reason="deprovisioned",
        revoked_by="scim:idp",
        version=4,
    )
    got = {r.key: r for r in ar.carried([scim], ["acme", "acme/eu"], [])}
    assert sorted(got) == sorted(
        revocation.in_org_key(org, "jo@corp.example") for org in ("acme", "acme/eu")
    )
    for row in got.values():
        assert (row.issued_before, row.expires_at, row.version) == (None, forever, 4)
        assert (row.reason, row.revoked_by) == ("deprovisioned", "scim:idp")
    assert ar.refusal([scim], ["acme"], [], []) is None
    # A cutoff from SCIM ends only tokens issued before it, and is copied as it is.
    cut = _row(revocation.SCIM_PREFIX + "jo@corp.example", _AT)
    assert [r.key for r in ar.carried([cut], ["acme"], [])] == [cut.key]
    # The org's own revocation of the subject and SCIM's deactivation land on one key,
    # written once, outright and until the later expiry, under the org's reason, in either
    # order the rows were read. The org's cutoff is a key of its own.
    own = _row(revocation.CUTOFF_PREFIX + revocation.in_org_key("acme", "jo@corp.example"), _AT)
    in_org = _row(revocation.in_org_key("acme", "jo@corp.example"), reason="left", version=2)
    for read in ([scim, in_org], [in_org, scim]):
        (one,) = ar.carried(read, ["acme"], [])
        assert (one.key, one.issued_before, one.expires_at) == (in_org.key, None, forever)
        assert (one.reason, one.version) == ("left", 4)
    assert len(ar.carried([own, scim, in_org], ["acme"], [])) == 2


@pytest.mark.usefixtures("stub_model_command")
def test_the_command_the_refusal_names_clears_it(store: _Store) -> None:
    """Fails when the command the refusal prints is refused, or writes a key the refusal
    does not count: `--subject` takes one org, and a revocation in one org is no key that
    names none."""
    rows = [_row("Ann@acme.example"), _row("cy@acme.example")]
    why = ar.refusal(rows, ["acme"], [], []) or ""
    named = re.search(r"`loom (revoke-token [^`]*<subject>)`", why)
    assert named is not None, why
    for subject in ("Ann@acme.example", "cy@acme.example"):
        argv = named.group(1).replace("<subject>", subject).split()
        assert cli.main([*argv, "--reason", "absorbed"]) == 0
    here = [
        ar.Row(
            key,
            r["issued_before"],
            r["expires_at"],
            r["revoked_at"],
            r["reason"],
            r["revoked_by"],
            r["version"],
        )
        for key, r in store.revoked().items()
    ]
    assert sorted(r.key for r in here) == ["Ann@acme.example", "cy@acme.example"]
    assert ar.refusal(rows, ["acme"], [], here) is None


def test_the_refusal_names_every_subject_and_offers_the_wait_only_when_each_lapses() -> None:
    lapsing = [_row(f"p{i}@acme.example") for i in range(8)]
    why = ar.refusal(lapsing, ["acme"], [], []) or ""
    assert "8 subject(s)" in why and all(f"'p{i}@acme.example'" in why for i in range(8))
    assert "wait until the source's revocations lapse" in why
    never = _row("q@acme.example", expires_at=datetime(2105, 12, 31))
    assert "wait" not in (ar.refusal([*lapsing, never], ["acme"], [], []) or "")


def test_a_carried_row_that_names_no_org_or_bot_leaves_its_reason_and_revoker() -> None:
    """This deployment's org admins list a row that names no org, and its revoker may be a
    person of an org the absorb leaves behind."""
    kept = partial(_row, reason="left", revoked_by="human:ann@acme.example")
    rows = [
        kept(_TOKEN),
        kept(revocation.CUTOFF_PREFIX + "bob@acme.example", _AT),
        kept("acme/user:u-1"),
        kept("sa:acme-ci"),
        kept("globex/user:u-1"),
    ]
    got = {r.key: (r.reason, r.revoked_by) for r in ar.carried(rows, ["acme"], ["ACME-CI"])}
    assert got == {
        _TOKEN: ("", ""),
        revocation.CUTOFF_PREFIX + "bob@acme.example": ("", ""),
        "acme/user:u-1": ("left", "human:ann@acme.example"),
        "sa:acme-ci": ("left", "human:ann@acme.example"),
    }


def test_a_revocation_in_one_org_names_its_org_as_its_key_encodes_it() -> None:
    """An org name from before the DNS-label rule may hold `/` or `%`, which the key
    percent-encodes: read raw, it would name no absorbed org and stay behind."""
    for org in ("acme/eu", "acme%eu"):
        row = _row(revocation.in_org_key(org, "ann@acme.example"))
        assert ar.verdict(row, [org], []) is True
        assert ar.verdict(row, ["acme"], []) is False


def test_a_carried_revocation_in_one_org_keeps_its_reason_and_revoker() -> None:
    """It names its org, so this deployment's org admins of that org list it, as the
    source's did."""
    row = _row(
        revocation.in_org_key("acme", "ann@acme.example"),
        reason="left the team",
        revoked_by="human:admin@acme.example",
    )
    assert ar.carried([row], ["acme"], []) == [row]


def test_a_carried_revocation_over_one_held_here_keeps_both() -> None:
    theirs = _row("sa:acme-ci", None, expires_at=_AT, version=9, reason="leaked")
    ours = _row("sa:acme-ci", _AT, expires_at=_LATER, version=3, reason="rotated")
    got = ar.union(theirs, ours)
    assert got.issued_before is None  # outright, as the source's is
    assert got.expires_at == _LATER
    assert got.version == 9
    assert got.reason == "rotated"  # this deployment's own record of the key
    assert ar.union(theirs, None) == theirs
    # One held here that covers the source's stays as it is, its version too.
    covering = _row("sa:acme-ci", None, expires_at=_LATER, version=3)
    assert ar.union(theirs, covering) is covering
    later = ar.union(_row("k", _LATER, version=1), _row("k", _AT, version=4))
    assert (later.issued_before, later.version) == (_LATER, 5)


class _Recorder:
    """A ClickHouse client that answers every read with no rows and records the settings
    each one sends."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []

    def query(self, sql: str, parameters: object = None, settings: object = None) -> object:
        self.sent.append((sql, settings))
        return SimpleNamespace(result_rows=[])


def test_the_revocation_reads_send_the_condition_cache_off() -> None:
    """The reads that decide which revocations land here, and whether the absorb refuses,
    are decision statements (`ch.decision_settings`): a short answer from the query
    condition cache would leave a revocation behind."""
    src, dst = _Recorder(), _Recorder()
    assert ar.ch_rows(src, "loom") == []
    assert ar._newest(src, "loom", ["k1", "k2"]) == {}
    assert ar.ch_bots(src, "loom", ["acme"], []) == []
    assert len(src.sent) == 3
    assert [settings for _, settings in src.sent] == [{"use_query_condition_cache": 0}] * 3
    # The names other orgs' bots hold here, which `ch_bots` and `bot_filter` leave out.
    assert cc.held_bots(dst, "loom", ["acme"]) == []
    assert [settings for _, settings in dst.sent] == [{"use_query_condition_cache": 0}]


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        revocation.CUTOFF_PREFIX,
        revocation.SCIM_PREFIX,
        revocation.IN_ORG_PREFIX,
        revocation.CUTOFF_PREFIX + revocation.IN_ORG_PREFIX,
        revocation.CUTOFF_PREFIX + revocation.ORG_ADMIN_PREFIX,
    ],
)
def test_an_absorb_renames_only_the_org_in_revocation_keys(prefix: str) -> None:
    row = _row(prefix + "acme/user:acme")
    assert ar._renamed(row, "acme", "west") == _row(prefix + "west/user:acme")
    assert ar._renamed(row, "other", "west") == row
    for key in ("acme", "sa:acme", "alice/acme"):
        assert ar._renamed(_row(key), "acme", "west") == _row(key)
