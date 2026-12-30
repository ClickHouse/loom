"""A renamed contact must still match on the installation that receives it."""

from __future__ import annotations

import json
from argparse import Namespace

import pytest

from server.cli.consolidate_people import People
from server.cli.move_ch import MoveRefused
from server.core import keyed_hash
from server.erasure.domain import person_hash, scopes, speaker_match

EMAIL = "alex.reed@example.test"
OLD = b"a" * keyed_hash.ENTITY_KEY_BYTES
NEW = b"b" * keyed_hash.ENTITY_KEY_BYTES


def test_a_rename_plan_initializes_sealing_before_opening_person_keys(monkeypatch, tmp_path):
    from server.auth import sealing
    from server.cli import instance_absorb
    from server.core import secrets_at_rest

    events = []

    async def unwrap():
        events.append("unwrap")

    def plan(request):
        assert request.dry_run
        events.append("plan")
        return Namespace(landed=False)

    root = tmp_path / "source"
    root.write_text("test")
    monkeypatch.setattr(sealing, "configuration_refusal", lambda: None)
    monkeypatch.setattr(sealing, "unwrap_once", unwrap)
    monkeypatch.setattr(secrets_at_rest, "require_sealable", lambda: events.append("ready"))
    monkeypatch.setattr(instance_absorb, "absorb", plan)
    args = Namespace(
        abandon=None,
        from_clickhouse="http://source",
        from_postgres=None,
        orgs=["source"],
        as_org="target",
        wait_for_erasures=0,
        person_addresses_file=None,
        source_secret_file=root,
        live=False,
        dry_run=True,
    )
    assert instance_absorb.run_absorb(args) == 0
    assert events == ["unwrap", "ready", "plan"]


def _directory() -> People:
    people = People()
    people.add("source", "target", EMAIL)
    people.bind(OLD, NEW)
    return people


def test_unkeyed_participant_text_cannot_trigger_a_key_lookup(monkeypatch):
    from server.cli import consolidate_people

    def rows(src, org, table, columns, where="1", *, first=False):
        if table == "discussion_turns" and columns.startswith("participants, notEmpty"):
            yield json.dumps([{"email": "person_keys@example.test"}]), False
        if table == "discussion_turns" and first:
            assert where == "notEmpty(person_keys)"

    monkeypatch.setattr(consolidate_people, "_rows", rows)
    people = People()
    people.prepare((None, "a"), (None, "b"), "src", "dst", None)
    assert not people.addresses and not people.keys


def _receipt(org: str, identifiers: dict[str, list[str]]) -> str:
    scope = scopes.parse_speaker_scope(
        json.dumps({"namespaces": ["docs"], "identifiers": identifiers})
    )
    return scopes.hash_speaker_scope(
        org, scope, preview_sha256="", narrowed={}, decisions_reach="scope"
    )


def test_email_erasure_still_matches_the_contact_and_titles_after_a_rename() -> None:
    people = _directory()
    h = person_hash.person_hash("source", "email", EMAIL)
    entry = {
        "email_sha256": [h],
        "slack_id_sha256": [],
        "name_sha256": [],
        "form_sha256": [person_hash.person_hash("source", "form", EMAIL)],
        "title_token_sha256": list(person_hash.title_token_hashes("source", [], [EMAIL])),
    }
    people.translate("speaker_suppressions", entry)
    person = speaker_match.HashedPerson.of_entry("target", entry)
    assert person.has_email(EMAIL)
    assert not person.has_email("other@example.test")
    assert person.title_tokens == person_hash.title_token_hashes("target", [], [EMAIL])
    assert entry["form_sha256"] == [person_hash.person_hash("target", "form", EMAIL)]
    ids = {"emails": [EMAIL]}
    receipt = {"scope_type": "speaker", "scope_value": _receipt("source", ids)}
    people.translate("erasure_requests", receipt)
    assert receipt["scope_value"] == _receipt("target", ids)
    for table in ("person_address_history", "org_identity_people"):
        row = {"address_sha256": h}
        people.translate(table, row)
        assert row["address_sha256"] == person_hash.person_hash("target", "email", EMAIL)


