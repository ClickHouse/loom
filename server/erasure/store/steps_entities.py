"""Erasure statements of a person's entity rows (docs/architecture/entity-identity.md#erasure):
the mention links naming one of their addresses (`loom.item_links`, `loom.item_link_ends`)
and the target check of each (`loom.link_target_checks`), the entity alias rows their
records and decisions own or that are keyed by one of their addresses
(`loom.address_aliases`, `loom.address_alias_owners`), the pair rows naming them
(`loom.entity_pairs`) and their records (`loom.entity_records`). The plan that names the
rows is `server.memory.app.entity_person_erasure`; the step that runs these in order is
`server.erasure.app.saga_steps.erase_entity_person`.

Each statement binds its values as parameters, at most DELETE_BATCH of them per list, each
list one form field, and, under a reach, `namespace IN {reach}`; with no reach it covers
every namespace of the org. An entity address names no namespace, so an alias or pair row
goes only by an address in the namespace where the plan found it the person's, and the rows
of someone else's decision the plan keeps, and its pair's suggestion row, stay; a mention
link goes by the address alone, in any namespace, and only by an address the plan found no
one else's in any namespace of the reach, since a mention resolves through every namespace
its reader can read. No statement ORs two columns, which neither the sort key nor a skip
index serves: each predicate over one column is a statement of its own. A count leaves out
the rows an earlier predicate of its batch round matched on the same table, so it counts a
row once unless its values fall in two rounds; a delete leaves out none, since the rows an
earlier delete reached are gone and a row it could not reach is the later one's. An alias
row goes by whole key from both alias tables (`steps_item_links.delete_whole_keys`), its
keys read from the one whose sort key serves its predicate and deleted there last, so a cut
run leaves rows where the read finds them again, and counted there: by owner, the
owner-keyed copy, which the plan's read by owner reads too and the user step of the link
tables deletes last; by alias key, `loom.address_aliases`, since the copy's sort key serves
an alias key only within a whole namespace. An entity or decision owner is no document, so
no hold filter binds the alias rows.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any, Final

from server.core.ch import decision_reads, sequential_reads
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.steps_item_links import delete_whole_keys
from server.knowledge.domain.item_links import (
    ALIAS_KEY,
    ALIAS_OWNERS_TABLE,
    ALIAS_TABLE,
    ENDS_TABLE,
    LINK_TABLE,
)
from server.knowledge.domain.link_checks import TABLE as CHECKS_TABLE
from server.memory.domain.entity_kinds import (
    PERSON_KEYS_SQL,
    REACH_SQL,
    USER_RECORD_SQL,
    RecordRef,
)

RECORDS_TABLE: Final = "loom.entity_records"
PAIRS_TABLE: Final = "loom.entity_pairs"
DELETE_BATCH: Final = 1_000  # not a setting: the values one statement binds per list
# The tables of the rows a person's records anchor, each alias table on its own.
DEPENDENT_TABLES: Final = (
    LINK_TABLE,
    ENDS_TABLE,
    CHECKS_TABLE,
    ALIAS_TABLE,
    ALIAS_OWNERS_TABLE,
    PAIRS_TABLE,
)

_KEYS: Final = "{address_keys:Array(UInt64)}"
# A mention link naming one of the addresses: its link row by the entity end, and both of
# its end rows, the entity's (end_key, the sort key) and the item's (other_key, its bloom);
# its target check, keyed as the link is, by the same predicate (to_key, its bloom).
_MENTIONS: Final = "relation = 'mentions' AND "
_LINK_MENTIONS: Final = f"to_key IN {_KEYS}"
_END_MENTIONS: Final = f"end_key IN {_KEYS}"
_OTHER_MENTIONS: Final = f"other_key IN {_KEYS}"
# The person's entity alias rows: owned by one of their records or decisions, on the
# owner-keyed copy's sort key, or keyed by one of their addresses in the namespace where it
# is theirs, on `loom.address_aliases`' sort key.
_ENTITY_ALIAS: Final = "startsWith(canonical_address, 'entity:') AND "
_ALIAS_OWNED: Final = "(namespace, owner_uri) IN {owners:Array(Tuple(String, String))}"
_ALIAS_KEYED: Final = "(namespace, alias_key) IN {keyed:Array(Tuple(String, UInt64))}"
# Each alias table's other copy, which a statement reading the table deletes from first.
_ALIAS_COPY: Final = {ALIAS_TABLE: ALIAS_OWNERS_TABLE, ALIAS_OWNERS_TABLE: ALIAS_TABLE}
# A pair row naming one of the addresses in the namespace where it is theirs, at either end
# (the sort key, `idx_right`), and one holding a person key of theirs anywhere in reach,
# though no record is left to name.
_PAIR_LEFT: Final = "(namespace, left_address) IN {ends:Array(Tuple(String, String))}"
_PAIR_RIGHT: Final = "(namespace, right_address) IN {ends:Array(Tuple(String, String))}"
# Keeps someone else's decisions on those addresses and their pairs' suggestion rows, by
# whole key but the kind, which the addresses name (`PersonPlan.kept_rows`).
_NOT_KEPT: Final = (
    " AND (namespace, left_address, right_address, decision_id)"
    " NOT IN {kept_rows:Array(Tuple(String, String, String, String))}"
)
_REF_IN: Final = "(namespace, kind, key) IN {refs:Array(Tuple(String, String, String))}"

# A table, a predicate over it and the parameters of each of the predicate's batches.
Bound = tuple[str, str, list[dict[str, Any]]]


def _batches(name: str, values: Iterable[Any]) -> list[dict[str, Any]]:
    """`values`, sorted and each once, bound as `name` in batches of at most DELETE_BATCH
    that each fit one bound parameter; no batch when there is no value."""
    ordered = sorted(set(values))
    parts = (part for some in batched(ordered, DELETE_BATCH) for part in chunks(list(some)))
    return [{name: part} for part in parts]


def _person(contact_keys: Sequence[str], user_id: str | None) -> tuple[Bound, Bound]:
    """A record of the person: one holding a person key of theirs, and one written under
    their user id. No batch for what is not given."""
    return (
        (RECORDS_TABLE, PERSON_KEYS_SQL, _batches("contact_keys", contact_keys)),
        (RECORDS_TABLE, USER_RECORD_SQL, [{"uid": user_id}] if user_id else []),
    )


def _rounds(
    reach: Sequence[str] | None, *predicates: Bound, within: str = "", exclusive: bool = True
) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """`(table, where, params)` per batch round and predicate with a batch in it: `within`,
    the predicate and, when `exclusive`, none of the round's earlier ones on its table,
    binding their batches, and `reach` when given."""
    for i in range(max((len(batches) for _, _, batches in predicates), default=0)):
        live = [(t, where, batches[i]) for t, where, batches in predicates if i < len(batches)]
        for j, (table, where, batch) in enumerate(live):
            earlier = [(w, b) for t, w, b in live[:j] if exclusive and t == table]
            params = {k: v for _, b in (*earlier, (where, batch)) for k, v in b.items()}
            unmatched = "".join(f" AND NOT ({w})" for w, _ in earlier)
            yield table, *_reached(f"{within}{where}{unmatched}", reach, params)


def _reached(
    where: str, reach: Sequence[str] | None, params: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    if reach is None:
        return where, params
    params["reach"] = sorted(set(reach))
    return f"({where}) AND {REACH_SQL}", params


@dataclass(frozen=True)
class Dependents:
    """The rows a person's records anchor: the mention links naming one of `address_keys`;
    the entity alias rows owned by one of `owners`, `(namespace, owner_uri)`, or keyed by
    one of `keyed`, `(namespace, alias_key)`; and the pair rows holding one of
    `contact_keys`, or naming one of `ends`, `(namespace, address)`, other than
    `kept_rows`, `(namespace, left, right, decision_id)`; in `reach` alone, or in every
    namespace with None."""

    address_keys: Sequence[int]
    owners: Sequence[tuple[str, str]]
    keyed: Sequence[tuple[str, int]]
    ends: Sequence[tuple[str, str]]
    kept_rows: Sequence[tuple[str, str, str, str]]
    contact_keys: Sequence[str]
    reach: Sequence[str] | None

    def statements(self, *, exclusive: bool) -> Iterator[tuple[str, str, dict[str, Any]]]:
        """`(table, where, params)` of every statement over the rows, in delete order:
        mention links, end rows first and each batch's target checks after its links, which
        the check pass's erasure fence reads gone first: it counts a user erasure, and a
        speaker erasure in the namespaces its entity step reaches
        (`scopes.may_cover_links`), so the check row of a page that read before the delete
        and inserts after it is withdrawn; alias rows, each predicate on the alias table
        whose sort key serves it; pair rows. `exclusive`: each leaves out the rows an
        earlier statement of its round on its table matched, as a count must."""
        keys = _batches("address_keys", self.address_keys)
        kept = {"kept_rows": sorted(self.kept_rows)} if self.kept_rows else {}
        ends = [batch | kept for batch in _batches("ends", self.ends)]
        not_kept = _NOT_KEPT if kept else ""
        groups: tuple[tuple[str, tuple[Bound, ...]], ...] = (
            (_MENTIONS, ((ENDS_TABLE, _END_MENTIONS, keys), (ENDS_TABLE, _OTHER_MENTIONS, keys))),
            (_MENTIONS, ((LINK_TABLE, _LINK_MENTIONS, keys), (CHECKS_TABLE, _LINK_MENTIONS, keys))),
            (
                _ENTITY_ALIAS,
                (
                    (ALIAS_OWNERS_TABLE, _ALIAS_OWNED, _batches("owners", self.owners)),
                    (ALIAS_TABLE, _ALIAS_KEYED, _batches("keyed", self.keyed)),
                ),
            ),
            (
                "",
                (
                    (PAIRS_TABLE, _PAIR_LEFT + not_kept, ends),
                    (PAIRS_TABLE, _PAIR_RIGHT + not_kept, ends),
                    (PAIRS_TABLE, PERSON_KEYS_SQL, _batches("contact_keys", self.contact_keys)),
                ),
            ),
        )
        for within, predicates in groups:
            yield from _rounds(self.reach, *predicates, within=within, exclusive=exclusive)


async def delete_entity_dependents(
    org: str, rows: Dependents, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """Delete `rows`: the mention links and their target checks, then the alias rows from
    both alias tables, the one each statement reads last, then the pair rows. The rows
    deleted, per table, the alias rows under `loom.address_aliases`."""
    ch = ch or _default_client()
    out = dict.fromkeys((ENDS_TABLE, LINK_TABLE, CHECKS_TABLE, ALIAS_TABLE, PAIRS_TABLE), 0)
    for table, where, params in rows.statements(exclusive=False):
        if copy := _ALIAS_COPY.get(table):
            out[ALIAS_TABLE] += await delete_whole_keys(
                ch,
                (copy, table),
                ALIAS_KEY,
                where,
                params | {"org": org},
                kept=("", {}),
                read=(table,),
            )
            continue
        out[table] += await delete_scoped(table, org=org, scope_where=where, params=params, ch=ch)
    return out


async def entity_dependents_left(
    org: str, rows: Dependents, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """`rows` still stored, per table, each alias row in the alias table its statement
    reads, where a cut delete leaves it: what must be zero before the records go. Decision
    statements, read in order: a short count would let the records go with a row of the
    person left that nothing finds again."""
    ch = ch or _default_client()
    out = dict.fromkeys(DEPENDENT_TABLES, 0)
    with sequential_reads(), decision_reads():
        for table, where, params in rows.statements(exclusive=True):
            out[table] += await _count(ch, table, where, params | {"org": org})
    return out


async def delete_entity_records_of(
    org: str,
    own: Sequence[RecordRef],
    joined: Sequence[RecordRef],
    contact_keys: Sequence[str],
    user_id: str | None,
    reach: Sequence[str] | None,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Delete the person's records: `joined` and `own` by key, every version, then those
    holding one of `contact_keys` or written under `user_id`. The own records' keys go
    before the predicate that found them, so a cut run leaves no joined record without
    the own record that plans it. The rows deleted."""
    ch = ch or _default_client()
    n = 0
    for bound in (
        (RECORDS_TABLE, _REF_IN, _batches("refs", joined)),
        (RECORDS_TABLE, _REF_IN, _batches("refs", own)),
        *_person(contact_keys, user_id),
    ):
        for _, where, params in _rounds(reach, bound):
            n += await delete_scoped(
                RECORDS_TABLE, org=org, scope_where=where, params=params, ch=ch
            )
    return n


async def entity_records_left(
    org: str,
    own: Sequence[RecordRef],
    joined: Sequence[RecordRef],
    contact_keys: Sequence[str],
    user_id: str | None,
    reach: Sequence[str] | None,
    *,
    ch: _CHClient | None = None,
) -> int:
    """The rows `delete_entity_records_of` deletes still stored. Decision statements."""
    ch = ch or _default_client()
    n = 0
    refs = (RECORDS_TABLE, _REF_IN, _batches("refs", (*own, *joined)))
    with sequential_reads(), decision_reads():
        for _, where, params in _rounds(reach, refs, *_person(contact_keys, user_id)):
            n += await _count(ch, RECORDS_TABLE, where, params | {"org": org})
    return n


async def _count(ch: _CHClient, table: str, where: str, params: dict[str, Any]) -> int:
    row = await ch.query_one(
        f"SELECT count() AS n FROM {table} WHERE org = {{org:String}} AND {where}", params=params
    )
    return int((row or {}).get("n") or 0)
