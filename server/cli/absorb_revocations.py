"""The token revocations an absorb carries
(docs/architecture/deployment-moves.md#absorbing-an-installation).

`loom.revoked_tokens` has no org column: a key that names no org holds in every org of its
deployment. The source's own listing tells which org a key names (`revocation.key_org`: an
end user's `<org>/user:<id>` under its own key, an operator cutoff's or SCIM's, an org admin
removal, an org SCIM deactivation, a subject's revocation in one org or its cutoff) and
which bot (`revocation.key_bot`). The last pass copies the unexpired rows that name an
absorbed org or a bot the absorb carries before the identity tables, so nobody the source
revoked reaches the orgs here. Of the rest:

- a cutoff that names neither is copied: it ends only tokens issued before it, and an
  issuer both deployments trust signs tokens that verify here too;
- an `sa:` subject of no bot the absorb carries is a token the source minted, or a bot this
  deployment keeps under that name for another org, so it stays behind;
- a token id of `jwt.new_jti`'s form is copied: it is random, so it revokes nothing else
  here, and an org's own issuer may mint ids of that form. An issuer may also give a
  person a subject of that form, an undashed UUID, so a key that reads as one
  (`UUID_FORM`) and never lapses (`revocation.never_lapses`), as a person revoked for good
  does, refuses as below. The row records no kind: one random token id in eight reads as
  an undashed UUID, so a token id the source revoked for good may refuse too, and
  revoking it here settles it. Such a key revoked until a given time is copied, and the
  copy lapses then. A person's subject of that form that is no UUID (a digest, say),
  revoked for good, is copied too, and revokes the person in every org here;
- SCIM's outright deactivation of a subject is a person's: it lands as the subject's
  revocation in each absorbed org (`revocation.in_org_key`), until the same time and with
  SCIM's reason and revoker, and leaves another org's account of that name here alone.
  SCIM here does not lift it: `loom revoke-token --subject --org --issued-before` gives
  the person back in that org;
- any other outright revocation (a person's subject, another issuer's token id) refuses the
  absorb until this deployment revokes the same key outright, lapsing no sooner
  (`refusal`), which `loom revoke-token --jti` writes. The person would sign in here
  again, and a copy would revoke the subject in every org of this deployment, which is its
  operator's decision. A copy as a revocation in each absorbed org would not do: the key
  may be a token id, which the token gates check on its own key alone.

A copied row that names neither an org nor a bot leaves its reason and revoker behind: this
deployment's org admins list such rows, and its revoker may be a person of an org the
absorb leaves behind.

Each side reads its own authority: ClickHouse's table with ClickHouse alone, Postgres's
under the Postgres authority (`absorb_revocations_pg`), where the copy is part of the
absorb's Postgres transaction.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from server.auth import revocation
from server.cli import move_ch
from server.core import ch, ch_params, governance_journal
from server.core.datetimes import as_aware_utc

# `jwt.new_jti`'s token ids: 128 random bits as 32 hex characters.
TOKEN_ID = re.compile(r"[0-9a-f]{32}")
# An undashed UUID (RFC 9562): its version digit and its variant's first hex digit. An
# issuer may give a person such a subject; one random token id in eight reads as one.
UUID_FORM = re.compile(r"[0-9a-f]{12}[1-8][0-9a-f]{3}[89ab][0-9a-f]{15}")
_CH_COLUMNS = (
    "jti",
    "issued_before",
    "expires_at",
    "revoked_at",
    "reason",
    "revoked_by",
    "version",
)
# The `Row` field behind each ClickHouse column.
_FIELDS = ("key", *_CH_COLUMNS[1:])


@dataclass(frozen=True)
class Row:
    """A stored revocation, its times as its store returns them."""

    key: str  # the revocation key, its prefix joined back
    issued_before: datetime | None  # None revokes outright
    expires_at: datetime
    revoked_at: datetime
    reason: str
    revoked_by: str
    version: int


_ORG_ADMIN = revocation.CUTOFF_PREFIX + revocation.ORG_ADMIN_PREFIX


def verdict(row: Row, orgs: Collection[str], bots: Collection[str]) -> bool | None:
    """True when the absorb copies `row`, False when it stays behind, None when it revokes
    outright a subject that names no org, which this deployment must revoke too
    (`refusal`). `bots`: the lower-cased names of the bots the absorb carries."""
    if row.key.startswith(_ORG_ADMIN):
        # An org name from before the DNS-label rule may hold `/`, so the key names every
        # org it starts with (`revocation.ORG_ADMIN_PREFIX`): carried for too many, never
        # too few.
        body = row.key.removeprefix(_ORG_ADMIN)
        return any(body.startswith(org + "/") for org in orgs)
    org = revocation.key_org(row.key)
    if org != "":
        return org in orgs
    if bot := revocation.key_bot(row.key):
        return bot in bots
    if row.issued_before is not None or row.key.startswith(revocation.SCIM_PREFIX):
        return True
    for_good = revocation.never_lapses({"expires_at": row.expires_at})
    if TOKEN_ID.fullmatch(row.key) and not (for_good and UUID_FORM.fullmatch(row.key)):
        return True
    return None


def _in_each_org(row: Row, orgs: Collection[str]) -> list[Row]:
    """SCIM's outright deactivation of a subject that names no org, as the subject's
    revocation in each of `orgs`."""
    subject = row.key.removeprefix(revocation.SCIM_PREFIX)
    return [replace(row, key=revocation.in_org_key(org, subject)) for org in sorted(orgs)]


def carried(rows: Sequence[Row], orgs: Collection[str], bots: Collection[str]) -> list[Row]:
    """The rows of `rows` the absorb copies (`verdict`), SCIM's outright deactivation of a
    subject that names no org as its revocation in each org, and one that names neither an
    org nor a bot without its reason and revoker. A deactivation that lands on the key of
    the org's own revocation of the subject is folded into it (`union`), which keeps the
    org's reason, so the copy writes each key once whatever order the rows were read in.
    `bots`: the names of the bots it carries."""
    folded = {b.lower() for b in bots}
    out: dict[str, Row] = {}
    deactivated: list[Row] = []
    for r in rows:
        if not verdict(r, orgs, folded):
            continue
        if revocation.key_org(r.key) or revocation.key_bot(r.key):
            out[r.key] = r
        elif r.issued_before is None and r.key.startswith(revocation.SCIM_PREFIX):
            deactivated.extend(_in_each_org(r, orgs))
        else:
            out[r.key] = replace(r, reason="", revoked_by="")
    for d in deactivated:
        out[d.key] = union(d, out.get(d.key))
    return list(out.values())


def refusal(
    rows: Sequence[Row], orgs: Collection[str], bots: Collection[str], here: Sequence[Row]
) -> str | None:
    """Why the absorb cannot go on while the source revokes outright a subject that names no
    org and this deployment does not revoke the same key outright until as late (`here`:
    its unexpired rows); a revocation here for good covers any. The key must match as
    written, since the token gates match a key exactly (`revocation.is_revoked`). SCIM's key
    of the subject here does not count: this deployment's IdP lifts it on a reactivation of
    its own account of that name."""
    held = {r.key: as_aware_utc(r.expires_at) for r in here if r.issued_before is None}

    def covered(r: Row) -> bool:
        until = held.get(r.key)
        return until is not None and (
            revocation.never_lapses({"expires_at": until}) or until >= as_aware_utc(r.expires_at)
        )

    folded = {b.lower() for b in bots}
    owed = [r for r in rows if verdict(r, orgs, folded) is None and not covered(r)]
    if not owed:
        return None
    names = sorted({r.key for r in owed})
    why = (
        f"the source revokes {len(names)} subject(s) outright that name no org ("
        + ", ".join(repr(s) for s in names)
        + "), which hold in every org there, so this deployment would admit them: revoke "
        "each here first by its key, as written and for at least as long "
        "(`loom revoke-token --jti <subject>`, for good unless `--expires-at` is given), "
        "which revokes it in every org of this deployment"
    )
    if not any(revocation.never_lapses({"expires_at": r.expires_at}) for r in owed):
        why += ", or wait until the source's revocations lapse"
    if any(TOKEN_ID.fullmatch(r.key) for r in owed):
        why += (
            ". A name of 32 hex characters may be a person's subject or a token id the "
            "source revoked for good; revoking it here settles either"
        )
    return why


def union(theirs: Row, ours: Row | None) -> Row:
    """One key's revocation from the source over this deployment's own: outright when
    either is, else the later cutoff, and the later expiry, under a version past both and
    this deployment's reason and revoker; `ours` itself when it covers the source's.
    `carried` also folds the source's SCIM deactivation (`theirs`) into the org's own
    revocation of the subject from the source (`ours`) this way."""
    if ours is None:
        return theirs
    cutoffs = (theirs.issued_before, ours.issued_before)
    cutoff = None if None in cutoffs else max(c for c in cutoffs if c is not None)
    expires = max(theirs.expires_at, ours.expires_at)
    if (cutoff, expires) == (ours.issued_before, ours.expires_at):
        return ours
    return replace(
        ours,
        issued_before=cutoff,
        expires_at=expires,
        version=max(theirs.version, ours.version + 1),
    )


# -- ClickHouse alone ----------------------------------------------------------------------


def ch_rows(client: Any, database: str) -> list[Row]:
    """The unexpired revocations a ClickHouse holds."""
    result = client.query(
        f"SELECT {', '.join(_CH_COLUMNS)} FROM {move_ch.quoted(database)}.revoked_tokens FINAL "
        "WHERE expires_at > now64(3)",
        settings=ch.decision_settings(),
    )
    return [Row(*r) for r in result.result_rows]


def _newest(client: Any, database: str, keys: Sequence[str]) -> dict[str, tuple[Row, bool]]:
    """Each of `keys` a ClickHouse holds: its newest row, lapsed or not, and whether it is
    unexpired; read in as many statements as one parameter takes (`ch_params`)."""
    found: dict[str, tuple[Row, bool]] = {}
    for part in ch_params.chunks(sorted(set(keys))):
        result = client.query(
            f"SELECT {', '.join(_CH_COLUMNS)}, expires_at > now64(3) "
            f"FROM {move_ch.quoted(database)}.revoked_tokens FINAL "
            "WHERE jti IN {keys:Array(String)}",
            parameters={"keys": part},
            settings=ch.decision_settings(),
        )
        for r in result.result_rows:
            found[str(r[0])] = (Row(*r[:-1]), bool(r[-1]))
    return found


def ch_bots(src: Any, source_db: str, orgs: Sequence[str], held: Sequence[str]) -> list[str]:
    """The source bots the ClickHouse copy carries (`consolidate_ch.bot_filter`), past the
    names other orgs' bots hold here (`held`)."""
    from server.cli import consolidate_ch as cc

    rows = src.query(
        f"SELECT name FROM {move_ch.quoted(source_db)}.{cc.BOTS} FINAL "
        "WHERE org IN {orgs:Array(String)} AND platform_admin = 0",
        parameters={"orgs": list(orgs)},
        settings=ch.decision_settings(),
    ).result_rows
    return [str(r[0]) for r in rows if r[0] not in held]