def test_participants_and_their_references_follow_the_same_key() -> None:
    people = _directory()
    old = keyed_hash.person_key(person_hash.person_hash("source", "email", EMAIL), entity_key=OLD)
    new = keyed_hash.person_key(person_hash.person_hash("target", "email", EMAIL), entity_key=NEW)
    participant = {"email": EMAIL, "email_verified": True, "person_keys": [old]}
    row = {"person_keys": [old], "participants": json.dumps([participant])}
    people.translate("discussion_turns", row)
    assert row["person_keys"] == [new]
    assert json.loads(str(row["participants"])) == [{**participant, "person_keys": [new]}]
    for table, column in (("entity_pairs", "person_keys"), ("decision_sources", "speaker_keys")):
        ref = {column: [old]}
        people.translate(table, ref)
        assert ref[column] == [new]
    assert EMAIL not in repr(people)
    assert old not in repr(people)


@pytest.mark.parametrize(
    "table,row",
    [
        ("discussion_turns", {"participants": "[]", "person_keys": ["unmatched"]}),
        ("discussion_turns", {"participants": "bad", "person_keys": ["unmatched"]}),
        ("entity_pairs", {"person_keys": ["unknown"]}),
        ("decision_sources", {"speaker_keys": ["unknown"]}),
        ("org_identity_people", {"address_sha256": "unknown"}),
        ("person_address_history", {"address_sha256": "unknown"}),
        ("speaker_suppressions", {"email_sha256": ["unknown"]}),
        ("erasure_requests", {"scope_type": "speaker", "scope_value": "bad"}),
    ],
)
def test_an_unknown_or_changed_contact_refuses_the_pass(table, row) -> None:
    with pytest.raises(MoveRefused, match=table):
        _directory().translate(table, row)


def test_an_email_match_alone_cannot_move_a_scope_that_also_holds_a_name() -> None:
    receipt = _receipt("source", {"emails": [EMAIL], "speaker_names": ["Alex Reed"]})
    with pytest.raises(MoveRefused, match="erasure_requests"):
        _directory().translate(
            "erasure_requests", {"scope_type": "speaker", "scope_value": receipt}
        )


def test_rename_checks_the_completed_preview_and_its_copy_before_staging(monkeypatch) -> None:
    from server.cli import consolidate_people
    from server.core.datetimes import naive_utc_now
    from server.erasure.app import speaker_added

    preview = "eaf8dd5e-0000-4000-a000-000000000001"
    erasure = "eaf8dd5e-0000-4000-a000-000000000002"
    at = naive_utc_now()
    receipt = json.loads(_receipt("source", {"emails": [EMAIL]}))
    receipt["preview_id"] = preview
    raw = json.dumps(receipt)

    def person_record(org: str):
        form = person_hash.person_hash(org, "form", EMAIL)
        return speaker_added.PersonRecord(
            at,
            speaker_added.identifiers_digest(org, [EMAIL], (), (), ()),
            speaker_match.HashedPerson.of_scope(
                org, scopes.parse_speaker_scope(_receipt(org, {"emails": [EMAIL]}))
            ),
            {form: "identifier"},
            {"docs": "part"},
        ).item()[3]

    metadata = [
        (json.dumps({"at": at.isoformat()}), "preview_namespace", preview),
        ('{"keys":[]}', "preview_person_keys", preview),
        (person_record("source"), "preview_person", preview),
        (json.dumps({"at": at.isoformat()}), "preview_namespace", erasure),
        (person_record("source"), "preview_person", erasure),
    ]

    def rows(src, org, table, columns, where="1", *, first=False):
        return iter(
            {
                "erasure_requests FINAL": [(erasure, raw)],
                "sso_links FINAL": [(EMAIL,)],
                "erasure_requests": [(raw, "speaker")],
                "speaker_erasure_items": metadata,
            }.get(table, [])
        )

    monkeypatch.setattr(consolidate_people, "_rows", rows)
    people = People()
    people.prepare((None, "a"), (None, "b"), "source", "target", None)
    for key in (preview, erasure):
        row = {"erasure_id": key, "kind": "preview_person", "value": person_record("source")}
        people.translate("speaker_erasure_items", row)
        assert row["kind"] == "archived_preview_person"
        assert json.loads(row["value"]) == json.loads(person_record("target"))
    for kind in ["held", "decision", "erased", "document", "deleted"]:
        work = {"erasure_id": erasure, "kind": kind, "value": '{"doc_id":"original"}'}
        people.translate("speaker_erasure_items", work)
        assert work == {"erasure_id": erasure, "kind": kind, "value": '{"doc_id":"original"}'}
    for kind, value, key in [
        ("preview_person_keys", '{"keys":["unknown"]}', preview),
        ("preview_person", person_record("target"), erasure),
        ("held", "{}", "unconfirmed"),
        ("unknown", "{}", erasure),
        ("derived", "[]", erasure),
        ("derived", '{"outside_runs":["unknown"]}', erasure),
    ]:
        metadata.append((value, kind, key))
        with pytest.raises(MoveRefused, match="speaker_erasure_items"):
            People().prepare((None, "a"), (None, "b"), "source", "target", None)
        metadata.pop()


