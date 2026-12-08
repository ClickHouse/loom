"""memory.definitions.disputes through the server: two definitions of one name that say
different things are listed with both texts, a viewer reads them and another namespace
reads none, the read changes no row, the names the locate reads in SQL are the names
the rule reads from a head, and declaring the team a definition applies to is an edit of
it that turns the dispute into alternatives once both sides declare one."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

THIRTY = {"term": "Active user", "body": "Signed in during the last 30 days."}
NINETY = {"term": "active  USER", "aliases": ["AU"], "body": "Signed in during the last 90 days."}


def _space(label: str) -> tuple[str, str]:
    from tests.integration._resources import unique_org

    return unique_org(label), f"def-{uuid.uuid4().hex[:8]}"


async def _define(agent: Any, key: str, value: Any, **more: Any) -> None:
    """A definition saved for the whole namespace: agent, user and session `-`."""
    body = {"memory_key": key, "value": value, "memory_type": "definition", **more}
    await agent.call("memory.set", body, agent_id="-")


def _shape(out: dict[str, Any]) -> list[tuple[list[str], list[str]]]:
    return [(d["names"], [c["memory_key"] for c in d["claims"]]) for d in out["disputes"]]


@pytest.mark.asyncio
async def test_two_definitions_of_one_metric_are_listed_with_both_texts(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    org, ns = _space("dispute-texts")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=tok
    ) as a:
        read = a.client.memory.definitions_disputes
        await _define(a, "definition/active-user", THIRTY)
        assert (await read())["disputes"] == [], "one definition disagrees with none"
        await _define(a, "definition/active-user-finance", NINETY)
        await _define(a, "definition/churn", {"term": "Churn", "body": "Cancelled."})

        out = await read()
        assert _shape(out) == [
            (["active user"], ["definition/active-user", "definition/active-user-finance"])
        ]
        assert (out["compared"], out["skipped"], out["capped"], out["unread_names"]) == (
            3,
            0,
            False,
            [],
        )
        first, second = out["disputes"][0]["claims"]
        assert (first["term"], first["aliases"], first["body"]) == (
            "Active user",
            [],
            THIRTY["body"],
        )
        assert (second["term"], second["aliases"], second["body"]) == (
            "active  USER",
            ["AU"],
            NINETY["body"],
        )
        # Each claim carries the row memory.get serves: its id, version and content hash.
        for claim in (first, second):
            got = await a.memory.get(claim["memory_key"], agent_id="-")
            assert (claim["memory_id"], claim["version"], claim["content_sha256"]) == (
                got["memory_id"],
                got["version"],
                got["content_sha256"],
            )

        # The same source written again is the same claim: one dispute, its new text.
        again = {**NINETY, "body": "Signed in during the last 60 days."}
        await _define(a, "definition/active-user-finance", again)
        out = await read()
        assert len(out["disputes"]) == 1
        assert out["disputes"][0]["claims"][1]["body"] == again["body"]
        # A third key that says what the first says joins the dispute and adds none.
        await _define(a, "definition/active-user-copy", {**THIRTY, "term": "ACTIVE USER"})
        out = await read()
        assert _shape(out) == [
            (
                ["active user"],
                [
                    "definition/active-user",
                    "definition/active-user-copy",
                    "definition/active-user-finance",
                ],
            ),
        ]
        # A name narrows the answer, folded as names are.
        assert _shape(await read(term=" ACTIVE user ")) == _shape(out)
        assert (await read(term="churn"))["disputes"] == []

        # The name leaves the list when its definitions say the same.
        await _define(a, "definition/active-user-finance", {**NINETY, "body": THIRTY["body"]})
        assert (await read())["disputes"] == []


@pytest.mark.asyncio
async def test_a_viewer_reads_disputes_and_another_namespace_reads_none(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent
    from loom.errors import AuthInsufficient

    org, ns = _space("dispute-reach")
    other = f"def-{uuid.uuid4().hex[:8]}"
    writer = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="bot")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader")
    elsewhere = mint_test_token(org=org, namespaces=[other], roles=["viewer"], subject="guest")
    narrowed = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject="one-user", read_user_id="u1"
    )
    secret = {"term": "Active user", "body": "The door code is quartz-heron."}

    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=writer
    ) as w:
        await _define(w, "definition/active-user", THIRTY)
        await _define(w, "definition/active-user-finance", NINETY)
        await _define(w, "definition/active-user-vault", secret, sensitivity="high")
        # A definition an agent saved under its own name is not compared.
        await w.memory.set("definition/active-user-mine", NINETY, "definition")

    async with Agent(
        org=org, namespace=ns, agent="reader", base_url=control_plane_url, api_key=viewer
    ) as v:
        out = await v.client.memory.definitions_disputes()
    assert _shape(out) == [
        (["active user"], ["definition/active-user", "definition/active-user-finance"])
    ]
    # The row labelled high is counted as skipped, and nothing of it is served.
    assert (out["compared"], out["skipped"]) == (2, 1)
    # Words no id or hash can spell, so a match is the row's text or key.
    assert "quartz-heron" not in str(out) and "vault" not in str(out)

    # Another namespace of the org holds none of them.
    async with Agent(
        org=org, namespace=other, agent="reader", base_url=control_plane_url, api_key=elsewhere
    ) as e:
        out = await e.client.memory.definitions_disputes()
    assert (out["disputes"], out["compared"], out["skipped"]) == ([], 0, 0)

    # A token for another namespace, and one bounded to one user, are refused.
    for token in (elsewhere, narrowed):
        async with Agent(
            org=org, namespace=ns, agent="reader", base_url=control_plane_url, api_key=token
        ) as refused:
            with pytest.raises(AuthInsufficient):
                await refused.client.memory.definitions_disputes()


@pytest.mark.asyncio
async def test_no_row_changes_and_a_governed_definition_stays_governed(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    from loom import Agent

    from tests.integration._eventually import eventually

    org, ns = _space("dispute-read")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    key = "definition/active-user"

    def rows() -> list[tuple[int, int]]:
        # No FINAL: a version written and not merged yet counts.
        return [
            ch_client.query(
                f"SELECT count(), max(version) FROM loom.{table}"
                " WHERE org = {org:String} AND namespace = {ns:String}",
                parameters={"org": org, "ns": ns},
            ).result_rows[0]
            for table in ("memory", "shared")
        ]

    async def written() -> list[tuple[int, int]] | None:
        # The two definitions and the shared copy have landed: a write the read made
        # would show against them.
        found = rows()
        return found if (found[0][0], found[1][0]) == (2, 1) else None

    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=tok
    ) as a:
        await _define(a, key, THIRTY)
        got = await a.memory.get(key, agent_id="-")
        await a.memory.promote(key, agent_id="-", approved_sha256=got["content_sha256"])
        await _define(a, "definition/active-user-finance", NINETY)
        before = await eventually(written, description="the definitions' rows in ClickHouse")

        out = await a.client.memory.definitions_disputes()
        assert _shape(out) == [(["active user"], [key, "definition/active-user-finance"])]
        assert rows() == before

        # Neither claim is marked: both stay active, and the shared one stays governed.
        for claim in out["disputes"][0]["claims"]:
            head = await a.memory.get(claim["memory_key"], agent_id="-")
            assert (head["status"], head["version"]) == ("active", claim["version"])
        (entry,) = (await a.client.memory.definitions_list())["definitions"]
        assert (entry["memory_key"], entry["verdict"]) == (key, "governed")


@pytest.mark.asyncio
async def test_declaring_a_scope_lapses_the_governed_copy_as_changed(
    control_plane_url: str, mint_test_token
) -> None:
    """Declaring a scope is a `memory.set` of the definition under its claim's hash: the
    governed copy lapses as changed until the edited text is promoted, a dispute reads as
    alternatives once both definitions declare another team, and the name stays with the
    one shared definition."""
    from loom import Agent
    from loom.errors import LoomError

    org, ns = _space("dispute-scope")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    key, other = "definition/active-user", "definition/active-user-finance"
    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=tok
    ) as a:
        read = a.client.memory.definitions_disputes

        async def governed() -> tuple[str, str | None]:
            (entry,) = (await a.client.memory.definitions_list())["definitions"]
            assert entry["memory_key"] == key
            return entry["verdict"], entry["lapse_reason"]

        await _define(a, key, THIRTY)
        got = await a.memory.get(key, agent_id="-")
        await a.memory.promote(key, agent_id="-", approved_sha256=got["content_sha256"])
        await _define(a, other, NINETY)
        (dispute,) = (await read())["disputes"]
        assert dispute["state"] == "suspected"
        assert [c["applies_to"] for c in dispute["claims"]] == [{}, {}]
        assert await governed() == ("governed", None)

        # The scope is written into the stored value, under the hash the claim carries.
        first, second = dispute["claims"]
        growth = {**THIRTY, "applies_to": {"team": "Growth"}}
        await _define(a, key, growth, if_match_sha256=first["content_sha256"])
        edited = await a.memory.get(key, agent_id="-")
        assert edited["value"] == growth and edited["version"] > first["version"]
        assert await governed() == ("lapsed", "changed")
        # The hash of the text before the edit no longer admits a write.
        with pytest.raises(LoomError) as stale:
            await _define(a, key, THIRTY, if_match_sha256=first["content_sha256"])
        assert stale.value.code == "PRECONDITION_FAILED"
        assert (await a.memory.get(key, agent_id="-"))["version"] == edited["version"]

        # One side declares a team: the definitions may still contradict each other.
        (dispute,) = (await read())["disputes"]
        assert dispute["state"] == "suspected"
        assert [c["applies_to"] for c in dispute["claims"]] == [{"team": "Growth"}, {}]

        finance = {**NINETY, "applies_to": {"team": "Finance", "product": "Cloud"}}
        await _define(a, other, finance, if_match_sha256=second["content_sha256"])
        (dispute,) = (await read())["disputes"]
        assert dispute["state"] == "alternatives"
        assert [c["applies_to"] for c in dispute["claims"]] == [
            {"team": "Growth"},
            {"team": "Finance", "product": "Cloud"},
        ]
        assert dispute["claims"][0]["version"] == edited["version"]
        assert dispute["claims"][1]["version"] > second["version"]

        # The name has one governed definition: the second stays an ordinary row.
        with pytest.raises(LoomError) as taken:
            await a.memory.promote(
                other, agent_id="-", approved_sha256=dispute["claims"][1]["content_sha256"]
            )
        assert taken.value.code == "DEFINITION_NAME_TAKEN"
        assert taken.value.detail["conflicting_keys"] == [key]
        # Sharing the edited text governs it again.
        await a.memory.promote(key, agent_id="-", approved_sha256=edited["content_sha256"])
        assert await governed() == ("governed", None)
        assert (await read())["disputes"][0]["state"] == "alternatives"


@pytest.mark.asyncio
async def test_the_locate_and_the_rule_agree_on_odd_name_values(
    control_plane_url: str, mint_test_token
) -> None:
    """Each value is written once; the read counts it as compared exactly when
    `definition_names` finds names in it, and finds a shared name however it is escaped."""
    from loom import Agent

    from server.memory.domain.definitions import definition_names, fold_name

    org, ns = _space("dispute-names")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    values: dict[str, Any] = {
        "plain": {"term": "Net revenue", "body": "a"},
        "quoted": {"term": 'Net "revenue" \\ gross', "aliases": ["a\tb", "ǘ"], "body": "b"},
        "astral": {"term": "\U0001f4c8 growth", "aliases": ["Größe"], "body": "c"},
        "astral-twin": {"term": "\U0001f4c8  GROWTH", "aliases": ["GRÖSSE"], "body": "d"},
        "null-aliases": {"term": "Bookings", "aliases": None, "body": "e"},
        "no-aliases-key": {"term": "bookings", "body": "f"},
        "nested": {"term": "Pipeline", "aliases": [["Funnel"]], "body": "g"},
        "alias-number": {"term": "Pipeline", "aliases": ["Funnel", 7], "body": "h"},
        "alias-text": {"term": "Pipeline", "aliases": "Funnel", "body": "i"},
        "term-number": {"term": 30, "body": "j"},
        "term-null": {"term": None, "aliases": ["Funnel"], "body": "k"},
        "term-blank": {"term": " ​ ", "body": "l"},
        "term-object": {"term": {"en": "Pipeline"}, "body": "m"},
        "no-term": {"aliases": ["Pipeline"], "body": "n"},
        "empty-alias": {"term": "Margin", "aliases": ["", "  "], "body": "o"},
        "text": "Pipeline: every open deal",
        "list": ["Pipeline"],
    }
    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=tok
    ) as a:
        for name, value in values.items():
            await _define(a, f"definition/{name}", value)
        out = await a.client.memory.definitions_disputes()

    valid = {name for name, value in values.items() if definition_names(value) is not None}
    assert valid == {
        "plain",
        "quoted",
        "astral",
        "astral-twin",
        "null-aliases",
        "no-aliases-key",
        "empty-alias",
    }
    assert (out["compared"], out["skipped"]) == (len(valid), len(values) - len(valid))
    assert _shape(out) == [
        (["bookings"], ["definition/no-aliases-key", "definition/null-aliases"]),
        (
            sorted([fold_name("Größe"), fold_name("\U0001f4c8 growth")]),
            ["definition/astral", "definition/astral-twin"],
        ),
    ]
    assert (out["capped"], out["unread_names"]) == (False, [])
