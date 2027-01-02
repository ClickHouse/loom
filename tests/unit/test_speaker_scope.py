"""The speaker scope: its request form (clear identifiers), its stored form (hashed) and
the fence form a ledger read builds, and what each answers the fences and the pages."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.erasure.domain import scopes
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.speaker_match import HashedPerson, label_hash
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH

PREVIEW_ID = "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20"
_REQUEST: dict[str, Any] = {
    "preview_id": PREVIEW_ID,
    "namespaces": ["eng", "support"],
    "identifiers": {
        "emails": ["ana@acme.com"],
        "slack_user_ids": ["U0123"],
        "speaker_names": ["Ana Ruiz", "Ana R."],
    },
    "selection": {"eng": {"kb://eng/m1": ["Ana Ruiz"], "kb://eng/m2": []}},
    "titles": {"eng": {"kb://eng/m1": "retitle"}},
    "include_naming_decisions": False,
    "retitle_later": True,
}


def _request(**changes: Any) -> str:
    return json.dumps({**_REQUEST, **changes})


def _stored(reach: scopes.DecisionReach = "scope", **changes: Any) -> str:
    return scopes.hash_speaker_scope(
        "o",
        scopes.parse_speaker_scope(_request(**changes)),
        preview_sha256="b" * 64,
        narrowed={"eng": {"kb://eng/m1": [label_hash("o", "Ana Ruiz")]}},
        decisions_reach=reach,
    )


def test_the_request_form_parses_clear() -> None:
    scope = scopes.parse_speaker_scope(_request())
    assert not scope.hashed
    assert scope.namespaces == ("eng", "support")
    assert scope.emails == ("ana@acme.com",)
    assert scope.selection["eng"]["kb://eng/m2"] == ()
    assert scope.preview_id == PREVIEW_ID
    assert scope.retitle_later


def test_the_stored_form_parses_hashed_and_holds_no_clear_identifier() -> None:
    stored = _stored()
    for clear in ("ana@acme.com", "U0123", "Ana Ruiz", "Ana R."):
        assert clear not in stored
    scope = scopes.parse_speaker_scope(stored)
    assert scope.hashed
    assert scope.preview_sha256 == "b" * 64
    assert scope.preview_id == PREVIEW_ID
    assert scope.narrowed["eng"]["kb://eng/m1"] == (label_hash("o", "Ana Ruiz"),)
    assert len(scope.speaker_names) == 2
    assert scope.title_tokens


def test_the_ids_found_by_identity_join_the_stored_ids_of_their_kind_sorted_once() -> None:
    """Fails when a found id is stored beside the request's of another kind, in another
    order or twice, so one person's erasure fences differ by how the id was found, or when
    no found id changes the stored text."""
    given = person_hash("o", "slack_id", "U0123")
    member = [person_hash("o", "slack_id", "W0999"), given]
    uid = [person_hash("o", "uid", "linear:a0000001-aaaa-4aaa-8aaa-000000000001")]

    def stored(found: scopes.IdentifiedHashes | None = None) -> str:
        return scopes.hash_speaker_scope(
            "o",
            scopes.parse_speaker_scope(_request()),
            preview_sha256="b" * 64,
            narrowed={},
            decisions_reach="scope",
            **({} if found is None else {"identified": found}),
        )

    both = stored(scopes.IdentifiedHashes(frozenset(member), frozenset(uid)))
    scope = scopes.parse_speaker_scope(both)
    assert (scope.slack_user_ids, scope.upstream_ids) == (tuple(sorted(member)), tuple(uid))
    assert stored(scopes.IdentifiedHashes()) == stored()
    assert "upstream_ids" not in json.loads(stored())["identifiers"]
    assert "W0999" not in both and "a0000001" not in both


@pytest.mark.parametrize(
    "changes",
    [
        {"include_mentions": True},  # the field is include_naming_decisions
        {"namespaces": ["*"]},
        {"namespaces": [f"n{i}" for i in range(scopes.MAX_SPEAKER_NAMESPACES + 1)]},
        {"namespaces": []},
        {"selection": {"sales": {"kb://sales/m": []}}},
        {"preview_id": "not-an-id"},
        {"preview_id": PREVIEW_ID.upper()},
        {"titles": {"eng": {"kb://eng/m1": "rename"}}},
        {"identifiers": {"emails": ["no-at-sign"]}},
        {"identifiers": {"slack_user_ids": ["x123"]}},
        {"identifiers": {}},
        {"v": "speaker:v0"},
        {"identifiers": {"speaker_names": ["\u3000 "]}},  # a name that normalizes to blank
        {"selection": {"eng": {"kb://eng/m1": ["  "]}}},
        {"person_keys": ["k1"]},  # only the server stores them, from the preview's record
    ],
)
def test_a_shape_outside_the_wire_contract_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError) as err:
        scopes.parse_speaker_scope(_request(**changes))
    assert "ana@acme.com" not in str(err.value)


def test_an_earlier_releases_turns_are_accepted_unread_and_named_ignored() -> None:
    value = _request(preview_turns={"eng": {"kb://eng/m1": ["not a hash"]}})
    assert scopes.parse_speaker_scope(value) == scopes.parse_speaker_scope(_request())
    assert scopes.names_ignored_keys(value) == ["preview_turns"]
    assert scopes.names_ignored_keys(_request()) == []
    assert scopes.names_ignored_keys("not json") == []


def test_the_stored_form_keeps_the_added_rows_hash_only_when_there_is_one() -> None:
    scope = scopes.parse_speaker_scope(_request())

    def stored(added_sha256: str) -> str:
        return scopes.hash_speaker_scope(
            "o",
            scope,
            preview_sha256="b" * 64,
            narrowed={},
            decisions_reach="scope",
            added_sha256=added_sha256,
        )

    assert "added_sha256" not in json.loads(stored(""))
    assert scopes.parse_speaker_scope(stored("c" * 64)).added_sha256 == "c" * 64
    forged = {**json.loads(stored("")), "added_sha256": "not a hash"}
    with pytest.raises(ValueError, match="added_sha256"):
        scopes.parse_speaker_scope(json.dumps(forged))


def test_the_stored_form_keeps_the_person_keys_whenever_given() -> None:
    """Sorted and distinct, [] included; a scope stored without them, as a build before
    them did, parses as None, which its decision step tells from []."""
    scope = scopes.parse_speaker_scope(_request())

    def stored(person_keys: list[str] | None) -> str:
        return scopes.hash_speaker_scope(
            "o",
            scope,
            preview_sha256="b" * 64,
            narrowed={},
            decisions_reach="scope",
            person_keys=person_keys,
        )

    assert scopes.parse_speaker_scope(stored(["k2", "k1", "k1"])).person_keys == ("k1", "k2")
    assert json.loads(stored(["k2", "k1", "k1"]))["person_keys"] == ["k1", "k2"]
    assert json.loads(stored([]))["person_keys"] == []
    assert scopes.parse_speaker_scope(stored([])).person_keys == ()
    assert "person_keys" not in json.loads(stored(None))
    assert scopes.parse_speaker_scope(stored(None)).person_keys is None


def test_the_stored_form_keeps_the_shard_keys_whenever_given() -> None:
    """The HMACs a content shard keeps of the person's speaker keys: sorted and distinct, []
    included; None when the confirmation made none. A request cannot carry them, and a
    stored one holds 64-hex values only."""
    scope = scopes.parse_speaker_scope(_request())
    a, b = "a" * 64, "b" * 64

    def stored(shard_keys: list[str] | None) -> str:
        return scopes.hash_speaker_scope(
            "o",
            scope,
            preview_sha256="b" * 64,
            narrowed={},
            decisions_reach="scope",
            shard_keys=shard_keys,
        )

    assert scopes.parse_speaker_scope(stored([b, a, a])).shard_keys == (a, b)
    assert json.loads(stored([]))["shard_keys"] == []
    assert scopes.parse_speaker_scope(stored([])).shard_keys == ()
    assert "shard_keys" not in json.loads(stored(None))
    assert scopes.parse_speaker_scope(stored(None)).shard_keys is None
    forged = {**json.loads(stored([])), "shard_keys": ["email:ana@acme.com"]}
    with pytest.raises(ValueError, match="shard_keys"):
        scopes.parse_speaker_scope(json.dumps(forged))
    with pytest.raises(ValueError, match="unknown keys"):
        scopes.parse_speaker_scope(_request(shard_keys=[a]))


def test_a_scope_an_earlier_build_stored_parses_with_no_preview_id() -> None:
    parsed = json.loads(_stored())
    del parsed["preview_id"]
    scope = scopes.parse_speaker_scope(json.dumps(parsed))
    assert scope.hashed and scope.preview_id == ""
    assert scope.selection["eng"]["kb://eng/m2"] == ()


def test_the_summary_counts_identifiers_and_names_no_one() -> None:
    summary = json.loads(scopes.speaker_summary(_stored()))
    assert summary == {
        "namespaces": ["eng", "support"],
        "identifiers": {"emails": 1, "slack_user_ids": 1, "speaker_names": 2},
    }
    assert scopes.shown_scope("speaker", _stored()) == scopes.speaker_summary(_stored())
    assert scopes.speaker_summary("not json") == "{}"


def test_a_speaker_scope_fences_documents_of_its_namespaces_only() -> None:
    for reach in ("scope", "org"):
        stored = _stored(reach)
        assert scopes.may_cover_documents("speaker", stored, "eng")
        assert not scopes.may_cover_documents("speaker", stored, "sales")
        assert not scopes.may_cover("speaker", stored, "eng")
        assert not scopes.may_cover_intake("speaker", stored, "eng", {"s1"})
        assert scopes.names_namespace("speaker", stored, "eng") is None
    # An unreadable value fences every namespace's documents.
    assert scopes.may_cover_documents("speaker", "not json", "sales")


def _fence_form(stored: str) -> str:
    """What `ledger_sql.FENCE_SCOPE_VALUE` builds: the raw namespaces, reach and mirror
    lines, `{}` for none."""
    parsed = json.loads(stored)
    return (
        '{"v":"speaker:fence","namespaces":'
        + json.dumps(parsed["namespaces"])
        + ',"decisions_reach":'
        + json.dumps(parsed["decisions_reach"])
        + ',"mirrors":'
        + json.dumps(parsed.get("mirrors", {}))
        + "}"
    )


def test_the_fence_of_a_stored_scope_and_of_its_fence_form_agree() -> None:
    stored = _stored("org")
    fence = scopes.speaker_fence_of(stored)
    assert fence == scopes.SpeakerFence(("eng", "support"), "org")
    assert scopes.speaker_fence_of(_fence_form(stored)) == fence
    for selection_key in ("selection", "narrowed", "preview_turns"):
        assert selection_key not in _fence_form(stored)


MIRROR, LEFT = "acl-0123456789abcdef0123abcd", "acl-fedcba9876543210fedcabcd"


def test_a_speaker_fence_covers_the_documents_of_each_mirror_it_includes() -> None:
    """Fails when a restore, a move or an originals switch in an included mirror does not
    wait for the saga that rewrites its copies, or one in a left mirror does."""
    stored = _stored(mirrors={MIRROR: "include", LEFT: "leave"})
    for value in (stored, _fence_form(stored)):
        fence = scopes.speaker_fence_of(value)
        assert fence == scopes.SpeakerFence(("eng", "support"), "scope", (MIRROR,))
        assert scopes.may_cover_documents("speaker", value, MIRROR)
        assert not scopes.may_cover_documents("speaker", value, LEFT)
    # A mirror line that is no mirror's name fences every namespace.
    broken = _fence_form(stored).replace(MIRROR, "eng-copy")
    assert scopes.may_cover_documents("speaker", broken, LEFT)


def test_a_speaker_scope_fences_the_mention_links_its_entity_step_reaches() -> None:
    """Fails when the link target check pass writes a check row back after a speaker
    erasure's entity step deleted its link: an org-wide confirmation reaches every
    namespace, a namespace admin's its scope's namespaces and the mirrors it includes."""
    org_wide = _stored("org")
    scoped = _stored(mirrors={MIRROR: "include", LEFT: "leave"})
    for value in (org_wide, _fence_form(org_wide)):
        assert scopes.may_cover_links("speaker", value, "sales")
        assert not scopes.may_cover("speaker", value, "sales")
    for value in (scoped, _fence_form(scoped)):
        assert scopes.may_cover_links("speaker", value, "eng")
        assert not scopes.may_cover_links("speaker", value, "sales")
        assert scopes.may_cover_links("speaker", value, MIRROR)
        assert not scopes.may_cover_links("speaker", value, LEFT)
    # An unreadable value fences every namespace's links; any other scope answers as
    # `may_cover` does.
    assert scopes.may_cover_links("speaker", "not json", "sales")
    assert scopes.may_cover_links("user_id", "ada", "sales")
    assert scopes.may_cover_links("namespace", "eng", "eng")
    assert not scopes.may_cover_links("namespace", "eng", "sales")


def test_a_stored_scope_says_it_reads_an_included_mirror_by_every_version() -> None:
    """Fails when a scope that includes a mirror is stored without the key a build before
    MIRROR_VERSIONS_MIGRATION refuses, or one with no included mirror carries it."""
    assert json.loads(_stored(mirrors={MIRROR: "include"}))["mirror_versions"] is True
    for value in (_stored(), _stored(mirrors={LEFT: "leave"})):
        assert "mirror_versions" not in json.loads(value)
    with pytest.raises(ValueError):
        scopes.parse_speaker_scope(_with(_stored(mirrors={MIRROR: "include"}), mirror_versions=1))


def test_every_stored_scope_says_it_reads_the_versions_below_the_heads() -> None:
    """Fails when a scope is stored without the key a build before SCOPE_VERSIONS_MIGRATION
    refuses, when one an earlier build stored without it no longer parses, or when the key
    parses with any value but true or in a request."""
    for value in (_stored(), _stored(mirrors={MIRROR: "include"})):
        assert json.loads(value)["scope_versions"] is True
    earlier = json.loads(_stored())
    del earlier["scope_versions"]
    assert scopes.parse_speaker_scope(json.dumps(earlier)).namespaces == ("eng", "support")
    for value in (_with(_stored(), scope_versions=1), _request(scope_versions=True)):
        with pytest.raises(ValueError):
            scopes.parse_speaker_scope(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not json",
        _request(),  # a request form is never a fence
        '{"v":"speaker:fence","namespaces":["eng"],"decisions_reach":"all"}',
        '{"v":"speaker:fence","namespaces":[],"decisions_reach":"scope"}',
    ],
)
def test_an_unreadable_fence_raises(value: str) -> None:
    with pytest.raises(ValueError):
        scopes.speaker_fence_of(value)


@pytest.mark.parametrize("field", ["selection", "narrowed", "title_tokens"])
def test_a_stored_scope_holding_a_clear_name_is_refused(field: str) -> None:
    parsed = json.loads(_stored())
    if field == "title_tokens":
        parsed[field] = ["ana"]
    else:
        parsed[field] = {"eng": {"kb://eng/m1": ["Ana Ruiz"]}}
    with pytest.raises(ValueError):
        scopes.parse_speaker_scope(json.dumps(parsed))


def test_an_unreadable_speaker_scope_announces_every_namespace() -> None:
    from server.erasure.app.saga import _erased_namespaces

    assert _erased_namespaces("speaker", _stored()) == ["eng", "support"]
    assert _erased_namespaces("speaker", "not json") is None


# Fails when a confirmation hashes the person apart from the stored scope a saga reads.
def test_a_requests_person_is_hashed_as_its_stored_scope_names_them() -> None:
    clear = HashedPerson.of_request("o", scopes.parse_speaker_scope(_request()))
    held = HashedPerson.of_scope("o", scopes.parse_speaker_scope(_stored()))
    assert (clear.emails, clear.slack_ids, clear.names) == (held.emails, held.slack_ids, held.names)
    assert held.selection_key("Ana R.") == label_hash("o", "Ana R.") != ""


def _with(value: str, **changes: Any) -> str:
    return json.dumps({**json.loads(value), **changes})


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_ledgers_namespaces_are_read_only_where_the_parser_reads_the_scope() -> None:
    """`SPEAKER_SCOPE_NAMESPACES` names a scope's namespaces exactly where
    `parse_speaker_scope` accepts its shape, version, keys, namespaces and identifier
    kinds, and none elsewhere: a scope a later build wrote with a key, an identifier kind
    or a version this one does not know names none, as the parser refuses it."""
    stored, request = _stored(), _request()
    most = ["eng", *(f"n{i}" for i in range(scopes.MAX_SPEAKER_NAMESPACES - 1))]
    ids = _REQUEST["identifiers"]
    values = {
        "stored": stored,
        "request": request,
        "request ignoring preview_turns": _request(preview_turns=[]),
        "stored with an unknown key": _with(stored, added_later=True),
        "stored with a mirror included": _stored(mirrors={MIRROR: "include"}),
        "request with mirror_versions": _request(mirror_versions=True),
        "request with scope_versions": _request(scope_versions=True),
        "request with an unknown key": _request(added_later=True),
        "request with a stored key": _request(narrowed={}),
        "stored at an unknown version": _with(stored, v="speaker:v2"),
        "stored whose version is no string": _with(stored, v=1),
        "an array": json.dumps([_REQUEST]),
        "no JSON": '{"v": "speaker:v1", "namespaces": ',
        "no namespaces": json.dumps({k: v for k, v in _REQUEST.items() if k != "namespaces"}),
        "no namespace": _request(namespaces=[]),
        "a blank namespace": _request(namespaces=["eng", ""]),
        "stored with a blank namespace": _with(stored, namespaces=["eng", ""]),
        "every namespace": _request(namespaces=["eng", "*"]),
        "a namespace that is no string": _request(namespaces=["eng", 1]),
        "namespaces as a string": _request(namespaces="eng"),
        "namespaces as an object": _request(namespaces={"eng": "eng"}),
        "the most namespaces": _request(namespaces=most),
        "a namespace too many": _request(namespaces=[*most, "n_last"]),
        "an unknown identifier kind": _request(identifiers={**ids, "phone_numbers": ["1"]}),
        "stored with an unknown identifier kind": _with(
            stored, identifiers={**json.loads(stored)["identifiers"], "phone_numbers": []}
        ),
        "upstream ids": _request(identifiers={**ids, "upstream_ids": ["github:ana"]}),
        "identifiers that are no object": _request(identifiers=[]),
        "no identifiers": json.dumps({k: v for k, v in _REQUEST.items() if k != "identifiers"}),
    }
    rows = await LocalCH().query_all(
        f"SELECT name, {scopes.SPEAKER_SCOPE_NAMESPACES} AS namespaces"
        " FROM (SELECT tupleElement(p, 1) AS name, tupleElement(p, 2) AS scope_value"
        " FROM (SELECT arrayJoin({values:Array(Tuple(String, String))}) AS p))",
        {"values": list(values.items())},
    )
    read = {r["name"]: r["namespaces"] for r in rows}

    def parsed(value: str) -> list[str]:
        try:
            return list(scopes.parse_speaker_scope(value).namespaces)
        except ValueError:
            return []

    assert read == {name: parsed(value) for name, value in values.items()}
    assert read["stored"] == read["request"] == ["eng", "support"]
    assert read["stored with an unknown key"] == read["stored at an unknown version"] == []
    assert read["the most namespaces"] == most
    assert read["a namespace that is no string"] == read["a namespace too many"] == []
    assert read["an unknown identifier kind"] == read["no identifiers"] == []
    assert read["upstream ids"] == ["eng", "support"]
    assert read["stored with a mirror included"] == ["eng", "support"]
    assert read["request with mirror_versions"] == read["request with scope_versions"] == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_namespaces_a_scope_holds_are_read_alike_by_the_ledger_and_by_status() -> None:
    """`SPEAKER_SCOPE_HELD` and `SPEAKER_SCOPE_HELD_BY_PATH`, which the list's view terms
    read, and `held_speaker_namespaces`, which status hands `saga_view` for a scope the
    parser refuses, read the same namespaces from every value: those of a scope the parser
    accepts, those a refused scope's `namespaces` key holds, and none where that key is
    no non-empty array of strings, none empty or `*`."""
    stored = _stored()
    most = [f"n{i}" for i in range(scopes.MAX_SPEAKER_NAMESPACES + 1)]
    values = {
        "stored": stored,
        "request": _request(),
        "stored with an unknown key": _with(stored, added_later=True),
        "stored at an unknown version": _with(stored, v="speaker:v2"),
        "a refused scope naming a hidden namespace": _with(
            stored, added_later=True, namespaces=["eng", "vault"]
        ),
        "a namespace too many": _with(stored, namespaces=most),
        "a namespace named twice": _with(stored, added_later=True, namespaces=["eng", "eng"]),
        "an escaped namespace": '{"namespaces": ["\\u00e9ng", "q\\"o"]}',
        "no namespaces": json.dumps({k: v for k, v in _REQUEST.items() if k != "namespaces"}),
        "no namespace": _request(namespaces=[]),
        "a blank namespace": _with(stored, added_later=True, namespaces=["eng", ""]),
        "every namespace": _with(stored, added_later=True, namespaces=["eng", "*"]),
        "a namespace that is no string": _with(stored, added_later=True, namespaces=["eng", 1]),
        "namespaces as a string": _with(stored, added_later=True, namespaces="eng"),
        "namespaces as an object": _request(namespaces={"eng": "eng"}),
        "namespaces null": _request(namespaces=None),
        "namespaces below the top level": '{"x": {"namespaces": ["eng"]}}',
        "namespaces twice": '{"namespaces": ["eng"], "namespaces": ["vault"]}',
        "whitespace": ' { "namespaces" : [ "eng" ] } ',
        "NaN elsewhere": '{"namespaces": ["eng"], "x": NaN}',
        "an array": json.dumps([_REQUEST]),
        "no JSON": '{"namespaces": ["eng"]',
        "empty": "",
    }
    rows = await LocalCH().query_all(
        f"SELECT name, {scopes.SPEAKER_SCOPE_HELD} AS held,"
        f" {scopes.SPEAKER_SCOPE_HELD_BY_PATH} AS by_path"
        " FROM (SELECT tupleElement(p, 1) AS name, tupleElement(p, 2) AS scope_value"
        " FROM (SELECT arrayJoin({values:Array(Tuple(String, String))}) AS p))",
        {"values": list(values.items())},
    )
    read = {r["name"]: r["held"] for r in rows}

    assert read == {name: list(scopes.held_speaker_namespaces(v)) for name, v in values.items()}
    assert {r["name"]: r["by_path"] for r in rows} == read
    assert read["stored"] == list(scopes.parse_speaker_scope(stored).namespaces)
    assert read["request"] == list(scopes.parse_speaker_scope(_request()).namespaces)
    assert read["a refused scope naming a hidden namespace"] == ["eng", "vault"]
    assert read["a namespace too many"] == most
    assert read["an escaped namespace"] == ["éng", 'q"o']
    assert read["namespaces twice"] == ["eng"]
    assert read["a namespace that is no string"] == read["every namespace"] == []
    assert read["namespaces as a string"] == read["NaN elsewhere"] == read["no JSON"] == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_person_list_reads_a_scopes_emails_as_a_path_read_of_the_value_does() -> None:
    """`SPEAKER_SCOPE_EMAILS`, read from the one parse the list's other terms share, names
    the emails its path read (`SPEAKER_SCOPE_EMAILS_BY_PATH`, an org-wide admin's) names
    on every value, and the parser's emails where it accepts the scope."""
    stored, ids = _stored(), _REQUEST["identifiers"]
    values = {
        "stored": stored,
        "request": _request(),
        "stored at an unknown version": _with(stored, v="speaker:v2"),
        "an unknown identifier kind": _request(identifiers={**ids, "phone_numbers": ["1"]}),
        "no identifiers": json.dumps({k: v for k, v in _REQUEST.items() if k != "identifiers"}),
        "identifiers that are no object": _request(identifiers=[]),
        "emails as a string": _request(identifiers={**ids, "emails": "ana@acme.com"}),
        "an email that is no string": _request(identifiers={**ids, "emails": ["ana@acme.com", 7]}),
        "no email": _request(identifiers={**ids, "emails": []}),
        "escaped emails": '{"identifiers": {"emails": ["an\\u00e1@x", "q\\"o@x"]}}',
        "identifiers twice": '{"identifiers": {"emails": ["a@x"]}, "identifiers": {"emails": ["b@x"]}}',
        "identifiers below the top level": '{"x": {"identifiers": {"emails": ["a@x"]}}}',
        "an array": json.dumps([_REQUEST]),
        "no JSON": '{"identifiers": {"emails": ["a@x"]',
    }
    rows = await LocalCH().query_all(
        f"SELECT name, {scopes.SPEAKER_SCOPE_EMAILS} AS emails,"
        f" {scopes.SPEAKER_SCOPE_EMAILS_BY_PATH} AS path"
        " FROM (SELECT tupleElement(p, 1) AS name, tupleElement(p, 2) AS scope_value"
        " FROM (SELECT arrayJoin({values:Array(Tuple(String, String))}) AS p))",
        {"values": list(values.items())},
    )
    read = {r["name"]: r["emails"] for r in rows}

    assert read == {r["name"]: r["path"] for r in rows}
    assert read["stored"] == list(scopes.parse_speaker_scope(stored).emails) != []
    assert read["request"] == ["ana@acme.com"]
    assert read["escaped emails"] == ["aná@x", 'q"o@x']
    assert read["identifiers twice"] == ["a@x"]
    assert read["identifiers below the top level"] == read["no JSON"] == []