def test_verified_accounts_and_aliases_can_supply_contact_history(monkeypatch):
    from server.cli import consolidate_people
    from server.core.grant_sql import VERIFIED_EMAIL_SQL

    def rows(src, org, table, columns, where="1", *, first=False):
        if table == "namespaces FINAL":
            assert VERIFIED_EMAIL_SQL in where and "active" in where
            yield (EMAIL,)
        if table == "person_aliases FINAL":
            assert "state = 'verified'" in where
            yield ("other@example.test",)

    monkeypatch.setattr(consolidate_people, "_rows", rows)
    assert set(consolidate_people._contacts((None, "loom"), "source")) == {
        EMAIL,
        "other@example.test",
    }


@pytest.mark.parametrize("origin", ["person_aliases FINAL", "namespaces FINAL", "discussion_turns"])
def test_an_unverified_address_can_only_rekey_an_existing_identifier(origin, monkeypatch):
    from server.cli import consolidate_people

    before = person_hash.person_hash("source", "email", EMAIL)
    other = "unknown@example.test"

    def rows(src, org, table, columns, where="1", *, first=False):
        if table == origin:
            if table == "person_aliases FINAL" and "pending" in where:
                yield (EMAIL,)
                yield (other,)
            if table == "namespaces FINAL" and "password_hash !=" in where:
                yield (EMAIL,)
                yield (other,)
            if table == "discussion_turns" and columns.startswith("participants, notEmpty"):
                yield (
                    json.dumps([dict(email=e, email_verified=False) for e in (EMAIL, other)]),
                    False,
                )
        if table == "person_address_history":
            yield (before,)

    monkeypatch.setattr(consolidate_people, "_rows", rows)
    people = People()
    people.prepare((None, "loom"), (None, "loom"), "source", "target", None)
    assert people.addresses == {before: person_hash.person_hash("target", "email", EMAIL)}
    assert not people.keys
    with pytest.raises(MoveRefused):
        people.translate("org_identity_people", {"address_sha256": "unmatched"})