def _renamed(row: Row, source: str, target: str) -> Row:
    """Only the org component of an org-scoped key changes. Both names are DNS labels."""
    if revocation.key_org(row.key) != source:
        return row
    prefix, _, subject = row.key.partition("/")
    if not prefix.endswith(source):
        raise ValueError("cannot map the source org in a revocation")
    return replace(row, key=f"{prefix.removesuffix(source)}{target}/{subject}")


def carry_ch(
    src: Any,
    source_db: str,
    dst: Any,
    target_db: str,
    orgs: Sequence[str],
    held: Sequence[str],
    *,
    new_org: str = "",
) -> int:
    """Copy the source's revocations of the orgs and their bots into this ClickHouse, each
    over this deployment's revocation of its key (`union`); a key this deployment holds as
    the union keeps it is not written, so a later pass writes only what changed. `held` is
    the read the bot copy leaves out (`consolidate_ch.Absorb.held`), so the two carry the
    same bots. How many this deployment holds."""
    bots = ch_bots(src, source_db, orgs, held)
    rows = carried(ch_rows(src, source_db), orgs, bots)
    if new_org:
        rows = [_renamed(row, orgs[0], new_org) for row in rows]
    here = _newest(dst, target_db, [r.key for r in rows]) if rows else {}
    changed = []
    for theirs in rows:
        newest, live = here.get(theirs.key, (None, False))
        ours = newest if live else None
        merged = union(theirs, ours)
        if merged == ours:
            continue
        if newest is not None and merged.version <= newest.version:
            # A lapsed row here at a higher version would hide the copy under FINAL until
            # its TTL drops it.
            merged = replace(merged, version=newest.version + 1)
        changed.append(merged)
    if changed:
        with governance_journal.ungoverned("an absorb's copy of the source's revocations"):
            dst.insert(
                f"{target_db}.revoked_tokens",
                [[getattr(m, c) for c in _FIELDS] for m in changed],
                column_names=list(_CH_COLUMNS),
                settings={"async_insert": 0},
            )
    return len(rows)


def ch_refusal(
    src: Any, source_db: str, dst: Any, target_db: str, orgs: Sequence[str], *, new_org: str = ""
) -> str | None:
    """`refusal` over the two ClickHouse."""
    from server.cli import consolidate_ch as cc

    targets = [new_org] if new_org else orgs
    bots = ch_bots(src, source_db, orgs, cc.held_bots(dst, target_db, targets))
    return refusal(ch_rows(src, source_db), orgs, bots, ch_rows(dst, target_db))
