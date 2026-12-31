"""Carry a conversation's document restrictions across ClickHouse installations.

An item names a local mirror. The bundle names its owning namespace instead
and proves the document matches and the reader list cannot widen. The destination uses its own
mirror for every subsequent permission check and purge.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, NamedTuple

from server.cli.instance_bundle import MIRRORED_VERSION, TransferRefused
from server.core import ch_params, label_scope
from server.core.ch import decision_reads, decision_settings
from server.core.hashing import sha256_text
from server.core.label_scope import ItemRef
from server.core.naming import is_mirror_name
from server.core.principals import USER
from server.knowledge.app import mirrors
from server.knowledge.domain import access_list, document_access, sources
from server.knowledge.store import source_access
from server.memory.app import labels
from server.memory.domain.labels import LabelSet
from server.memory.store import label_sets
from server.settings import settings

if TYPE_CHECKING:
    from server.cli.instance_import import _Run
    from server.cli.instance_plan import NsDecision


class WiderAccess(TransferRefused):
    """All documents match but the destination has additional grants."""


class _Document(NamedTuple):
    body: str
    exact: str
    access: access_list.AccessList


_DOCUMENTS = (
    "SELECT namespace, source_uri, tags, access_json, "
    "hex(SHA256(toJSONString(tuple(content, host_document_id)))) AS body, "
    "hex(SHA256(toJSONString(tuple("
    "content, access_json, host_document_id)))) AS proof FROM loom.documents FINAL "
    "WHERE org = {org:String} AND (namespace, source_uri) IN {keys:Array(Tuple(String,String))} "
    "AND superseded_at IS NULL AND notEmpty(access_json)"
)


async def _proofs(ch: Any, org: str, items: tuple[ItemRef, ...]) -> dict[ItemRef, _Document]:
    out: dict[ItemRef, _Document] = {}
    for part in ch_params.chunks([(i.mirror, i.source_uri) for i in items]):
        for row in await ch.query_all(
            _DOCUMENTS, params={"org": org, "keys": part}, settings=decision_settings()
        ):
            key = ItemRef(row["namespace"], row["source_uri"])
            if key in out:
                raise TransferRefused("ambiguous mirror document in a turn's item set")
            access = access_list.from_json(row["access_json"])
            if not access.unread and document_access.source_id(key.source_uri, row["tags"]):
                out[key] = _Document(row["body"], row["proof"], access)
    return out


async def _active(ch: Any, org: str, names: list[str]) -> list[dict[str, Any]]:
    return await source_access.active_sources(
        org,
        sorted(set(names)),
        workers=settings.knowledge_source_worker_copies_enabled,
        mappings=True,
        observed=True,
        ch=ch,
    )


def _proof(registration: dict[str, Any], document: str, address: str = "") -> str:
    """Bind the reader policy too. Only the namespace and registration id change."""
    policy = {k: v for k, v in registration.items() if k not in {"namespace", "source_id"}}
    # Version 8 uses the exact stored list and has no address in its digest.
    fields = [policy, document, address] if address else [policy, document]
    return sha256_text(json.dumps(fields, sort_keys=True))


def _readers(access: access_list.AccessList, proof: str) -> set[str]:
    """Bind each grant to its kind and document. Independent listings have
    different check times. The destination enforces freshness on every read."""
    if access.unread:
        raise TransferRefused("cannot verify a mirrored document's reader list")
    grants = {
        "email": access.emails,
        "group": access.groups,
        "domain": access.domains,
        "owner": (access.owner,),
        "presenters": (access.presenters,),
        "anyone": (access.anyone,),
    }
    return {
        sha256_text(json.dumps([proof, kind, value]))
        for kind, values in grants.items()
        for value in values
        if value
    }


def _kept(entries: list[str]) -> str | None:
    """A kept person's entry can follow the person. A token or session cannot."""
    if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
        return None
    if not entries:
        return ""
    if len(entries) == 1 and label_scope.is_kept_entry(entries[0]):
        person = label_scope.person_of(entries[0])
        if (
            person
            and label_scope.kept_entry(person) == entries[0]
            and not label_scope.is_writer_entry(entries[0])
        ):
            return person
    return None


async def portable(ch: Any, row: dict[str, Any], owners: dict[str, str]) -> list[list[Any]]:
    """Only a complete live source set can be exported. Count the rest as left behind."""
    org = row["org"]
    key = (row["namespace"], row["label_set_id"])
    entries = row["input_namespaces"]
    person = _kept(entries)
    if person is None or (person and person != str(row.get("user_id") or "").lower()):
        return []
    carried = await label_sets.items_carried(org, [key])
    set_id, count = carried.get(key, (0, 0))
    if not set_id or not count or label_scope.label_identity(entries, set_id) != key[1]:
        return []
    items = (await labels.whole_item_sets(org, [set_id])).get(set_id, ())
    if len(items) != count or any(i.mirror not in owners for i in items):
        return []
    proofs = await _proofs(ch, org, items)
    if set(proofs) != set(items):
        return []
    with decision_reads():
        active = await _active(ch, org, [owners[i.mirror] for i in items])
    by_id = {(r["namespace"], r["source_id"]): r for r in active}
    result = []
    for item in items:
        address, _, sid = item.source_uri.rpartition("#")
        owner = owners[item.mirror]
        reg = by_id.get((owner, sid))
        if not reg or not address:
            return []
        doc = proofs[item]
        proof = _proof(reg, doc.body, address)
        result.append([owner, reg["name"], address, proof, sorted(_readers(doc.access, proof))])
    return result


