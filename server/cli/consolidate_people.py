"""Translate an absorbed org's known contacts without storing a directory of aliases.

An unverified participant can supply the address for its own matching key.
Only stored identifiers are kept for the pass.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from server.cli import move_ch
from server.core import keyed_hash
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.core.principals import account_address_refusal
from server.erasure.domain import person_hash, scopes

Store = tuple[Any, str]
Reseal = Callable[[str, str], str | None]
OTHER_IDENTIFIERS = (
    "slack_id_sha256",
    "name_sha256",
    "uid_sha256",
    "selected",
    "added_sha256",
    "unit_sha256",
)

# These fields change in staging. The guard in instance_absorb refuses any other
# speaker identifiers and any speaker request that could still run.
COLUMNS = {
    "person_address_history": ("address_sha256",),
    "org_identity_people": ("address_sha256",),
    "discussion_turns": ("participants", "person_keys"),
    "entity_pairs": ("person_keys",),
    "decision_sources": ("speaker_keys",),
    "speaker_suppressions": ("email_sha256", "title_token_sha256", "form_sha256"),
    "erasure_requests": ("scope_value",),
    "speaker_erasure_items": ("value", "kind"),
}


def _rows(
    store: Store, org: str, table: str, columns: str, where: str = "1", *, first: bool = False
) -> Iterator[tuple[Any, ...]]:
    from server.cli.consolidate_ch import FRESH_READS

    src, database = store
    with src.query_row_block_stream(
        f"SELECT {columns} FROM {move_ch.quoted(database)}.{table} "
        f"WHERE org = {{org:String}} AND ({where})" + (" LIMIT 1" if first else ""),
        parameters={"org": org},
        settings={**FRESH_READS, "max_block_size": 4096},
    ) as blocks:
        for block in blocks:
            yield from block


def _entity_key(store: Store, reseal: Reseal | None) -> bytes:
    """Open an existing key only. A dry run must not draw one in either store."""
    from server.cli.consolidate_ch import FRESH_READS
    from server.core.secrets_at_rest import unseal
    from server.memory.app.entity_key import KEY

    ch, database = store
    found = ch.query(
        f"SELECT sealed FROM {move_ch.quoted(database)}.entity_hash_key FINAL WHERE id = 0",
        settings=dict(FRESH_READS),
    ).result_rows
    sealed = found[0][0] if len(found) == 1 else ""
    if reseal and sealed:
        sealed = reseal(KEY.purpose, sealed)
    opened = unseal(KEY.purpose, sealed, warn=False) if sealed else ""
    if len(opened) == 2 * keyed_hash.ENTITY_KEY_BYTES:
        try:
            key = bytes.fromhex(opened)
        except ValueError:
            key = b""
        if len(key) == keyed_hash.ENTITY_KEY_BYTES:
            return key
    raise move_ch.MoveRefused("both deployments must have a readable entity hash key")


def _participants(raw: str) -> list[dict[str, Any]]:
    try:
        people = json.loads(raw)
    except (ValueError, RecursionError):
        people = None
    if not isinstance(people, list) or not all(isinstance(p, dict) for p in people):
        raise move_ch.MoveRefused("discussion_turns: malformed participants")
    return people


def _roster(path: Path) -> Iterator[str]:
    """A local directory export. Keep the addresses and file name out of diagnostics."""
    count = 0
    try:
        with path.open(encoding="utf-8-sig") as source:
            for line, raw in enumerate(source, 1):
                address = raw.strip()
                if not address:
                    continue
                local, _, domain = address.partition("@")
                if (
                    not local
                    or not domain
                    or "@" in domain
                    or any(c.isspace() or c in ",;<>" for c in address)
                    or account_address_refusal(address)
                ):
                    raise move_ch.MoveRefused(
                        f"--person-addresses-file: expected one email address on line {line}"
                    )
                count += 1
                yield address
    except (OSError, UnicodeError):
        raise move_ch.MoveRefused("--person-addresses-file: cannot read a UTF-8 file") from None
    if not count:
        raise move_ch.MoveRefused("--person-addresses-file: no addresses")


def _contacts(src: Store, org: str, *, referenced: set[str] | None = None) -> Iterator[str]:
    # Use the same verified account and alias rows as the directory. A
    # password account alone does not vouch for the address it names.
    verified = VERIFIED_EMAIL_SQL
    if src[1] != "loom":
        verified = verified.replace("loom.sso_links", f"{move_ch.quoted(src[1])}.sso_links")
    for table, column, where in (
        ("namespaces FINAL", "contact_email", f"active AND contact_email != '' AND {verified}"),
        ("person_aliases FINAL", "address", "state = 'verified'"),
    ):
        for (address,) in _rows(src, org, table, column, where):
            if address.strip() and not account_address_refusal(address.strip()):
                yield address
    for (email,) in _rows(src, org, "sso_links FINAL", "email", "linked = 1"):
        if email.strip():
            yield email

    def matches(address: str) -> bool:
        # An unproved address can translate an existing identifier. It never
        # establishes the account owner or changes the alias's verification.
        return bool(
            referenced
            and address.strip()
            and not account_address_refusal(address.strip())
            and person_hash.person_hash(org, "email", address) in referenced
        )

    if referenced:
        for table, column, predicate in (
            ("person_aliases FINAL", "address", "state = 'pending'"),
            (
                "namespaces FINAL",
                "contact_email",
                "active AND password_hash != '' AND contact_email != ''",
            ),
        ):
            for (address,) in _rows(src, org, table, column, predicate):
                if matches(address):
                    yield address
    for raw, keyed in _rows(
        src, org, "discussion_turns", "participants, notEmpty(person_keys)", "participants != '[]'"
    ):
        for p in _participants(raw):
            if not keyed and p.get("person_keys"):
                raise move_ch.MoveRefused("discussion_turns: participant keys missing from the row")
            email = p.get("email")
            if (
                isinstance(email, str)
                and email.strip()
                and (p.get("email_verified") is True or matches(email))
            ):
                yield email


@dataclass
class People:
    addresses: dict[str, str] = field(default_factory=dict, repr=False)
    keys: dict[str, str] = field(default_factory=dict, repr=False)
    titles: dict[str, str] = field(default_factory=dict, repr=False)
    forms: dict[str, str] = field(default_factory=dict, repr=False)
    previews: dict[str, tuple[list[str], str, str]] = field(default_factory=dict, repr=False)
    completed: set[str] = field(default_factory=set, repr=False)

    def add(self, org: str, target: str, email: str) -> None:
        h = person_hash.person_hash
        self.addresses[h(org, "email", email)] = h(target, "email", email)
        self.forms[h(org, "form", email)] = h(target, "form", email)
        for tokens in person_hash.title_token_sequences((), [email]):
            self.titles[person_hash.title_token_hash(org, tokens)] = person_hash.title_token_hash(
                target, tokens
            )

    def _directory(
        self, src: Store, org: str, target: str, addresses_file: Path | None
    ) -> dict[str, str]:
        """Only a completed receipt can vouch for a preview and its write-ahead copy."""
        from server.erasure.app.speaker_added import identifiers_digest

        wanted: dict[str, list[str]] = {}
        contacts: dict[str, str] = {}
        for rid, raw in _rows(
            src,
            org,
            "erasure_requests FINAL",
            "id, scope_value",
            "scope_type = 'speaker' AND status = 'completed'",
        ):
            scope = scopes.read_speaker_scope(raw)
            if not scope or not scope.hashed:
                continue
            self.completed.add(str(rid))
            contacts.update(dict.fromkeys(scope.emails, ""))
            if scope.preview_id:
                for key in (str(rid), scope.preview_id):
                    wanted[key] = sorted(scope.emails)
        referenced = set(contacts)
        for table in ("person_address_history", "org_identity_people"):
            referenced.update(h for (h,) in _rows(src, org, table, "address_sha256"))
        for (hashes,) in _rows(src, org, "speaker_suppressions", "email_sha256"):
            referenced.update(hashes)
        # An address missing from the directory may have only a keyed reference
        # left. Keep its two hashes for bind, never a new directory or account row.
        keyed_only = {}
        if addresses_file:
            for email in _roster(addresses_file):
                address = person_hash.person_hash(org, "email", email)
                if address not in referenced:
                    keyed_only[address] = person_hash.person_hash(target, "email", email)
                    continue
                self.add(org, target, email)
                if address in contacts:
                    contacts[address] = email
        for email in _contacts(src, org, referenced=referenced):
            self.add(org, target, email)
            address = person_hash.person_hash(org, "email", email)
            if address in contacts:
                contacts[address] = email
        for key, hashes in wanted.items():
            emails = [contacts[h] for h in hashes]
            if emails and all(emails):
                self.previews[key] = (
                    hashes,
                    identifiers_digest(org, emails, (), (), ()),
                    identifiers_digest(target, emails, (), (), ()),
                )
        return keyed_only

    def prepare(
        self,
        src: Store,
        dst: Store,
        org: str,
        target: str,
        reseal: Reseal | None,
        *,
        addresses_file: Path | None = None,
    ) -> None:
        """Check every physical row before claiming the name, including on a resumed pass."""
        keyed_only = self._directory(src, org, target, addresses_file)
        keyed = False
        for table, fields in COLUMNS.items():
            columns = fields
            where = "1"
            if table == "erasure_requests":
                columns = (*fields, "scope_type")
                where = "scope_type = 'speaker'"
            elif table == "speaker_erasure_items":
                columns = (*fields, "erasure_id")
            elif table in {"discussion_turns", "entity_pairs", "decision_sources"}:
                where = f"notEmpty({fields[-1]})"
            # The driver cannot read the key on an open stream over the same client.
            if not keyed and table in {"discussion_turns", "entity_pairs", "decision_sources"}:
                if list(_rows(src, org, table, "1", where, first=True)):
                    if reseal is None:
                        raise move_ch.MoveRefused("person keys require --source-secret-file")
                    old, new = _entity_key(src, reseal), _entity_key(dst, None)
                    self.bind(old, new, keyed_only)
                    if table == "discussion_turns":
                        self._participant_keys(src, org, target, old, new)
                    keyed = True
            for row in _rows(src, org, table, ", ".join(columns), where):
                self.translate(table, dict(zip(columns, row, strict=True)))

    def _participant_keys(self, src: Store, org: str, target: str, old: bytes, new: bytes) -> None:
        """A turn can carry the only record of an address. Check the participant's own
        keys before translating any rows, since an earlier turn may refer to it too.
        This match supplies no contact, title or suppression identifiers."""
        for (raw,) in _rows(src, org, "discussion_turns", "participants", "notEmpty(person_keys)"):
            for participant in _participants(raw):
                email = participant.get("email")
                keys = participant.get("person_keys")
                if (
                    not isinstance(keys, list)
                    or not keys
                    or not isinstance(email, str)
                    or not email.strip()
                    or account_address_refusal(email.strip())
                ):
                    continue
                before = person_hash.person_hash(org, "email", email)
                key = keyed_hash.person_key(before, entity_key=old)
                if key in keys and key not in self.keys:
                    after = person_hash.person_hash(target, "email", email)
                    self.keys[key] = keyed_hash.person_key(after, entity_key=new)

    def bind(self, old: bytes, new: bytes, keyed_only: dict[str, str] | None = None) -> None:
        self.keys = {
            keyed_hash.person_key(before, entity_key=old): keyed_hash.person_key(
                after, entity_key=new
            )
            for before, after in (self.addresses | (keyed_only or {})).items()
        }

    def translate(self, table: str, row: dict[str, Any]) -> None:
        """Repeat the same checks on the exact rows that are about to land."""
        try:
            if table in {"person_address_history", "org_identity_people"}:
                row["address_sha256"] = self.addresses[row["address_sha256"]]
            elif table == "discussion_turns":
                self._participants(row)
            elif table in {"entity_pairs", "decision_sources"}:
                field_name = COLUMNS[table][0]
                row[field_name] = sorted(self.keys[k] for k in row[field_name])
            elif table == "speaker_suppressions":
                if any(row.get(name) for name in OTHER_IDENTIFIERS):
                    raise ValueError
                for name, lookup in zip(
                    COLUMNS[table], (self.addresses, self.titles, self.forms), strict=True
                ):
                    row[name] = sorted(lookup[k] for k in row[name])
            elif table == "erasure_requests" and row["scope_type"] == "speaker":
                row["scope_value"] = self._receipt(row["scope_value"])
            elif table == "speaker_erasure_items":
                self._work_item(row)
        except KeyError:
            raise move_ch.MoveRefused(
                f"{table}: cannot translate every person identifier. Supply historical addresses "
                "with --person-addresses-file or keep the original org name"
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise move_ch.MoveRefused(
                f"{table}: cannot translate every person identifier. Keep the original org name"
            ) from None

    def _participants(self, row: dict[str, Any]) -> None:
        if not row["person_keys"] and row["participants"] == "[]":
            return
        participants = _participants(row["participants"])
        keys: set[str] = set()
        for p in participants:
            if "person_keys" in p:
                if not isinstance(p["person_keys"], list):
                    raise ValueError
                keys.update(p["person_keys"])
                p["person_keys"] = sorted(self.keys[k] for k in p["person_keys"])
        if sorted(keys) != list(row["person_keys"]):
            raise ValueError
        if keys:
            row["participants"] = json.dumps(participants)
            row["person_keys"] = sorted(self.keys[k] for k in keys)

    def _work_item(self, row: dict[str, Any]) -> None:
        """A preview can authorize a deletion even after a request completed.
        Archive both the original and the copy. A hold release still uses the
        completed saga's document list, including the erased document ids."""
        from server.erasure.store import speaker_items as items

        kind = row["kind"]
        rid = str(row["erasure_id"])
        preview = {
            items.PREVIEW_NAMESPACE,
            items.PREVIEW_PERSON,
            items.PREVIEW_PERSON_KEYS,
            items.PREVIEW_DOC,
            items.PREVIEW_RUNS,
            items.PREVIEW_DERIVED,
            items.PREVIEW_IDS,
            items.PREVIEW_IDENTIFIED,
            items.PREVIEW_ADDED,
        }
        if kind in preview:
            if rid in self.previews and kind in {
                items.PREVIEW_PERSON,
                items.PREVIEW_PERSON_KEYS,
                items.PREVIEW_NAMESPACE,
            }:
                row["value"] = self._preview(rid, kind, row["value"])
            row["kind"] = "archived_" + kind
            return
        if kind.removeprefix("archived_") in preview:
            return
        if rid not in self.completed or kind not in (*items.KINDS, "outside_judged", "derived"):
            raise ValueError
        if kind == "derived":
            value = json.loads(row["value"])
            if not isinstance(value, dict) or value.get("outside_runs"):
                raise ValueError

    def _preview(self, key: str, kind: str, raw: str) -> str:
        hashes, before, after = self.previews[key]
        value = json.loads(raw)
        if kind == "preview_person_keys" and value == {"keys": []}:
            return raw
        if kind == "preview_namespace" and isinstance(value, dict) and set(value) == {"at"}:
            return raw
        if (
            kind != "preview_person"
            or not isinstance(value, dict)
            or value["digest"] != before
            or value["emails"] != hashes
            or value["slack_ids"]
            or value["names"]
            or value["uids"]
            or not isinstance(value["forms"], dict)
            or any(v != "identifier" for v in value["forms"].values())
        ):
            raise ValueError
        value["digest"] = after
        value["emails"] = sorted(self.addresses[h] for h in hashes)
        value["forms"] = {self.forms[h]: v for h, v in value["forms"].items()}
        return json.dumps(value, sort_keys=True, separators=(",", ":"))

    def _receipt(self, raw: str) -> str:
        scope = scopes.parse_speaker_scope(raw)
        if (
            not scope.hashed
            or not scope.emails
            or scope.slack_user_ids
            or scope.speaker_names
            or scope.upstream_ids
            or scope.person_keys
            or scope.added_sha256
            or any(
                labels
                for d in (scope.selection, scope.narrowed)
                for docs in d.values()
                for labels in docs.values()
            )
        ):
            raise ValueError
        data = json.loads(raw)
        data["identifiers"]["emails"] = sorted(self.addresses[k] for k in scope.emails)
        data["title_tokens"] = sorted(self.titles[k] for k in scope.title_tokens)
        return json.dumps(data, sort_keys=True, separators=(",", ":"))