@pytest.mark.parametrize("email", [EMAIL, "", "other@example.test"])
def test_a_participants_own_key_can_confirm_an_address_for_rekeying_only(email, monkeypatch):
    from server.cli import consolidate_people

    before = keyed_hash.person_key(
        person_hash.person_hash("source", "email", EMAIL), entity_key=OLD
    )
    after = keyed_hash.person_key(person_hash.person_hash("target", "email", EMAIL), entity_key=NEW)
    participant = dict(email=email, email_verified=False, person_keys=[before])
    turns = [
        json.dumps([dict(person_keys=[before])]),
        json.dumps([participant, dict(email=EMAIL, email_verified=False, person_keys=[])]),
    ]

    def rows(src, org, table, columns, where="1", *, first=False):
        if table == "discussion_turns":
            if first:
                yield (1,)
                return
            for raw in turns:
                if columns == "participants":
                    yield (raw,)
                elif columns.endswith("notEmpty(person_keys)"):
                    yield raw, True
                else:
                    yield raw, [before]
        elif table in ("entity_pairs", "decision_sources"):
            yield ([before],)

    monkeypatch.setattr(consolidate_people, "_rows", rows)
    monkeypatch.setattr(consolidate_people, "_entity_key", lambda store, seal: OLD if seal else NEW)
    people = People()
    args = ((None, "loom"), (None, "loom"), "source", "target", lambda purpose, value: value)
    if email != EMAIL:
        with pytest.raises(MoveRefused, match="cannot translate"):
            people.prepare(*args)
        return
    people.prepare(*args)
    assert people.keys == {before: after}
    assert not people.addresses and not people.titles and not people.forms
    row = {"participants": turns[1], "person_keys": [before]}
    people.translate("discussion_turns", row)
    assert json.loads(row["participants"])[0] == dict(participant, person_keys=[after])
    assert row["person_keys"] == [after]


def test_a_historical_address_matches_only_its_own_stored_identifiers(monkeypatch, tmp_path):
    from server.cli import consolidate_people

    before = person_hash.person_hash("source", "email", EMAIL)
    after = person_hash.person_hash("target", "email", EMAIL)
    other = "retired@corp"
    old = keyed_hash.person_key(person_hash.person_hash("source", "email", other), entity_key=OLD)
    new = keyed_hash.person_key(person_hash.person_hash("target", "email", other), entity_key=NEW)

    def rows(src, org, table, columns, where="1", *, first=False):
        if table == "person_address_history":
            yield (before,)
        if table == "entity_pairs":
            yield (1,) if first else ([old],)

    monkeypatch.setattr(consolidate_people, "_rows", rows)
    monkeypatch.setattr(consolidate_people, "_entity_key", lambda store, seal: OLD if seal else NEW)
    path = tmp_path / "directory"
    args = ((None, "loom"), (None, "loom"), "source", "target", lambda purpose, value: value)
    path.write_text(EMAIL)
    with pytest.raises(MoveRefused, match="entity_pairs.*--person-addresses-file"):
        People().prepare(*args, addresses_file=path)
    path.write_text(f"\n{EMAIL}\n{other}\n{EMAIL}\n")
    people = People()
    people.prepare(*args, addresses_file=path)
    assert people.addresses == {before: after}
    assert people.keys[old] == new
    assert EMAIL not in repr(people) and other not in repr(people)
    with pytest.raises(MoveRefused):
        people.translate("decision_sources", {"speaker_keys": ["unknown"]})


@pytest.mark.parametrize(
    "data", [None, b"", b"\xff", b"bad address", b"one@example.test,two@example.test"]
)
def test_a_bad_directory_file_names_no_address_or_path(tmp_path, data):
    from server.cli import consolidate_people

    path = tmp_path / EMAIL
    if data is not None:
        path.write_bytes(data)
    with pytest.raises(MoveRefused, match="--person-addresses-file") as caught:
        list(consolidate_people._roster(path))
    assert "@" not in str(caught.value)
    assert "bad address" not in str(caught.value)


def test_a_renamed_preview_keeps_its_evidence_but_cannot_authorize_another_request():
    people = _directory()
    for kind in (
        "preview_namespace",
        "preview_person",
        "preview_runs",
        "preview_doc",
        "preview_derived",
    ):
        row = {"erasure_id": "old", "kind": kind, "value": "historical evidence"}
        people.translate("speaker_erasure_items", row)
        assert row == {
            "erasure_id": "old",
            "kind": "archived_" + kind,
            "value": "historical evidence",
        }
        people.translate("speaker_erasure_items", row)
        assert row["kind"] == "archived_" + kind
