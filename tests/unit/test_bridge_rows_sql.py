"""The entity follow's key read (`bridge_rows_by_key`), run on clickhouse-local against the
real `loom.memory`: the bridge's rows by key slug, under the request's hard tags, at most
`memory_search_per_key_cap` rows of one key."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app.ask.completion import bridge_rows_by_key
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _row(session: str, key: str, value: str, tags: str = "[]", version: int = 1) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, status, tags) VALUES ('o', 'n', 'a', 'u',"
        f" '{session}', '{key}', 'semantic', '{value}', {version}, 'active', {tags})"
    )


def _local_ch(*rows: str) -> LocalCH:
    return LocalCH(ddl("memory"), *rows)


def _ask(**kw: Any) -> Any:
    return SimpleNamespace(
        org="o",
        namespace="n",
        scope="private",
        agent="a",
        user_id="u",
        session_id=None,
        session_ids=[],
        run_id=None,
        **kw,
    )


@pytest.mark.parametrize(
    ("bridge", "slug", "near_match"),
    [
        ("Inés Ruíz", "in_s_ru_z", "inasaruaz"),
        ("Odile Varnet", "odile_varnet", "odilexvarnet"),
        (r"The Acme%_\Lab", "acme_lab", "acmexlab"),
        ("Nolan", "nolan", "n0lan"),
    ],
)
@pytest.mark.asyncio
async def test_bridge_slug_matches_literal_text_only(monkeypatch, bridge, slug, near_match) -> None:
    literal = f"{slug}_citizen_of"
    embedded = f"person_{slug}_born_in"
    ch = _local_ch(
        _row("s1", literal, "wanted citizenship"),
        _row("s1", embedded, "wanted birthplace"),
        _row("s1", f"{near_match}_citizen_of", "another subject"),
        _row("s1", "unrelated_citizen_of", "unrelated subject"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    hits = await bridge_rows_by_key(_ask(), bridge)
    assert {h.memory_key: h.content_excerpt for h in hits} == {
        literal: "wanted citizenship",
        embedded: "wanted birthplace",
    }


@pytest.mark.asyncio
async def test_the_read_keeps_tagged_rows_and_caps_rows_per_key(monkeypatch) -> None:
    from server.settings import settings

    ch = _local_ch(
        *(
            _row(f"s{i}", "odile_varnet_citizen_of", "France", "['project:x']", i)
            for i in (1, 2, 3)
        ),
        _row("s4", "odile_varnet_born_in", "Lyon", "['project:x']"),
        _row("s5", "odile_varnet_net_worth", "a lot"),  # off the hard tags
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 2)
    hits = await bridge_rows_by_key(_ask(tags=["project:x"]), "Odile Varnet")
    got = sorted((h.memory_key, h.session_id) for h in hits)
    assert got == [
        ("odile_varnet_born_in", "s4"),
        ("odile_varnet_citizen_of", "s2"),
        ("odile_varnet_citizen_of", "s3"),
    ]
    assert all(h._row_tags == ("project:x",) for h in hits)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "withheld"),
    [
        ({"tags": ["decision:owner:ka"]}, True),
        ({"tags": ["project:x", "Decision:Maker:kb"], "tags_every": True}, True),
        ({"exclude_tags": ["decision:owner:ka"]}, True),
        # Soft tags rank and do not filter: the statement carries no tag term.
        ({"tags": ["decision:owner:ka"], "tags_soft": True}, False),
        ({"tags": ["project:x"]}, False),
        ({}, False),
    ],
)
async def test_a_read_whose_hard_tags_name_a_person_withholds_its_store_parts(
    monkeypatch, asked: dict[str, Any], withheld: bool
) -> None:
    """Under hard tags that name a people tag the read reports no store figures. Fails
    when such a read answers the statements counted or the bytes read in `Server-Timing`,
    when a read that names no person withholds them, or when the `high` row is served."""
    from server.core.request_work import RequestWork, bind

    tags = "['project:x', 'decision:owner:ka']"
    ch = _local_ch(
        _row("s1", "odile_varnet_citizen_of", "France", tags),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, status, tags, sensitivity) VALUES ('o', 'n', 'a', 'u',"
        f" 's1', 'odile_varnet_net_worth', 'semantic', 'a lot', 1, 'active', {tags}, 'high')",
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    bag = RequestWork()
    with bind(bag):
        hits = await bridge_rows_by_key(_ask(**asked), "Odile Varnet")
    assert bag.store_parts_withheld is withheld
    assert "odile_varnet_net_worth" not in {h.memory_key for h in hits}


@pytest.mark.asyncio
async def test_with_only_off_tag_rows_the_read_is_empty(monkeypatch) -> None:
    # empty, so the ask takes the semantic follow, which honours the hard tags
    ch = _local_ch(_row("s1", "odile_varnet_net_worth", "a lot"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    assert await bridge_rows_by_key(_ask(tags=["project:x"]), "Odile Varnet") == []


@pytest.mark.asyncio
async def test_with_no_cap_one_key_takes_up_to_the_follows_top_k(monkeypatch) -> None:
    from server.settings import settings

    ch = _local_ch(
        *(_row(f"s{i}", "odile_varnet_citizen_of", "France", version=i) for i in (1, 2, 3))
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 0)
    hits = await bridge_rows_by_key(_ask(), "Odile Varnet", top_k=2)
    assert [h.session_id for h in hits] == ["s3", "s2"]


@pytest.mark.asyncio
async def test_rows_of_one_key_at_one_version_keep_one_order(monkeypatch) -> None:
    from server.settings import settings

    ch = _local_ch(*(_row(s, "odile_varnet_citizen_of", "France") for s in ("s3", "s1", "s2")))
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 2)
    hits = await bridge_rows_by_key(_ask(), "Odile Varnet")
    assert [h.session_id for h in hits] == ["s1", "s2"]


@pytest.mark.asyncio
async def test_two_keys_at_one_version_keep_one_order_at_the_limit(monkeypatch) -> None:
    # read in this insert order, only the memory_key tiebreak puts `born_in` first
    ch = _local_ch(
        _row("s1", "odile_varnet_born_in", "Lyon"),
        _row("s1", "odile_varnet_citizen_of", "France"),
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    hits = await bridge_rows_by_key(_ask(), "Odile Varnet", top_k=1)
    assert [h.memory_key for h in hits] == ["odile_varnet_born_in"]


@pytest.mark.asyncio
async def test_each_bridge_row_goes_to_the_runs_record_with_its_label(monkeypatch) -> None:
    """The bridge read admits a readable derived shadow, and its rows join memory.ask's
    ranked list, so one can sit in the model's window past the `results` the answer
    names: each row read carries its own label set and removals, which the window's note
    records for the run's record."""
    from server.core import label_scope, request_work
    from server.memory.app.read_receipts import note_window

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(sorted(targets)), shadows={"n~derived": (7,)})

    monkeypatch.setattr(label_scope, "scope", scope)
    labelled = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, status, label_set_id, reach_removed) VALUES ('o',"
        " 'n~derived', 'a', 'u', 's2', 'odile_varnet_born_in', 'semantic', 'Lyon', 1,"
        " 'active', 7, ['finance#0:default_label'])"
    )
    ch = _local_ch(_row("s1", "odile_varnet_citizen_of", "France"), labelled)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    hits = await bridge_rows_by_key(_ask(), "Odile Varnet")
    assert sorted((h.memory_key, h._row_namespace, h._row_label) for h in hits) == [
        ("odile_varnet_born_in", "n~derived", (7, ("finance#0:default_label",), ())),
        ("odile_varnet_citizen_of", "n", (0, (), ())),
    ]
    with request_work.collect_served() as served:
        note_window("n", hits)
    assert served.label_sets == {("n~derived", 7)}
    assert served.removals == {"finance#0"}
    assert served.namespaces == {"n"}
    assert not served.fallback_shadows and not served.fallback_targets