async def _bind(
    ch: Any, org: str, names: dict[str, str], items: list[list[Any]]
) -> dict[ItemRef, str]:
    with decision_reads():
        live = await mirrors.single_live_mirrors(org, names.values())
        active = await _active(ch, org, list(names.values()))
    by_name = {(r["namespace"], r["name"]): r for r in active}
    expected: dict[ItemRef, tuple[dict[str, Any], list[Any]]] = {}
    for item in items:
        source, name, address = item[:3]
        mirror = live.get(names[source])
        if not mirror or not is_mirror_name(mirror):
            raise TransferRefused("a mirrored turn needs a single live destination mirror")
        reg = by_name.get((names[source], name))
        if not reg:
            raise TransferRefused("a mirrored turn needs a matching active source")
        uri = sources.mirror_uri(address, reg["source_id"])
        expected[ItemRef(mirror, uri)] = reg, item
    ordered = tuple(sorted(expected))
    documents = await _proofs(ch, org, ordered)
    if len(ordered) != len(items) or set(documents) != set(expected):
        raise TransferRefused("a mirrored turn needs matching documents and reader lists")
    approved = {}
    wider = False
    for ref, (reg, item) in expected.items():
        doc = documents[ref]
        if len(item) == 4:
            if _proof(reg, doc.exact) != item[3]:
                raise TransferRefused("a version 8 turn needs matching documents and reader lists")
            approved[ref] = ""
            continue
        proof = _proof(reg, doc.body, item[2])
        readers = _readers(doc.access, proof)
        if proof != item[3]:
            raise TransferRefused("a mirrored turn needs matching documents and reader lists")
        if not readers.issubset(item[4]):
            wider = True
        approved[ref] = sha256_text(json.dumps(sorted(readers)))
    if wider:
        raise WiderAccess(
            "a mirrored turn needs matching documents and reader lists with no additional "
            "destination grants. Use --defer-wider-access to leave these turns pending"
        )
    return approved


async def restore(run: _Run, d: NsDecision, row: dict[str, Any], *, dry: bool) -> LabelSet:
    """Recheck each document on apply. Never fall back to an unlabelled turn."""
    kept = _kept(row["input_namespaces"])
    if kept is None:
        raise TransferRefused("this turn's private label cannot be mapped")
    entries: tuple[str, ...] = ()
    if kept:
        mapped = run.person(d.source_org, kept)
        if not mapped or kept != str(row.get("user_id") or "").lower():
            raise TransferRefused("a kept turn needs an unambiguous mapped person")
        entry = label_scope.kept_entry(mapped.removeprefix(USER))
        if _kept([entry]) != mapped.removeprefix(USER).lower():
            raise TransferRefused("invalid mapped person for a kept turn")
        entries = (entry,)
    items = row["items"]
    limit = settings.kept_label_max_items if kept else settings.write_label_max_items
    if not isinstance(items, list) or not 0 < len(items) <= limit:
        raise TransferRefused("a mirrored turn needs a complete item set within the target limit")
    names = {
        n.source: n.target
        for n in run.plan.namespaces
        if n.source_org == d.source_org and n.target_org == d.target_org and n.action == "merge"
    }
    subset = run.bundle.manifest["version"] == MIRRORED_VERSION
    for item in items:
        if (
            not isinstance(item, list)
            or len(item) != (5 if subset else 4)
            or not all(isinstance(x, str) and x for x in item[:4])
            or (
                subset
                and (
                    not isinstance(item[4], list)
                    or not all(isinstance(entry, str) and len(entry) == 64 for entry in item[4])
                )
            )
            or item[0] not in names
        ):
            raise TransferRefused(
                "merge every mirrored turn's document namespace into a live counterpart"
            )
    approved = await _bind(run.ch, d.target_org, {i[0]: names[i[0]] for i in items}, items)
    for ref, item in zip(approved, items, strict=True):
        label_scope.item_key(ref)
        key = json.dumps([d.target_org, names[item[0]], item[1]])
        binding = ref.mirror + "#" + ref.source_uri.rpartition("#")[2]
        if subset:
            key = json.dumps([d.target_org, names[item[0]], item[1], item[2]])
            binding += "#" + approved[ref]
        if dry:
            run.plan.mirrors.setdefault(key, binding)
        if run.plan.mirrors.get(key) != binding:
            raise TransferRefused("the mirror changed during import. Plan the transfer again")
    refs = tuple(sorted(approved))
    set_id = await labels.item_set_for(d.target_org, refs)
    if set_id != label_scope.item_set_id(refs):
        raise TransferRefused("the destination retired a mirrored turn's item set")
    label = LabelSet(entries, (), "", "", checked=False, items=refs, item_set_id=set_id)
    if kept:
        user = run.user_id(d.source_org, row["user_id"])
        ctx = labels.WriteContext.current(
            d.target_org, d.target, "conversation.import", dry_run=dry
        )
        if not user or await labels.person_user(ctx, label, "-") != user:
            raise TransferRefused(
                "map a kept turn to the exact login handle in the target directory"
            )
    return label
