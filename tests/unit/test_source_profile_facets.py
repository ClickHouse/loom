"""A source profile's facet rules: their rows, their class digest, the checks a profile's
facet rules pass, their compiled patterns, the facet rows a derive writes and replaces,
the dry run's facet values, and the counts in the sync state. A defect these fail on: a
default stored with its rule, a rule of a later build's kind deleted by an apply, a
refusal that names no rule, a pattern recompiled on every derive or one this build
cannot load failing the derive, the text scanned for code once a rule, a later build's
rule's values tombstoned, an unchanged item writing again, a value a changed rule no
longer gives left live, a preview that writes, and counts a mirrored source shows."""

from __future__ import annotations

import dataclasses
import json
import threading
from collections import Counter
from collections.abc import Mapping
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.app import facet_rules, item_links_write, source_profile, source_sync
from server.knowledge.domain import facets, hidden_text, reference_rules
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.facets import FacetInput, FacetResult, FacetValue
from server.knowledge.domain.item_links import DeriveInput, ItemRef, LinkTally
from server.knowledge.domain.source_profile import SourceProfile, StoredProfile
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    sync_of,
    sync_shown,
)
from server.knowledge.store import document_facets
from server.memory.app.log_once import LogOnce
from server.settings import settings
from tests.unit.source_profile_world import SOURCE, ProfileWorld
from tests.unit.source_profile_world import profile_world as profile_world  # the fixture
from tests.unit.test_item_links_write import NS, ORG, PERSON, Store, doc, stored
from tests.unit.test_item_links_write import links as links  # the fixture
from tests.unit.test_source_profile import _sampling, _ticket
from tests.unit.test_source_profile_extractors import _hiding

TEAM: dict[str, Any] = {
    "id": "team",
    "field": "team",
    "type": "enum",
    "values": ["Billing", "Search"],
    "rule": {"kind": "field", "path": "team"},
}
SEV: dict[str, Any] = {
    "id": "sev",
    "field": "severity",
    "type": "keyword",
    "rule": {"kind": "capture", "pattern": r"SEV-(?P<value>\d)"},
}
DOCS = KnowledgeSource(ORG, NS, "docs", "gdrive", "id-docs")


def _profile(**keys: Any) -> SourceProfile:
    return SourceProfile.model_validate(keys)


def _rows(p: SourceProfile, version: int = 1) -> list[dict[str, Any]]:
    return [
        {"kind": kind, "rule_id": rule_id, "value": json.dumps(value), "version": version}
        for kind, rule_id, value in profiles.encode(p, version, extra={})
    ]


# ---- the rows and the class digest ----


def test_facet_rules_are_stored_one_row_each_without_their_defaults() -> None:
    p = _profile(facets=[TEAM, SEV])
    rows = _rows(p, 2)
    values = {r["rule_id"]: json.loads(r["value"]) for r in rows}
    assert values["p_facet_team"] == {**TEAM, "position": 0}
    assert values["p_facet_sev"] == {**SEV, "position": 1}
    assert {r["kind"] for r in rows if r["rule_id"].startswith("p_facet_")} == {"facet"}
    back = profiles.decode(rows[::-1])
    assert back.profile == p and back.version == 2 and back.unread_facets == {}


def test_a_stored_rule_of_a_kind_this_build_does_not_read_is_kept_unread() -> None:
    later = {
        "id": "b",
        "field": "b",
        "type": "keyword",
        "rule": {"kind": "embedding"},
        "position": 1,
    }
    rows = [*_rows(_profile(facets=[TEAM])), _row("p_facet_b", later)]
    back = profiles.decode(rows)
    assert [r.id for r in back.profile.facets] == ["team"]
    assert back.unread_facets == {"p_facet_b": later}
    assert back.facet_positions == {"team": 0}


def _row(rule_id: str, value: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "facet", "rule_id": rule_id, "value": json.dumps(value), "version": 1}


async def test_an_apply_keeps_the_rows_of_rules_it_does_not_read(
    profile_world: ProfileWorld,
) -> None:
    profile_world.store(_profile(facets=[TEAM]), 1)
    later = {
        "id": "b",
        "field": "b",
        "type": "keyword",
        "rule": {"kind": "embedding"},
        "position": 0,
    }
    (row,) = [r for r in profile_world.rows if r["rule_id"] == "p_facet_team"]
    profile_world.rows.append({**row, "rule_id": "p_facet_b", "value": json.dumps(later)})
    answer = await source_profile.apply(SOURCE, _profile(facets=[SEV]))
    assert answer.changed
    values = profile_world.values()
    assert "p_facet_team" not in values  # a rule the change removed
    # the kept rule keeps its position, and the rule this build reads takes the next one
    assert values["p_facet_b"] == later and values["p_facet_sev"]["position"] == 1


def test_two_facet_rules_of_one_id_are_refused() -> None:
    with pytest.raises(ValueError, match="team"):
        _profile(facets=[TEAM, {**TEAM, "field": "other"}])


def test_the_derive_brings_the_facets_class_current_and_owns_no_link_for_it() -> None:
    assert profiles.FACETS_CLASS in item_links_write.derive_classes()
    assert item_links_write.owns_facets()
    facet_writer = [c for c in item_links_write._CONTRIBUTORS if c.digest_class == "facets"]
    assert [c.asserters for c in facet_writer] == [()]


def test_the_facets_class_follows_the_rules_and_trust() -> None:
    def digest(**keys: Any) -> str:
        return profiles.class_digests(_profile(**keys), [profiles.FACETS_CLASS])[
            profiles.FACETS_CLASS
        ]

    assert digest() == "" and digest(trust=[{"id": "own", "rule": "x"}]) == ""
    base = digest(facets=[TEAM])
    assert len(base) == 16
    assert digest(facets=[TEAM], links=[{"id": "f", "field": "f", "relation": "fixed_by"}]) == base
    assert digest(facets=[{**TEAM, "values": ["Billing"]}]) != base
    assert digest(facets=[TEAM, SEV]) != digest(facets=[SEV, TEAM])  # the order decides
    assert digest(facets=[TEAM], trust=[{"id": "own", "rule": "x"}]) != base


# ---- the checks a profile's facet rules pass ----


def _refused(**keys: Any) -> ValidationError:
    with pytest.raises(ValidationError) as e:
        source_profile.validate_facets(_profile(**keys))
    return e.value


@pytest.mark.parametrize(
    ("rules", "reason", "field"),
    [
        ([{**TEAM, "values": None}], "facet_enum_values", "profile.facets[0]"),
        ([TEAM, {**SEV, "field": "team"}], "facet_field_type", "profile.facets[1].type"),
        (
            [
                {
                    "id": "d",
                    "field": "d",
                    "type": "keyword",
                    "rule": {"kind": "derived", "op": "first_of", "inputs": ["team"]},
                },
                TEAM,
            ],
            "facet_derived_input",
            "profile.facets[0].rule.inputs",
        ),
        (
            [
                TEAM,
                {
                    "id": "d",
                    "field": "d",
                    "type": "duration",
                    "rule": {"kind": "derived", "op": "duration", "inputs": ["team", "team"]},
                },
            ],
            "facet_derived_input",
            "profile.facets[1].rule.inputs",
        ),
        (
            [{**SEV, "rule": {"kind": "capture", "pattern": "(?=SEV)"}}],
            "facet_pattern",
            "profile.facets[0].rule.pattern",
        ),
    ],
)
def test_each_facet_refusal_names_its_reason_and_rule(
    rules: list[dict[str, Any]], reason: str, field: str
) -> None:
    e = _refused(facets=rules)
    assert (e.extra["reason"], e.extra["field"]) == (reason, field)


def test_more_facet_rules_than_the_setting_allows_are_refused_with_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_facet_rules_per_source_max", 1)
    e = _refused(facets=[TEAM, SEV])
    assert (e.extra["reason"], e.extra["limit"]) == ("facet_rules_max", 1)
    assert "knowledge_facet_rules_per_source_max" in e.message


def test_more_rules_than_the_default_allows_are_refused() -> None:
    many = [{**TEAM, "id": f"r{i}", "field": f"f{i}"} for i in range(257)]
    assert _refused(facets=many).extra["reason"] == "facet_rules_max"


def test_a_duration_of_two_datetime_fields_and_a_valid_pattern_pass() -> None:
    opened = {
        "id": "o",
        "field": "opened",
        "type": "datetime",
        "rule": {"kind": "field", "path": "o"},
    }
    closed = {**opened, "id": "c", "field": "closed"}
    took = {
        "id": "t",
        "field": "took",
        "type": "duration",
        "rule": {"kind": "derived", "op": "duration", "inputs": ["opened", "closed"]},
    }
    source_profile.validate_facets(_profile(facets=[opened, closed, took, SEV, TEAM]))


# ---- the compiled patterns ----


async def _compiled(stored: StoredProfile) -> Mapping[str, Any]:
    """The facet rules of `stored` compiled for a derive of the source `docs`."""
    return await source_profile.compiled_facets(stored, org=ORG, namespace=NS, name="docs")


async def test_compiled_patterns_are_cached_by_the_class_digest_and_a_bad_one_is_left_out(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_profile._FACET_COMPILED.clear()
    monkeypatch.setattr(source_profile, "_FACETS_UNLOADABLE_LOGGED", LogOnce())
    good = StoredProfile(_profile(facets=[SEV, TEAM]), 1)
    first = await _compiled(good)
    assert list(first) == ["sev"]
    assert await _compiled(StoredProfile(good.profile, 2)) is first
    assert await _compiled(StoredProfile(_profile(facets=[TEAM]), 1)) == {}
    # a stored pattern this build cannot load (a later build's syntax) is skipped, logged
    # once per digest by the org and source that met it, as the extractors are
    bad = {**SEV, "id": "later", "rule": {"kind": "capture", "pattern": "(?=x)"}}
    stored_bad = StoredProfile(_profile(facets=[bad]), 1)
    for _ in range(2):  # the second past the cache's entry
        source_profile._FACET_COMPILED.clear()
        assert await _compiled(stored_bad) == {}
    logged = [
        r.getMessage() for r in caplog.records if "facet patterns not loaded" in r.getMessage()
    ]
    assert len(logged) == 1 and f"org={ORG} source={NS}/docs" in logged[0]
    assert "rules=later" in logged[0] and "(?=x)" not in caplog.text


async def test_facet_patterns_compile_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a check's or a derive's compile of the facet patterns runs on the event
    loop: up to `knowledge_facet_rules_per_source_max` compiles of milliseconds each."""
    loop_thread = threading.get_ident()
    compiled_on: list[int] = []
    real = source_profile.compile_caller_regex

    def counted(pattern: str, **kw: Any) -> Any:
        compiled_on.append(threading.get_ident())
        return real(pattern, **kw)

    monkeypatch.setattr(source_profile, "compile_caller_regex", counted)
    source_profile._FACET_COMPILED.clear()
    stored_profile = StoredProfile(_profile(facets=[SEV, TEAM]), 1)
    assert list(await _compiled(stored_profile)) == ["sev"]
    assert compiled_on and loop_thread not in compiled_on
    compiled_on.clear()
    await source_profile.validate_all(ORG, NS, stored_profile.profile, kind="web")
    assert compiled_on and loop_thread not in compiled_on


async def test_a_wave_compiles_each_pattern_and_map_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a path, label or title tag map's lookup is built for each item, or its
    entries tested one by one: every item would pay for each match of the map, up to
    32,768 of them, however few texts it holds."""
    compiled: list[str] = []
    real, real_lookup = source_profile.compile_caller_regex, facets.path_lookup
    real_map = facets.map_lookup

    def counted(pattern: str, **kw: Any) -> Any:
        compiled.append(pattern)
        return real(pattern, **kw)

    def counted_lookup(rule: facets.PathMapRule) -> facets.PathLookup:
        compiled.append(rule.entries[0].value)
        return real_lookup(rule)

    def counted_map(entries: Any) -> facets.MapLookup:
        compiled.append(entries[0].value)
        return real_map(entries)

    monkeypatch.setattr(source_profile, "compile_caller_regex", counted)
    monkeypatch.setattr(facets, "path_lookup", counted_lookup)
    monkeypatch.setattr(facets, "map_lookup", counted_map)
    source_profile._FACET_COMPILED.clear()
    rules = [
        {**SEV, "id": f"s{i}", "field": f"s{i}", "rule": {**SEV["rule"], "pattern": f"S{i}"}}
        for i in range(3)
    ]
    component = {
        "id": "component",
        "field": "component",
        "type": "keyword",
        "rule": {
            "kind": "path_map",
            "input": {"source": "field", "path": "files"},
            "entries": [{"match": ["src/billing/"], "value": "billing"}],
        },
    }
    area = {
        "id": "area",
        "field": "area",
        "type": "keyword",
        "rule": {
            "kind": "label_map",
            "entries": [{"match": ["area:"], "prefix": True, "value": "payments"}],
        },
    }
    stored_profile = StoredProfile(_profile(facets=[*rules, component, area]), 1)
    item = FacetInput("", "", {"files": ["src/billing/pay.py"], "labels": ["area:pay"]}, ())
    for _ in range(100):  # each item of a wave reads the profile's compiled rules
        got = facets.extract(
            item,
            stored_profile.profile.facets,
            limit=64,
            compiled=await _compiled(stored_profile),
        )
        assert [(v.field, v.value) for v in got.values] == [
            ("component", "billing"),
            ("area", "payments"),
        ]
    assert compiled == ["S0", "S1", "S2", "billing", "payments"]


async def test_the_contributor_scans_the_text_for_code_once_and_skips_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scans: list[str] = []
    real = reference_rules.code_spans

    def counted(p: Any) -> Any:
        scans.append(p.text)
        return real(p)

    monkeypatch.setattr(reference_rules, "code_spans", counted)
    rules = [{**SEV, "id": f"s{i}", "field": f"s{i}"} for i in range(3)]
    stored_profile = StoredProfile(_profile(facets=[*rules, TEAM]), 1)
    text = "`SEV-1` then SEV-2."
    inp = DeriveInput(
        item=ItemRef(ORG, NS, "https://tracker.example.com/acme/41", 1, "docs"),
        owner_address="https://tracker.example.com/acme/41",
        title="Ticket",
        text=text,
        tags=(),
        metadata={"team": "billing"},
        profile=stored_profile,
        writer_is_sync=True,
        facet_compiled=await _compiled(stored_profile),
        facet_limit=64,
    )
    got = facet_rules.facets_contributor(inp).facets
    assert got is not None and scans == [text]
    assert [(v.field, v.value) for v in got.values] == [
        ("s0", "2"),
        ("s1", "2"),
        ("s2", "2"),
        ("team", "Billing"),
    ]
    scans.clear()
    no_capture = StoredProfile(_profile(facets=[TEAM]), 1)
    compiled = await _compiled(no_capture)
    facet_rules.facets_contributor(
        dataclasses.replace(inp, profile=no_capture, facet_compiled=compiled)
    )
    assert scans == []


def test_the_contributor_reads_of_the_text_only_what_its_rules_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a profile whose rules read only the metadata or the title prepares the
    item's text, detects its sections or scans its code: each a pass over the whole text
    on every derive, for a result no rule reads."""
    text = "## Severity\nSEV-2\n"
    passes: list[str] = []

    def watch(module: Any, name: str) -> None:
        real = getattr(module, name)

        def counted(arg: Any) -> Any:
            if getattr(arg, "text", arg) == text:  # the item's text, not its title
                passes.append(name)
            return real(arg)

        monkeypatch.setattr(module, name, counted)

    watch(reference_rules, "prepare")
    watch(reference_rules, "code_spans")
    watch(facet_rules, "detect_sections")
    titled = {**SEV, "id": "t", "field": "t"}
    titled["rule"] = {**SEV["rule"], "input": "title"}
    lines = {
        **SEV,
        "id": "l",
        "field": "l",
        "rule": {"kind": "section", "take": "lines", "headings": ["Severity"]},
    }
    for rules, read in (
        ([TEAM, titled], []),
        ([TEAM, lines], ["prepare", "detect_sections"]),
        ([TEAM, SEV], ["prepare", "code_spans"]),
    ):
        passes.clear()
        _contributed(rules, text)
        assert passes == read, [r["id"] for r in rules]


def _contributed(rules: list[dict[str, Any]], text: str, **over: Any) -> Any:
    stored_profile = StoredProfile(_profile(facets=rules), 1)
    inp = DeriveInput(
        item=ItemRef(ORG, NS, "https://tracker.example.com/acme/41", 1, "docs"),
        owner_address="https://tracker.example.com/acme/41",
        title="Ticket",
        text=text,
        tags=(),
        metadata={},
        profile=stored_profile,
        writer_is_sync=True,
        facet_compiled=source_profile._compile_facets(stored_profile.profile)[0],
        **{"facet_limit": 64, **over},
    )
    return facet_rules.facets_contributor(inp)


def test_a_derive_input_without_the_facet_bound_is_refused() -> None:
    """Fails when an input built without its per-item bound runs the facet rules: each
    value would count `cap` and none be written, silently."""
    with pytest.raises(ValueError, match="per-item bound"):
        _contributed([TEAM], "text", facet_limit=None)
    # A profile with no facet rule runs none, so it needs no bound.
    empty = _contributed([], "text", facet_limit=None).facets
    assert empty is not None and empty.values == []


def test_a_heading_the_text_hides_opens_no_section() -> None:
    """Fails when a heading inside a hidden passage picks a template generation or opens
    the section whose visible lines a rule reads: the served text cuts that heading."""
    gens = [{"id": "g", "detect": ["Severity"], "heading": "Severity"}]
    rules = [
        {**SEV, "rule": {"kind": "template", "generations": gens}},
        {
            **SEV,
            "id": "lines",
            "field": "lines",
            "rule": {"kind": "section", "take": "lines", "headings": ["Severity"]},
        },
        {
            **SEV,
            "id": "paths",
            "field": "paths",
            "rule": {
                "kind": "path_map",
                "input": {"source": "section", "heading": "Severity"},
                "entries": [{"match": ["SEV-"], "value": "graded"}],
            },
        },
    ]
    text = "Intro\n\n## Severity\n\nSEV-2 seen\n"
    at = text.index("## Severity")
    shown = _contributed(rules, text).facets
    assert [(v.field, v.value) for v in shown.values] == [
        ("severity", "SEV-2 seen"),
        ("lines", "SEV-2 seen"),
        ("paths", "graded"),
    ]
    hidden = _contributed(rules, text, hidden=((at, at + len("## Severity")),))
    assert hidden.facets.values == [] and hidden.facets.unmatched == Counter({"sev": 1})
    assert hidden.counts == {"facet:template_unmatched": 1}


def test_the_contributor_reads_no_capture_past_where_the_texts_code_is_known() -> None:
    """Fails when a capture past the point the code scan stopped at its bound is stored:
    the scan does not know whether it lies in code."""
    marks = "`a` " * reference_rules.EXCLUSION_SPANS_MAX
    got = _contributed([SEV], f"{marks}`b` then SEV-2.")
    assert got.facets.values == [] and got.facets.dropped == Counter({"sev:code_unknown": 1})
    assert got.counts == {"facet:code_unknown": 1}
    assert [v.value for v in _contributed([SEV], f"SEV-3 {marks}").facets.values] == ["3"]


# ---- the derive ----


def _store_profile(store: Store, p: SourceProfile, version: int = 1) -> None:
    store.registered[(NS, "docs")] = DOCS.source_id
    store.profiles = [
        {"namespace": NS, "source_name": "docs", "source_id": DOCS.source_id, **r}
        for r in _rows(p, version)
    ]


def _ticket_doc(content: str = "Seen SEV-2.", **metadata: Any) -> Any:
    row = doc("https://tracker.example.com/acme/41", content=content)
    return row.model_copy(update={"metadata": json.dumps(metadata)})


async def test_a_derive_writes_each_facet_row_and_an_unchanged_item_writes_none(
    links: Store,
) -> None:
    row = _ticket_doc(team="billing")
    _store_profile(links, _profile(facets=[TEAM, SEV]))
    tally = LinkTally()
    with item_links_write.tally_into(tally):
        await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(row.source_uri) == {"severity": ["2"], "team": ["Billing"]}
    written = {r["field"]: r for r in links.facets}
    team = written["team"]
    assert team == {
        "org": ORG,
        "namespace": NS,
        "field": "team",
        "value": "Billing",
        "source_uri": row.source_uri,
        "value_type": "enum",
        "value_number": 0.0,
        "value_time": document_facets.EPOCH,
        "value_version": [],
        "source_name": "docs",
        "rule_id": "team",
        "revision": 1,
        "explain": '{"input":"metadata.team"}',
        "removed": 0,
        "removed_at": document_facets.EPOCH,
        "agent": row.agent,
        "user_id": row.user_id,
        "session_id": row.session_id,
        "actor": row.actor,
        "source_class": "derived",
        "version": team["version"],
        "label_set_id": row.label_set_id,
        "reach_removed": row.reach_removed,
    }
    assert json.loads(written["severity"]["explain"]) == {"input": "text", "span": [9, 10]}
    record = links.record(row.source_uri)
    assert record is not None and (record["facets_written"], record["facets_dropped"]) == (2, 0)
    assert "facets=" in record["profile_digest"]
    assert tally.detail()["facets_written"] == 2
    assert tally.detail()["facet_rules"] == {
        "sev": {"written": 1, "dropped": 0, "unmatched": 0},
        "team": {"written": 1, "dropped": 0, "unmatched": 0},
    }
    mark = links.mark()
    await item_links_write.on_wave([stored(row.model_copy(update={"revision": 2}))])
    assert "facets" not in links.since(mark)


async def test_a_github_copy_takes_its_kind_s_default_facets_after_the_source_s_own_field(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kind's default rules (`github.DEFAULT_PROFILE`) apply with the source's own; one
    whose field the source states is the source's to fill."""

    async def behind(_: int) -> bool:
        return False  # the kind's link gate reads closed: its facet rules apply alone

    monkeypatch.setattr(source_profile.instances, "fleet_state_cached", behind)
    state = {
        "id": "review-state",
        "field": "state",
        "type": "keyword",
        "rule": {"kind": "field", "path": "source_status"},
    }
    facts = {"source_change_state": "merged", "source_base_ref": "main", "team": "billing"}
    row = _ticket_doc(source_kind="github", source_status="current", **facts)
    _store_profile(links, _profile(facets=[TEAM, state]))
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(row.source_uri) == {
        "base_ref": ["main"],
        "state": ["current"],
        "team": ["Billing"],
    }
    # A copy of another kind takes none of them.
    other = _ticket_doc(source_kind="gdrive", **facts)
    other = other.model_copy(update={"source_uri": "https://tracker.example.com/acme/42"})
    await item_links_write.on_wave([stored(other)])
    assert links.live_facet_values(other.source_uri) == {"team": ["Billing"]}


async def test_a_value_a_rule_no_longer_gives_is_tombstoned_and_a_drop_counted(
    links: Store,
) -> None:
    row = _ticket_doc(team="billing")
    _store_profile(links, _profile(facets=[TEAM, SEV]))
    await item_links_write.on_wave([stored(row)])
    changed = _ticket_doc(content="Nothing here.", team="Unknown")
    await item_links_write.on_wave([stored(changed.model_copy(update={"revision": 2}))])
    assert links.live_facet_values(row.source_uri) == {}
    gone = [r for r in links.facets if r["removed"]]
    assert {(r["field"], r["actor"], r["user_id"]) for r in gone} == {
        ("team", row.actor, row.user_id),
        ("severity", row.actor, row.user_id),
    }
    record = links.record(row.source_uri)
    assert record is not None and record["facets_dropped"] == 1
    assert record["counts"] == {"facet:enum_unknown": 1}


async def test_a_stored_rule_of_a_later_kind_is_counted_and_its_values_kept(
    links: Store,
) -> None:
    row = _ticket_doc(team="billing")
    _store_profile(links, _profile(facets=[TEAM]))
    later = {
        "id": "b",
        "field": "b",
        "type": "keyword",
        "rule": {"kind": "embedding"},
        "position": 1,
    }
    (team,) = [r for r in links.profiles if r["rule_id"] == "p_facet_team"]
    links.profiles.append({**team, "rule_id": "p_facet_b", "value": json.dumps(later)})
    # the value a later build's derive wrote under that rule
    item = ItemRef(ORG, NS, row.source_uri, row.revision, "docs")
    written = FacetValue("b", "x", "keyword", rule_id="b")
    links.facets.append(document_facets.facet_row(item, PERSON, written, version=1))
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(row.source_uri) == {"b": ["x"], "team": ["Billing"]}
    assert links.record(row.source_uri)["counts"] == {"facet:rule_unknown": 1}  # type: ignore[index]
    _store_profile(links, _profile(), version=2)  # no rule it reads: it still keeps them
    links.profiles.append({**team, "rule_id": "p_facet_b", "value": json.dumps(later)})
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(row.source_uri) == {"b": ["x"]}


async def test_a_declaration_reads_no_facet_and_a_pushed_item_writes_none(links: Store) -> None:
    """A pushed item with no derivation record held no facet value, since only a derive
    writes one, under the record it wrote first: its write reads none."""
    item = ItemRef(ORG, NS, "kb://docs/a.md", revision=1)
    await item_links_write.assert_links(item, (), asserters="person:ada", writer=PERSON)
    assert links.facet_reads == 0
    pushed = doc("kb://docs/p.md", tags=(), actor="ada@example.com")
    await item_links_write.on_wave([stored(pushed)])
    assert links.facets == [] and links.facet_reads == 0


async def test_a_profile_without_facet_rules_tombstones_the_items_facets(links: Store) -> None:
    row = _ticket_doc(team="billing")
    _store_profile(links, _profile(facets=[TEAM]))
    await item_links_write.on_wave([stored(row)])
    _store_profile(links, _profile(), version=2)
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(row.source_uri) == {}


async def test_an_item_no_source_writes_loses_its_facets(links: Store) -> None:
    row = _ticket_doc(team="billing")
    _store_profile(links, _profile(facets=[TEAM]))
    await item_links_write.on_wave([stored(row)])
    took = row.model_copy(update={"tags": [], "actor": "ada@example.com", "revision": 2})
    reads = links.facet_reads
    await item_links_write.unsourced(ORG, NS, [took])
    assert links.live_facet_values(row.source_uri) == {} and links.facet_reads == reads + 1


async def test_a_source_removal_tombstones_its_items_facets(links: Store) -> None:
    row = _ticket_doc(team="billing")
    _store_profile(links, _profile(facets=[TEAM]))
    await item_links_write.on_wave([stored(row)])
    await item_links_write.retract_source(DOCS)
    assert links.live_facet_values(row.source_uri) == {}
    assert links.record(row.source_uri)["state"] == "retracted"  # type: ignore[index]


async def test_facets_write_nothing_while_the_writers_wait(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    _store_profile(links, _profile(facets=[TEAM]))
    await item_links_write.on_wave([stored(_ticket_doc(team="billing"))])
    assert links.facets == []


# ---- the preview ----


async def test_a_preview_lists_each_items_facet_values_and_drops_and_writes_nothing(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "https://tracker.example.com/acme/41"
    plain = "https://tracker.example.com/acme/42"
    rows = [_ticket(uri, "SEV-2", team="Purple"), _ticket(plain, "nothing")]
    _sampling(monkeypatch, rows)
    got = await source_profile.preview(SOURCE, _profile(facets=[TEAM, SEV]))
    (item,) = got.items
    assert [(f.field, f.value, f.type, f.rule_id, f.change) for f in item.facets or ()] == [
        ("severity", "2", "keyword", "sev", "added")
    ]
    assert item.dropped == {"facet:team:enum_unknown": 1}
    assert {k: v for k, v in got.totals.items() if k.startswith("facets_")} == {
        "facets_added": 1,
        "facets_removed": 0,
        "facets_unchanged": 0,
        "facets_dropped": 1,
    }
    assert links.calls == [] and profile_world.rows == []


async def test_a_preview_counts_a_template_that_matched_nothing_apart_from_its_drops(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the preview's `facets_dropped` counts a template no generation of which
    matched as a dropped value: the sync counts none for it, so a dry run would report
    more drops than the write it previews."""
    uri = "https://tracker.example.com/acme/41"
    _sampling(monkeypatch, [_ticket(uri, "SEV-2", team="Purple")])
    gens = [{"id": "g", "detect": ["Release"], "heading": "Release"}]
    release = {
        "id": "release",
        "field": "release",
        "type": "version",
        "rule": {"kind": "template", "generations": gens},
    }
    got = await source_profile.preview(SOURCE, _profile(facets=[TEAM, release]))
    (item,) = got.items
    assert item.dropped == {
        "facet:team:enum_unknown": 1,
        "facet:release:template_unmatched": 1,
    }
    assert got.totals["facets_dropped"] == 1


# A capture whose value shows and whose match starts in the passage before it.
OWNER: dict[str, Any] = {
    "id": "owner",
    "field": "owner",
    "type": "keyword",
    "rule": {"kind": "capture", "pattern": r"CODE\] (?P<value>\w+)"},
}
CODE_PASSAGE = "[small print: CODE]"


async def test_a_preview_reads_no_facet_value_off_a_hidden_passage(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A defect: a capture whose value shows but whose match starts in a hidden passage
    lists the value, telling the caller how the passage ends. The preview plans the text
    a read serves, so the match does not exist there."""
    row = _ticket("https://tracker.example.com/acme/41", f"Owner {CODE_PASSAGE} Alpha")
    _sampling(monkeypatch, [_hiding(row, CODE_PASSAGE)])
    got = await source_profile.preview(SOURCE, _profile(facets=[OWNER]))
    assert not any(i.facets for i in got.items)
    assert got.totals["facets_added"] == 0
    assert "Alpha" not in got.model_dump_json()


async def test_a_derive_reads_no_facet_value_off_a_hidden_passage_and_stores_spans_as_stored(
    links: Store,
) -> None:
    """A defect: the write stores a value whose match starts in a passage a read leaves
    out, so `knowledge.get` serves a value that tells how the passage ends. The rules read
    the text a read serves, and a value's span is stored as offsets into the stored text,
    as a read of the values places it."""
    text = f"Owner {CODE_PASSAGE} Alpha. Seen SEV-2."
    row = _hiding(_ticket_doc(content=text), CODE_PASSAGE)
    _store_profile(links, _profile(facets=[OWNER, SEV]))
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(row.source_uri) == {"severity": ["2"]}
    (sev,) = links.facets
    at = text.index("SEV-2") + len("SEV-")
    assert json.loads(sev["explain"]) == {"input": "text", "span": [at, at + 1]}
    # A person shows the passage: the next derive reads it, as a read now serves it.
    shown = row.model_copy(update={"hidden_visible": [hidden_text.passage_sha256(CODE_PASSAGE)]})
    await item_links_write.on_wave([stored(shown.model_copy(update={"revision": 2}))])
    assert links.live_facet_values(row.source_uri) == {"owner": ["Alpha"], "severity": ["2"]}


async def test_no_facet_value_spans_the_place_a_passage_was_cut(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A value read across the place a passage was cut has a stored span over the
    passage, which no read that leaves the passage out serves. A defect: the derive
    stores it and the dry run lists it as added, while `knowledge.get` drops it. Neither
    gives it; a value beside the cut, and one past it, are given."""
    owner = {
        "id": "owner",
        "field": "owner",
        "type": "keyword",
        "multi": True,
        "rule": {"kind": "capture", "pattern": r"Owner (?P<value>\w+)", "first": False},
    }
    cut, beside = "[x: one]", "[x: two]"
    text = f"Owner Al{cut}pha. Owner {beside}Beta. Owner Gamma."
    uri = "https://tracker.example.com/acme/41"
    _sampling(monkeypatch, [_hiding(_ticket(uri, text), cut, beside)])
    got = await source_profile.preview(SOURCE, _profile(facets=[owner]))
    listed = [(f.value, f.change) for i in got.items for f in i.facets or ()]
    assert listed == [("Beta", "added"), ("Gamma", "added")]
    assert got.totals["facets_added"] == 2
    row = _hiding(_ticket_doc(content=text), cut, beside)
    _store_profile(links, _profile(facets=[owner]))
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(row.source_uri) == {"owner": ["Beta", "Gamma"]}


async def test_a_facet_value_that_ends_where_a_passage_was_cut_is_kept_before_it(
    links: Store,
) -> None:
    """A value whose served span ends at the place a passage was cut reads no text of
    the passage: it is given, and its stored span ends where the passage starts. A
    defect: the join at its end drops it, or its end maps past the passage, so
    `knowledge.get` judges it against a cut it does not touch."""
    owner = {
        "id": "owner",
        "field": "owner",
        "type": "keyword",
        "rule": {"kind": "capture", "pattern": r"Owner (?P<value>\w+)"},
    }
    cut = "[x: one]"
    text = f"Owner Alpha{cut}. Seen."
    row = _hiding(_ticket_doc(content=text), cut)
    _store_profile(links, _profile(facets=[owner]))
    await item_links_write.on_wave([stored(row)])
    assert links.live_facet_values(row.source_uri) == {"owner": ["Alpha"]}
    (written,) = [f for f in links.facets if f["field"] == "owner"]
    at = text.index("Alpha")
    assert json.loads(written["explain"]) == {"input": "text", "span": [at, text.index(cut)]}


async def test_a_derived_values_sources_keep_their_spans_in_the_stored_text(
    links: Store,
) -> None:
    """A defect: a derived value's sources keep their offsets into the text a read serves,
    so `knowledge.get` places them, and judges them against its cuts, at another place
    than the value they copy."""
    text = f"Owner {CODE_PASSAGE} Alpha. Seen SEV-2."
    row = _hiding(_ticket_doc(content=text), CODE_PASSAGE)
    copy = {
        "id": "sev_copy",
        "field": "sev_copy",
        "type": "keyword",
        "rule": {"kind": "derived", "op": "first_of", "inputs": ["severity"]},
    }
    _store_profile(links, _profile(facets=[SEV, copy]))
    await item_links_write.on_wave([stored(row)])
    at = text.index("SEV-2") + len("SEV-")
    explains = {f["field"]: json.loads(f["explain"]) for f in links.facets}
    assert explains["severity"]["span"] == [at, at + 1]
    assert explains["sev_copy"]["sources"] == [{"input": "text", "span": [at, at + 1]}]


async def test_a_preview_without_facet_rules_answers_no_facets(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sampling(monkeypatch, [_ticket("https://tracker.example.com/acme/41", "SEV-2")])
    got = await source_profile.preview(SOURCE, _profile(link_edges=True))
    assert all(i.facets is None for i in got.items)
    assert not any(k.startswith("facets_") for k in got.totals)


# ---- the counts a sync state keeps ----


def test_the_sync_state_keeps_the_turns_facet_counts_and_a_mirror_shows_none() -> None:
    tally = LinkTally()
    value = FacetValue("team", "Billing", "enum", rule_id="team")
    tally.add_facets(
        FacetResult([value], Counter({"team:enum_unknown": 2}), Counter({"version": 1}))
    )
    detail: dict[str, Any] = {}
    source_sync._record_turn(
        detail, source_sync.TurnResult(links=tally), "2026-12-01T09:00:00Z", transcribing=False
    )
    shown = sync_of(json.dumps(detail))
    assert shown["facet_rules"] == {
        "team": {"written": 1, "dropped": 2, "unmatched": 0},
        "version": {"written": 0, "dropped": 0, "unmatched": 1},
    }
    mirrored = dataclasses.replace(SOURCE, access=MIRRORED_ACCESS)
    assert not any(k.startswith("facet") for k in sync_shown(mirrored, json.dumps(detail)))
