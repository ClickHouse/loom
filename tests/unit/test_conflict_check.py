"""The write-time conflict check: deterministic tiers only.

`check_on_commit` answers clear | merge | duplicate | conflict | refines |
rejected from cosine, canonical text and the namespace policy, with no LLM
call. The prefetch folds the namespace's write-time reads into one concurrent
round trip, and the check issues none of them again."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.app import bulk_set
from server.memory.app import conflicts as cf
from server.memory.domain import conflicts as conflict_rules
from server.memory.domain.conflicts import ConflictPeer
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.settings import settings

_P1 = "11111111-1111-1111-1111-111111111111"


def _row(mid: str, key: str, value: str, dist: float, pinned: int = 0, run_id: str = "-") -> dict:
    return {
        "memory_id": mid,
        "memory_key": key,
        "value": value,
        "pinned": pinned,
        "namespace": "n",
        "agent": "ag",
        "user_id": "u",
        "session_id": "s",
        "run_id": run_id,
        "dist": dist,
        "scope_tags": [],
        "valid_at": None,
    }


class _RowsCH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        if "loom.conflict_allowlist" in sql:
            return []
        return self.rows

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        self.sql.append(sql)
        return None


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> NS:
    e = NS(rows=[_row(_P1, "old_key", "PR 1 has a bug in the hash join", dist=0.08)])
    e.ch = _RowsCH(e.rows)
    monkeypatch.setattr(cf, "get_client", lambda: e.ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: e.ch)

    async def thr(*a: Any, **k: Any) -> float:
        return 0.85

    async def dthr(*a: Any, **k: Any) -> float:
        return 0.97

    async def allow(*a: Any, **k: Any) -> dict[str, tuple[str, str]]:
        return {}

    async def policy(*a: Any, **k: Any) -> str:
        return "auto_reinforce"

    monkeypatch.setattr(cf, "_resolve_threshold", thr)
    monkeypatch.setattr(cf, "_resolve_duplicate_threshold", dthr)
    monkeypatch.setattr(cf, "_allowlisted_keys", allow)
    monkeypatch.setattr(cf, "namespace_conflict_policy", policy)
    return e


async def _check(value: str, **kw: Any) -> Any:
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        agent="ag",
        memory_type="semantic",
        memory_key="new_key",
        new_value=value,
        new_embedding=[0.1, 0.2, 0.3],
        new_user_id="-",
    )
    base.update(kw)
    return await cf.check_on_commit(**base, write_scope=EVERYWHERE_KEY)


@pytest.mark.asyncio
async def test_a_close_but_different_pair_is_a_conflict(env: NS) -> None:
    res = await _check("PR 1 is about the merge join")
    assert res.verdict == "conflict" and [p.memory_id for p in res.peers] == [_P1]


@pytest.mark.asyncio
async def test_a_check_names_every_row_of_its_scope_it_reached_its_verdict_on(env: NS) -> None:
    """`read_ids` holds the id of each row the verdict was reached on, and not one of
    another scope: a batch's commit sends a gap that changed one of them back to its
    verdicts (`pg_admission.batch_gap_check`)."""
    other = _row("p2", "other_key", "PR 2 is about storage", dist=0.1)
    session = {
        **_row("p3", "s_key", "PR 1 is in review", dist=0.05),
        "scope_tags": ["scope:session"],
    }
    env.rows.extend([other, session])
    res = await _check("PR 1 is about the merge join")
    assert res.verdict == "conflict"
    assert res.read_ids == {_P1, "p2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["requirement", "hypothesis", "experiment"])
async def test_a_kind_peer_at_0_95_gives_a_clear_verdict(env: NS, kind: str) -> None:
    """A requirement, hypothesis or experiment is judged against no row under another key:
    a peer of its type at cosine 0.95 is no conflict, and no peer is read."""
    env.rows[:] = [_row(_P1, "exp:ledger-run-1", "Tried: 50 writers\nResult: p99 40 ms", dist=0.05)]
    res = await _check(
        "Tried: 50 writers\nResult: p99 90 ms", memory_type=kind, memory_key="exp:ledger-run-2"
    )
    assert (res.verdict, res.peers, res.review) == ("clear", [], False)
    assert env.ch.sql == []


@pytest.mark.parametrize(
    "text",
    [
        "The client reads files from 10 to 50 bytes.",
        "Rates range from 1 to 2 every year.",
        "The allowance changed from 15. Up to 20 requests can wait.",
        "Our flight went from London to Paris.",
        "The train moved from Seoul to Busan.",
        "The report was rejected. Now send it.",
        "The report was approved. It is now ready.",
        "The reports were accepted. They are now ready.",
        "The request was approved. Now it is public.",
        "The report was approved, but is now ready.",
        "The gate was open. It is now locked for inspection.",
        "The transfer was $50. It is now 6 pm.",
        "The queue was enabled. It is now open to everyone.",
        "The report was rejected, now send it.",
        "The responses were accepted. Now we can ship.",
    ],
)
def test_intervals_and_separate_sentences_keep_both_endpoints(text: str) -> None:
    from server.memory.domain.conflicts import current_claims

    assert current_claims(text, text) == (text, text)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Do not retry.", "Retry instead of not retrying."),
        ("The retry limit is 12", "The retry limit changed from 12 to 40"),
        (
            "The request limit is 12 per hour.",
            "The request limit is now 40 per hour instead of 12.",
        ),
        ("The team lead is Riley.", "The team lead is now Morgan, previously Riley."),
        (
            "The primary region is North America.",
            "The primary region changed from North America to Asia Pacific.",
        ),
        ("The batch limit is 12.", "The batch limit was 12, now 40."),
        ("The batch limit is 12.", "The batch limit changed on March 1 from 12 to 40."),
        ("The timeout for GET is 100 ms.", "The timeout for GET is 200 ms, up from 100 ms."),
        ("The queue capacity is 50.", "The queue capacity is 100. It was 50."),
        ("The timeout is 30 seconds.", "The retry count changed from 5 to 30."),
        ("Read access is enabled.", "Read access went from enabled to disabled."),
        (
            "The email is old@example.test.",
            "The email changed from old@example.test to new@example.test.",
        ),
        (
            "The URL is https://example.test/original.",
            "The URL changed from https://example.test/original to https://example.test/current.",
        ),
        ("The release is 1.5.1.", "The release was updated from 1.5.1 to 1.5.2."),
        ("The release is v1.5.1.", "The release was updated from v1.5.1 to v1.5.2."),
        ("The alarm is set for 4 pm.", "The alarm is now set for 6 pm. It was 4 pm."),
        (
            "The primary is North America.",
            "The primary was North America. Now it is South America.",
        ),
        ("My team is in Rome.", "My team moved from Paris to Rome and back."),
        ("The train is in Busan.", "The train went from Seoul to Busan then back."),
        ("The limit is 30 requests.", "The timeout changed from 20 to 30 seconds."),
        ("The rate is 40.", "The rate changed from 12 to 40, then back to 12."),
        ("The flag is enabled.", "The flag used to be enabled. It is now disabled."),
        ("The gate is off.", "The gate was off, but is now on."),
        ("The target is 30.", "We changed the target from 30 to 40."),
        ("The release owner is Sam.", "We switched the release owner from Sam to Pat."),
        (
            "The current lead of the Sol reporting team is Taylor.",
            "The current lead of the Sol reporting team is now Dana, who took over from Taylor.",
        ),
        ("The lead is Riley", "The lead changed from Riley to Morgan"),
        ("The indicator is red", "The indicator has been changed from red to green"),
        ("Our office is Paris.", "Our office is now Rome. It moved from Paris."),
        ("The address is New York", "The address changed from New York to Hong Kong"),
        ("The retry limit is 12", "The retry limit was raised from 12 to 40"),
        ("The batch limit is 1,000", "The batch limit went from 1000 to 2,500"),
        ("The target is 2%", "The target increased from 2% to 4%"),
        ("The plan costs $40", "The plan changed from $40 to $50"),
        ("The timeout is 20 seconds", "The timeout changed from 20 seconds to 40 seconds"),
        ("The alarm is at 09:00", "The alarm moved from 09:00 to 10:00"),
        (
            "The meeting is March 12, 2025 at 09:00.",
            "The meeting changed from March 12, 2025 to March 18, 2025 at 09:00.",
        ),
        (
            "The meeting is at 09:00 on March 12.",
            "The meeting is now at 10:00 instead of 09:00 on March 12.",
        ),
        (
            "The meeting is at 09:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2025.",
        ),
        (
            "The meeting is at 09:00 on 12 March 2025.",
            "The meeting is now at 10:00 instead of 09:00 on 12 March 2025.",
        ),
        ("The retry limit changed from 12 to 40", "The retry limit changed from 40 to 12"),
        ("Our flight went from London to Paris.", "Our flight went from Berlin to Paris."),
        ("The train moved from Seoul to Busan.", "The train moved from Daegu to Busan."),
        ("The report was rejected. Now send it.", "The report was approved. Now send it."),
        ("The report was approved. It is now ready.", "The report was rejected. It is now ready."),
        (
            "The reports were accepted. They are now ready.",
            "The reports were declined. They are now ready.",
        ),
        (
            "The request was approved. Now it is public.",
            "The request was denied. Now it is public.",
        ),
        (
            "The report was approved, but is now ready.",
            "The report was rejected, but is now ready.",
        ),
        (
            "The gate was open. It is now locked for inspection.",
            "The gate was closed. It is now locked for inspection.",
        ),
        ("The transfer was $50. It is now 6 pm.", "The transfer was $80. It is now 6 pm."),
        (
            "The queue was enabled. It is now open to everyone.",
            "The queue was disabled. It is now open to everyone.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 is -5 degrees.",
        ),
        (
            "The temperature at station 5 is −5 degrees.",
            "The temperature at station 5 is 5 degrees.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to -5 degrees.",
        ),
        (
            "The temperature at station 5 is -5 degrees.",
            "The temperature at station 5 changed from −5 to 5 degrees.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to −5 degrees.",
        ),
        ("The report was rejected, now send it.", "The report was approved, now send it."),
        ("The server was online. Now open a ticket.", "The server was offline. Now open a ticket."),
        (
            "The batch limit was 40. Now 7 jobs are pending.",
            "The batch limit was 20. Now 7 jobs are pending.",
        ),
        (
            "The queue was enabled, now open the panel.",
            "The queue was disabled, now open the panel.",
        ),
        (
            "The status was off. Now on-call staff can read it.",
            "The status was on. Now on-call staff can read it.",
        ),
        (
            "The outage went from 09:00 to 10:00.",
            "The outage went from 08:00 to 10:00.",
        ),
        ("The check went from 9 am to 2 pm.", "The check went from 7 am to 2 pm."),
        (
            "The train arrived in Paris. It moved from Rome.",
            "The train arrived in Paris. It moved from Madrid.",
        ),
        (
            "The invoice for order 123 arrived. It was $40.",
            "The invoice for order 123 arrived. It was $60.",
        ),
        (
            "The price is $123. It was 40%.",
            "The price is $123. It was 60%.",
        ),
        (
            "The retry limit changed from 12 to 40, but then reverted.",
            "The retry limit changed from 18 to 40, but then reverted.",
        ),
        (
            "The retry limit changed from 12 to 40, then rolled back.",
            "The retry limit changed from 18 to 40, then rolled back.",
        ),
        (
            "The limit changed from 20 to 40. The next review is due on March 12.",
            "The limit changed from 20 to 40. The next review is due on March 18.",
        ),
        (
            "The meeting changed from noon to 09:00 on March 12.",
            "The meeting changed from noon to 09:00 on March 18.",
        ),
        (
            "The deadline changed from Monday to midnight on March 12.",
            "The deadline changed from Monday to midnight on March 18.",
        ),
        (
            "The alarm changed from 8 am to 9 am on 2025-04-12.",
            "The alarm changed from 8 am to 9 am on 2025-04-18.",
        ),
        (
            "The train is now in transit. It moved from Rome.",
            "The train is now in transit. It moved from London.",
        ),
        (
            "The train is now in Berlin. It moved from Rome.",
            "The train is now in Berlin. It moved from London.",
        ),
        ("The driver went from 9 to 7 Card Street.", "The driver went from 3 to 7 Card Street."),
        (
            "The rate changed from 12 to 40, then back.",
            "The rate changed from 17 to 40, then back.",
        ),
        (
            "The responses were accepted. Now we can ship.",
            "The responses were refused. Now we can ship.",
        ),
    ],
)
def test_a_change_is_not_a_restatement_of_its_previous_value(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert not same_content_words(old, new)
    assert not same_content_words(new, old)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Start the worker.", "Start the worker instead of stopping it."),
        (
            "The meeting is March 18, 2025 at 09:00.",
            "The meeting changed from March 12, 2025 to March 18, 2025 at 09:00.",
        ),
        ("The retry limit is 40", "The retry limit changed from 12 to 40"),
        ("The contact is Lee.", "The contact is Lee (formerly Sam)."),
        (
            "The primary region is Asia Pacific.",
            "The primary region changed from North America to Asia Pacific.",
        ),
        ("The target is 20%.", "The target was increased from 10% to 20%."),
        ("The threshold changed from 12 to 40.", "The threshold changed from 16 to 40."),
        (
            "The queue uses 8 retries.",
            "The queue uses 8 retries. It changed from 5 retries to 8 retries.",
        ),
        ("The retry policy is off for billing.", "The retry policy for billing was on, now off."),
        ("The retry policy for billing is off.", "The retry policy was on, now off for billing."),
        (
            "The retry policy for billing is currently off.",
            "The retry policy was on. It is now off for billing.",
        ),
        (
            "The retry policy is off. This applies to billing.",
            "The retry policy for billing was on, now off.",
        ),
        ("The gate is open.", "The gate was closed, now open."),
        (
            "The meeting is at 10:00 on 2025-04-12.",
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-12.",
        ),
        (
            "The meeting is at 10:00 on March 12.",
            "The meeting is now at 10:00 instead of 09:00 on March 12.",
        ),
        (
            "The meeting is at 10:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2025.",
        ),
        (
            "The meeting is at 10:00 on 12 March 2025.",
            "The meeting is now at 10:00 instead of 09:00 on 12 March 2025.",
        ),
        (
            "The retry limit is 40 for billing.",
            "The retry limit is 40 instead of 12 for billing.",
        ),
        ("The timeout is 200 ms.", "The timeout is 200 ms, up from 100 ms."),
        (
            "The temperature at station 1 is 5 degrees, up from 4 degrees.",
            "The temperature at station 1 is 5 degrees.",
        ),
        ("The timer is 40 seconds.", "The timer was 20 seconds. It is now 40 seconds."),
        (
            "The temperature at station 5 is -5 degrees.",
            "The temperature at station 5 changed from 5 to −5 degrees.",
        ),
        ("The flag is enabled.", "The flag was disabled. Now it is enabled."),
        ("The release owner is Kim.", "The release owner was Sam. It is now Kim."),
        ("The site is online.", "The site was offline. It is now online."),
        ("The gate is open.", "The gate was closed. Now open."),
        ("The gate is open.", "The gate was closed. Now open again."),
        ("The threshold is 11.5%.", "The threshold was 4%, now 11.5%."),
        ("Read access is disabled.", "Read access went from enabled to disabled."),
        ("The team is remote.", "The team was onsite, but is now remote."),
        (
            "The primary is South America.",
            "The primary was North America. Now it is South America.",
        ),
        ("The support team is online at 9.", "The support team is online at 9 instead of 10."),
        ("The lead is Morgan", "The lead changed from Riley to Morgan"),
        ("Our office is Rome.", "Our office is now Rome. It moved from Paris."),
        ("The price is $123.", "The price is $123. It was $60."),
        ("The target is 40%.", "The target is 40%. It was 30%."),
        ("The alarm is set for 6 pm.", "The alarm is set for 6 pm. It was 4 pm."),
        ("The retry limit is 40", "The retry limit is 40 after 12 seconds"),
        ("The retry limit is 12", "The retry limit is 12 for files from 12 to 40 bytes"),
        ("The retry limit is 40.", "The retry limit changed from 12 to 40 on March 12."),
        ("The temperature is -5 degrees.", "The temperature changed from 5 to −5 degrees."),
        ("The release owner is Pat.", "We switched the release owner from Sam to Pat."),
        ("The limit is 1,000", "The limit changed from 900 to 1000"),
    ],
)
def test_an_old_value_can_still_describe_the_same_fact(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words(old, new)
    assert same_content_words(new, old)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("distance", [0.01, 0.065, 0.16])
@pytest.mark.parametrize("minus", ["-", "−"])
@pytest.mark.parametrize(
    "text",
    [
        "The temperature at latitude {}45 is 15 degrees.",
        "The temperature at latitude {}45 is 12 degrees. The sensor is active.",
        "Latitude: {}45, Temperature: 15",
        "Latitude is {}45, temperature is 15.",
        "The temperature is 15 degrees where latitude is {}45.",
        "Longitude was {}45 and the temperature was -15 degrees.",
        "The pressure reads 1010 where the latitude is now {}45.",
        "Temperature = -15, Longitude = {}45",
        "The temperature is 15 degrees at longitude {}45.",
        "The station ID is {}5, and the temperature is 14 degrees.",
        "Temperature: 14, station number: {}5",
        "The sensor identifier is {}5 and the pressure reads 1010.",
        "The reading at probe {}45 is 15 degrees.",
        "The temperature at station {}45 is -15 degrees.",
    ],
)
async def test_a_signed_location_can_distinguish_two_identical_readings(
    env: NS, reverse: bool, distance: float, text: str, minus: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    a, b = text.format(minus), text.format("")
    old, new = (b, a) if reverse else (a, b)
    keys = ["records/first", "records/next"]
    assert not intra_batch_supersessions([old, new], keys)
    assert not intra_batch_supersessions([json.dumps(old), json.dumps(new)], keys)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), distance)]
    result = await _check(json.dumps(new), resolved_policy="newest_wins")
    assert result.verdict == "clear"
    assert not result.review and not result.peers


@pytest.mark.parametrize(
    "text",
    [
        "The temperature at latitude 45 is {}15 degrees.",
        "The temperature at latitude 45 is {}15 degrees. The sensor is active.",
        "The sensor is at latitude {}45.",
        "The latitude is {}45 degrees.",
        "The temperature is at most {}15 degrees.",
        "The probe reads {}15 degrees and the target is 15 degrees.",
        "The sensor reads {}15 degrees where the latitude is 45.",
        "The station reads {}15 and the baseline is 14.",
    ],
)
async def test_a_signed_value_at_the_same_location_can_still_conflict(env: NS, text: str) -> None:
    env.rows[:] = [_row(_P1, "records/first", json.dumps(text.format("-")), 0.065)]
    result = await _check(json.dumps(text.format("")), resolved_policy="manual_review")
    assert result.verdict == "conflict"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("a", "b"),
    [
        (
            "The temperature at latitude -45 is 15 degrees.",
            "The temperature at latitude 45 is now 15 degrees.",
        ),
        (
            "The temperature at latitude −45 is 15 degrees.",
            "The temperature at latitude 45 is 16 degrees.",
        ),
        (
            "The temperature at latitude -21.25 is -15 degrees.",
            "The temperature at latitude 21.25 is -16 degrees.",
        ),
        (
            "The temperature at station -45 changed from 9 to 10 degrees.",
            "The temperature at station 45 is 11 degrees.",
        ),
        ("Latitude: -45, temperature: 10", "Latitude: 45, temperature: 9"),
        (
            "The temperature reads 12 where longitude is 30.",
            "The temperature reads 14 where longitude is 32.",
        ),
        ('{"latitude": -45, "temperature": 15}', '{"latitude": 45, "temperature": 14}'),
        (
            '{"latitude": -45, "longitude": 5, "temperature": 15}',
            '{"temperature": 14, "longitude": -5, "latitude": -45}',
        ),
        (
            "The maximum retry count for the sync service is 12 attempts, up from 10.",
            "The maximum retry delay for the sync service is 30 seconds, up from 20.",
        ),
        (
            "The maximum retry count for the sync service changed from 10 to 12 attempts.",
            "The maximum retry delay for the sync service is now 30 seconds.",
        ),
        (
            "The minimum Storage Temperature is now 2 Degrees.",
            "The maximum storage temperature is 5 degrees.",
        ),
        (
            "The minimum storage temperature is now 2 degrees.",
            "The maximum storage temperature is 5 degrees.",
        ),
        (
            "The temperature at latitude -45 changed from 10 to 15 degrees.",
            "The temperature at latitude 45 is 15 degrees.",
        ),
        (
            "The temperature at station 1 is 5 degrees, up from 4 degrees.",
            "The temperature at station 2 is 5 degrees.",
        ),
        (
            "The minimum storage temperature changed from 2 to 4 degrees.",
            "The maximum storage temperature is 5 degrees.",
        ),
    ],
)
async def test_a_stated_change_at_another_location_or_the_other_bound_can_coexist(
    env: NS, reverse: bool, a: str, b: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    old, new = (b, a) if reverse else (a, b)
    assert not intra_batch_supersessions([json.dumps(old), json.dumps(new)], ["one", "two"])
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), 0.065)]
    result = await _check(json.dumps(new), resolved_policy="newest_wins")
    assert result.verdict == "clear"
    assert not result.review and not result.peers


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("distance", [0.01, 0.065, 0.16])
@pytest.mark.parametrize(("low", "high"), [("-5", "5"), ("−5", "6"), ("0", "0"), ("2.5", "10")])
async def test_the_ends_of_a_valid_range_can_coexist(
    env: NS, reverse: bool, distance: float, low: str, high: str
) -> None:
    a = f"The minimum storage temperature is {low} degrees."
    b = f"The maximum storage temperature is {high} degrees."
    old, new = (b, a) if reverse else (a, b)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), distance)]
    result = await _check(json.dumps(new), resolved_policy="newest_wins")
    assert result.verdict == "clear"
    assert not result.review and not result.peers


@pytest.mark.parametrize(
    "other",
    [
        "The maximum storage temperature is 4 degrees.",
        "The minimum storage temperature is 4 degrees.",
        "The maximum storage temperature is 9 kelvin.",
        "The maximum storage temperature is 9 degrees. The floor is 8.",
    ],
)
async def test_an_inverted_or_ambiguous_range_still_reaches_review(env: NS, other: str) -> None:
    a = "The minimum storage temperature is 5 degrees."
    env.rows[:] = [_row(_P1, "records/first", json.dumps(a), 0.065)]
    result = await _check(json.dumps(other), resolved_policy="manual_review")
    assert result.verdict == "conflict"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("distance", [0.01, 0.14, 0.30])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-12.",
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-18.",
        ),
        (
            "The retry limit is 40 instead of 12 for billing.",
            "The retry limit is 40 instead of 12 for shipping.",
        ),
        (
            "The retry limit changed from 12 for billing to 40.",
            "The retry limit changed from 12 for shipping to 40.",
        ),
        (
            "The meeting changed from 09:00 on Friday to 10:00.",
            "The meeting changed from 09:00 on Tuesday to 10:00.",
        ),
        (
            "The retry limit changed from 12 yesterday to 40.",
            "The retry limit changed from 12 today to 40.",
        ),
        (
            "The release owner changed from Sam in London to Pat.",
            "The release owner changed from Sam in Paris to Pat.",
        ),
        (
            "The release owner changed from Sam IN London to Pat.",
            "The release owner changed from Sam IN Paris to Pat.",
        ),
        (
            "The release owner was Sam For Billing, is now Pat.",
            "The release owner was Sam For Shipping, is now Pat.",
        ),
        (
            "The office is now in Rome. It moved from Paris In June.",
            "The office is now in Rome. It moved from Paris In July.",
        ),
        (
            "The meeting is now at 10:00 instead of 09:00 on March 12.",
            "The meeting is now at 10:00 instead of 09:00 on March 18.",
        ),
        (
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2026.",
        ),
        (
            "The alarm is at 10:00 instead of 09:00 tomorrow.",
            "The alarm is at 10:00 instead of 09:00 today.",
        ),
        (
            "The retry limit is 40, up from 12 in Asia.",
            "The retry limit is 40, up from 12 in Europe.",
        ),
        (
            "The timeout is 12, down from 20 for uploads.",
            "The timeout is 12, down from 20 for downloads.",
        ),
        (
            "The office is now in Rome. It moved from Paris in June.",
            "The office is now in Rome. It moved from Paris in July.",
        ),
        (
            "The guide is enabled instead of disabled for writer.",
            "The guide is enabled instead of disabled for reader.",
        ),
        (
            "Use the backup instead of the primary overnight.",
            "Use the backup instead of the primary today.",
        ),
        ("The latency is 1ms per MB.", "The latency is 1.0ms per Mb."),
        (
            "The transfer limit is 12 MB. Record daily.",
            "The transfer limit is 12 Mb. Record daily.",
        ),
        (
            "The retry limit is 40 MB. Record daily.",
            "The retry limit changed from 15 Mb to 40 Mb. Record daily.",
        ),
        (
            "The transfer limit is 12 MB. The reserve is 12 Mb.",
            "The transfer limit is 12 Mb. The reserve is 12 MB.",
        ),
        ("Transfer limit: 12 MB; record daily.", "Transfer limit: 12 Mb; record daily."),
        ("The transfer rate is -5 MB/s.", "The transfer rate is 5 Mb/s."),
        ("The transfer delay is 5 ms/MB.", "The transfer delay is 5 ms/Mb."),
        ("The latency is 1ms per MB.", "The latency is 1ms per Mb."),
        (
            "The timeout is 5ms on Monday.\nThe transfer limit is 1MB.",
            "The timeout is 5.0ms on Monday.\nThe transfer limit is 1Mb.",
        ),
        ("The latency is 1ms per 100 MB.", "The latency is 2ms per 100 Mb."),
        ("The latency is 1 ms per 100 MB.", "The latency is 2 ms per 100 Mb."),
        ("The latency is 1ms per 100 MB per box.", "The latency is 2ms per 100 Mb per box."),
        (
            "The retry limit is 40. This applies to billing.\nThe delay is 5 seconds.",
            "The retry limit changed from 12 to 40. This applies to billing.\nThe delay is 7 seconds.",
        ),
        (
            "The retry limit is 40. It applies to billing.\nThe service is on.",
            "The retry limit changed from 12 to 40. It applies to billing.\nThe service is off.",
        ),
        (
            "The timeout is 5ms on Monday.\nThe policy is on.",
            "The timeout is 5.0ms on Monday.\nThe policy is off.",
        ),
        (
            "The timeout is 5 ms on Monday.\nThe policy is on.",
            "The timeout is 5.0 ms on Monday.\nThe policy is off.",
        ),
    ],
)
async def test_a_qualifier_after_an_old_value_stays_in_the_comparison(
    env: NS,
    reverse: bool,
    distance: float,
    first: str,
    second: str,
) -> None:
    from server.memory.domain.conflicts import restates_current, same_content_words

    old, new = (second, first) if reverse else (first, second)
    rows = [_row(_P1, "records/first", json.dumps(old), distance)]
    result = await _check(json.dumps(new), resolved_policy="manual_review", candidate_rows=rows)
    assert result.review
    if distance == 0.01:
        assert result.verdict == "conflict"
    assert not result.duplicate_of_id
    assert not same_content_words(old, new)
    assert not restates_current(old, new)


async def test_a_weak_match_against_the_prior_limit_still_owes_a_judgement(env: NS) -> None:
    peers = [_row(_P1, "records/first", json.dumps("The retry limit is 12."), 0.19)]
    result = await _check(
        json.dumps("The retry limit changed from 12 to 40 on March 12."),
        resolved_policy="manual_review",
        candidate_rows=peers,
    )
    assert result.verdict == "clear"
    assert result.review and not result.peers


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("The retry policy is off for billing.", "The retry policy for billing was on, now off."),
        ("The retry policy for billing is off.", "The retry policy was on, now off for billing."),
        (
            "The retry policy for billing is currently off.",
            "The retry policy was on. It is now off for billing.",
        ),
        (
            "The retry policy is off. This applies to billing.",
            "The retry policy for billing was on, now off.",
        ),
        ("The gate is open.", "The gate was closed, now open."),
        (
            "The meeting is at 10:00 on 2025-04-12.",
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-12.",
        ),
        (
            "The meeting is at 10:00 on March 12.",
            "The meeting is now at 10:00 instead of 09:00 on March 12.",
        ),
        (
            "The meeting is at 10:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2025.",
        ),
        (
            "The meeting is at 10:00 on 12 March 2025.",
            "The meeting is now at 10:00 instead of 09:00 on 12 March 2025.",
        ),
        (
            "The retry limit is 40 for billing.",
            "The retry limit is 40 instead of 12 for billing.",
        ),
        ("The timeout is 200 ms.", "The timeout is 200 ms, up from 100 ms."),
        (
            "The temperature at station 1 is 5 degrees, up from 4 degrees.",
            "The temperature at station 1 is 5 degrees.",
        ),
        ("The timer is 40 seconds.", "The timer was 20 seconds. It is now 40 seconds."),
        (
            "The temperature at station 5 is -5 degrees.",
            "The temperature at station 5 changed from 5 to −5 degrees.",
        ),
        ("The flag is enabled.", "The flag was disabled. Now it is enabled."),
        ("The release owner is Kim.", "The release owner was Sam. It is now Kim."),
        ("The site is online.", "The site was offline. It is now online."),
        ("The gate is open.", "The gate was closed. Now open."),
        ("The gate is open.", "The gate was closed. Now open again."),
        ("The threshold is 11.5%.", "The threshold was 4%, now 11.5%."),
        ("The alarm is at 10:00.", "The alarm moved from 09:00 to 10:00."),
        ("The lead is Dana.", "The lead is now Dana, who took over from Taylor."),
        ("The retry limit is 40.", "The retry limit changed from 12 to 40."),
        ("The retry limit is 40.", "The retry limit changed from 12 to 40 on March 12."),
    ],
)
@pytest.mark.parametrize("distance", [0.065, 0.19])
async def test_a_current_restatement_below_the_duplicate_threshold_is_no_dispute(
    env: NS, reverse: bool, policy: str, a: str, b: str, distance: float
) -> None:
    old, new = (b, a) if reverse else (a, b)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), distance)]
    result = await _check(
        json.dumps(new),
        resolved_policy=policy,
        candidate_rows=env.rows if distance > 0.15 else None,
    )
    assert result.verdict == "clear"
    assert not result.review and not result.peers


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("The retry limit changed from 12 to 40.", "The retry limit changed from 16 to 40."),
        (
            "The retry limit is 40 for billing.",
            "The retry limit changed from 12 to 40. This applies to billing.",
        ),
        (
            "The retry limit is 40. This applies to billing.",
            "The retry limit changed from 12 to 40 for billing.",
        ),
        (
            "The retry limit is 40 for billing. Contact Pat.",
            "The retry limit changed from 12 to 40. This applies to billing. Contact Pat.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch to 40 attempts per batch."
            " This applies to billing.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit was 12 attempts per batch. It is now 40 attempts per batch for billing.",
        ),
        (
            "The retry limit is 40 attempts per batch. This applies to billing.",
            "The retry limit is 40 attempts per batch, up from 12 attempts per batch for billing.",
        ),
        (
            "The retry limit is 40 attempts per batch.",
            "The retry limit is 40 attempts per batch. It was 12 attempts per batch.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit is 40 attempts per batch for billing. It was 12 attempts per batch.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit is 40 attempts per batch for billing, up from 12 attempts per batch.",
        ),
        (
            "The retry limit is 40 requests per client each hour for billing.",
            "The retry limit is 40 requests per client each hour."
            " It was 12 requests per client each hour. This applies to billing.",
        ),
        (
            "The retry limit is 40 requests per client each hour for billing.",
            "The retry limit changed from 12 requests per client each hour for billing"
            " to 40 requests per client each hour for billing.",
        ),
        ("The lead is now Dana, previously Taylor.", "The lead is now Dana, previously Chris."),
        (
            "The altitude went from 1000 ft to 1700 ft.",
            "The altitude went from 1100 ft to 1700 ft.",
        ),
        ("The route length went from 4 km to 8 km.", "The route length went from 5 km to 8 km."),
        (
            "The stopping distance moved from 2 km to 5 km.",
            "The stopping distance moved from 3 km to 5 km.",
        ),
        ("The gate is now open, previously closed.", "The gate is open."),
        (
            "The retry policy is off for billing.",
            "The retry policy was on. It is now off for billing.",
        ),
        (
            "The retry policy is disabled for billing.",
            "The retry policy was enabled for billing. It is now disabled for billing.",
        ),
        (
            "The retry policy is off for billing.",
            "The retry policy is off for billing. It was on for billing.",
        ),
        (
            "The retry policy is off for billing.",
            "The retry policy was on for billing. It is now off.",
        ),
        (
            "The retry policy is off for billing.",
            "The retry policy was on for billing, but is now off for billing.",
        ),
        (
            "The retry policy is off for billing.",
            "The retry policy was on for billing. Now it is off for billing.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch for billing to 40 attempts per batch.",
        ),
        (
            "The retry policy is off for billing.",
            "The retry policy was on for Billing, now off for billing.",
        ),
        (
            "The retry policy is off for billing.",
            "The retry policy was on for billing. It is now off for BILLING.",
        ),
        (
            "The retry policy is off for billing.",
            "The retry policy was on for Billing. It is now off.",
        ),
        (
            "The retries are off for billing.",
            "The retries were on for billing. They are now off for Billing.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch for Billing to 40 attempts per batch for billing.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch to 40 attempts per batch for Billing.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit is 40 attempts per batch for BILLING. It was 12 attempts per batch for billing.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch to 40 attempts per batch. This applies to Billing.",
        ),
        (
            "The retry policy is off for billing. Contact Pat.",
            "The retry policy was on for billing, now off. Contact Pat.",
        ),
        (
            "The retry policy is off for billing. Contact Pat.",
            "The retry policy was on for Billing. It is now off for billing. Contact Pat.",
        ),
        (
            "The retry policy is off for billing. Contact Pat.",
            "The retry policy is off for Billing. It was on for billing. Contact Pat.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing. Contact Pat.",
            "The retry limit changed from 12 attempts per batch for billing to 40 attempts per batch. Contact Pat.",
        ),
        (
            "The retry policy is off for billing. Contact Pat.",
            "The retry policy was on, now off for billing. Contact Pat.",
        ),
        (
            "Contact Pat. The retry limit is 40 attempts per day.",
            "Contact Pat. The retry limit changed from 12 attempts per day to 40 attempts per day.",
        ),
        (
            "Contact Pat. The retry policy is off.",
            "Contact Pat. The retry policy was on. It is now off.",
        ),
        (
            "Contact Pat. The retry limit is 40.",
            "Contact Pat. The retry limit is 40. It was 12.",
        ),
        (
            "Test plan. Ask first. The retry policy is off for billing. Contact Pat.",
            "Test plan. Ask first. The retry policy was on for billing, now off. Contact Pat.",
        ),
        (
            "Read the note. The retry limit is 40 attempts per batch for billing. Contact Pat.",
            "Read the note. The retry limit changed from 12 attempts per batch to 40 attempts per batch."
            " This applies to Billing. Contact Pat.",
        ),
        (
            "The retry policy is off for billing. Contact Pat.",
            "The retry policy is off for billing instead of on. Contact Pat.",
        ),
        (
            "The retry policy is off for billing. Do not contact Pat.",
            "The retry policy was on for billing, now off. Do not contact Pat.",
        ),
        (
            "The retry policy is off for billing. Reset the counter before retrying.",
            "The retry policy was on for billing, now off. Reset the counter before retrying.",
        ),
        (
            "Never log requests. The retry limit is 40 attempts.",
            "Never log requests. The retry limit changed from 12 to 40 attempts.",
        ),
        ("The timeout is 40 min.", "The timeout changed from 12 min to 40 min."),
        ("The success rate is 40%.", "The success rate changed from 12% to 40%."),
        ("The timeout is 40 seconds.", "The timeout changed from 12 to 40 seconds."),
        ("The timeout is 40ms.", "The timeout changed from 12ms to 40ms."),
        ("The timeout is 40ms.", "The timeout changed from 12 ms to 40ms."),
        ("The limit is 40MB.", "The limit changed from 12MB to 40MB."),
        ("The timeout is 40ms.", "The timeout changed from 12 to 40ms."),
        ("The timeout is 40ms.", "The timeout was 12, now 40ms."),
        ("The timeout is 40 seconds.", "The timeout was 12, now 40 seconds."),
        ("The project lead is now Dana, formerly Lee.", "The project lead is Dana."),
        (
            "The altitude rose from 1200 ft to 1700 ft.",
            "The altitude rose from 1500 ft to 1700 ft.",
        ),
        ("The speed dropped from 1200 to 900.", "The speed dropped from 1500 to 900."),
        ("The temperature fell from 40 to 25.", "The temperature fell from 31 to 25."),
        ("The rent rose from 1000 to 1700.", "The rent rose from 1200 to 1700."),
        ("The delay is now 500 ms, previously 200 ms.", "The delay is 500 ms."),
        ("The retry limit went from 2 to 8.", "The retry limit went from 6 to 8."),
        ("The daily quota went from 800 to 1100.", "The daily quota went from 900 to 1100."),
        ("The budget went from 800 to 1100.", "The budget went from 900 to 1100."),
        ("The population went from 1200 to 1500.", "The population went from 1300 to 1500."),
        ("The population went from 1999 to 2024.", "The population went from 2001 to 2024."),
        ("The sales total went from 1000 to 1700.", "The sales total went from 1100 to 1700."),
        (
            "The revenue went from 1000 USD to 2000 USD.",
            "The revenue went from 1100 USD to 2000 USD.",
        ),
        ("The altitude went from 800 ft to 1100 ft.", "The altitude went from 900 ft to 1100 ft."),
        ("The batch size went from 1200 to 1600.", "The batch size went from 1300 to 1600."),
        ("The cost went from 830 USD to 1230 USD.", "The cost went from 930 USD to 1230 USD."),
        (
            "The retry delay is 40ms, up from 12ms at station 1.",
            "The retry delay is 40ms at station 1.",
        ),
        (
            "The retry delay was 12 ms, now 40 ms at station 1.",
            "The retry delay is 40 ms at station 1.",
        ),
        (
            "The retry delay is 40 ms, previously 12 ms in production.",
            "The retry delay is 40 ms in production.",
        ),
        (
            "The retry delay was 12 s, now 40 s in production.",
            "The retry delay is 40 s in production.",
        ),
        (
            "The retry delay went from 12 ms to 40 ms in production.",
            "The retry delay is 40 ms in production.",
        ),
        (
            "The retry delay is 40ms, up from 12ms at station −1.",
            "The retry delay is 40ms at station −1.",
        ),
        (
            "The retry delay is 40 ms, up from 12 ms on server 1.",
            "The retry delay is 40 ms on server 1.",
        ),
        (
            "The meeting is at 10:00 on Tuesday.",
            "The meeting is on Tuesday at 10:00 instead of 09:00.",
        ),
        (
            "The meeting is on Tuesday at 09:00.",
            "The meeting is at 09:00 on Tuesday instead of Monday.",
        ),
        (
            "The meeting is at 09:00 on March 18, 2025.",
            "The meeting is on March 18, 2025 at 09:00 instead of March 12, 2025.",
        ),
        (
            "The meeting is on March 12 at 10 am.",
            "The meeting is at 10 am on March 12 instead of 9 am.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is on Tuesday at 8 a.m. instead of Monday.",
        ),
        (
            "The meeting is at 8 a.m. on Tuesday.",
            "The meeting is on Tuesday at 8 a.m. instead of 7 a.m.",
        ),
        (
            "The meeting is at 9:00 p.m. on Tuesday.",
            "The meeting is on Tuesday at 9:00 p.m. instead of 8:00 p.m.",
        ),
        (
            "The delay is 2ms. The limit is 1/2 second.",
            "The delay is 2ms. The limit changed from 1/3 second to 1/2 second.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 a.m. on Tuesday.",
        ),
        (
            "The meeting is on March 12 at 9:00 p.m.",
            "The meeting is at 9:00 p.m. on March 12.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 am on Tuesday.",
        ),
        (
            "The delay is 2ms. The deadline is 3/12.",
            "The delay is 2ms. The deadline changed from 3/8 to 3/12.",
        ),
        (
            "The delay is 2ms. The deadline is 3/12.",
            "The delay is 2ms. The deadline is 3/12 instead of 3/8.",
        ),
        (
            "The delay is 2ms. The shutdown date is 3/12.",
            "The delay is 2ms. The shutdown date changed from 3/8 to 3/12.",
        ),
        (
            "The delay is 2ms. The shutdown date is 3/12.",
            "The delay is 2ms. The shutdown date is 3/12 instead of 3/8.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 A.M. on Tuesday instead of Monday.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 A.M. on Tuesday.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 a.m. on tuesday instead of Monday.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8AM on TUESDAY instead of MONDAY.",
        ),
        (
            "The limit changed from 20 to 40. The deadline is 3/12.",
            "The limit changed from 20 to 40. The deadline changed from 3/8 to 3/12.",
        ),
        (
            "The limit changed from 20 to 40. The deadline is 3/12.",
            "The limit changed from 20 to 40. The deadline is 3/12 instead of 3/8.",
        ),
        (
            "The delay is 2ms. The deadline is 2027-03-12.",
            "The delay is 2ms. The deadline is 2027-03-12 instead of 2027-03-11.",
        ),
        (
            "The deadline is 2027-03-12.",
            "The deadline is 2027-03-12 instead of 2027-03-11.",
        ),
        (
            "The limit changed from 20 to 40. The deadline is 3/12/2027.",
            "The limit changed from 20 to 40. The deadline changed from 3/8/2027 to 3/12/2027.",
        ),
        ("The latency went from 800 ms to 1100 ms.", "The latency went from 900 ms to 1100 ms."),
        *[
            (template.format("is 2ms"), template.format("changed from 1ms to 2ms"))
            for template in [
                "The limit changed from 20 to 40. The delay {}. The gate is open.",
                "The delay {}. The limit changed from 20 to 40. The gate is open.",
                "The delay {}. The gate is open. The limit changed from 20 to 40.",
                "The gate is open. The delay {}. The limit changed from 20 to 40.",
            ]
        ],
        *[
            (f"The delay is 2ms. {tail}{left}", f"The delay {change}. {tail}{right}")
            for tail in [
                "The deadline changed from March 9 to March 12",
                "The retry count changed from 20 to 40",
                "The retry count changed from 20 to 40. The gate is open",
                "The response time changed from 5ms to 6ms",
            ]
            for change in ["is 2ms, up from 1ms", "changed from 1ms to 2ms"]
            for left, right in [(".", "."), (".", ""), ("", ".")]
        ],
    ],
)
async def test_newest_wins_does_not_retire_a_change_that_agrees_on_the_present(
    env: NS, reverse: bool, a: str, b: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    old, new = (b, a) if reverse else (a, b)
    for distance, verdict in [(0.065, "clear"), (0.02, "duplicate")]:
        env.rows[:] = [_row(_P1, "records/first", json.dumps(old), distance)]
        result = await _check(
            json.dumps(new), memory_key="records/next", resolved_policy="newest_wins"
        )
        assert result.verdict == verdict
        assert not result.refined_peers and not result.review
    assert not intra_batch_supersessions([old, new], ["records/first", "records/next"])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("distance", [0.06, 0.02])
async def test_only_the_restatement_leaves_the_disputed_pairs(
    env: NS, reverse: bool, distance: float
) -> None:
    second_id = "22222222-2222-2222-2222-222222222222"
    env.rows[:] = [
        _row(_P1, "first", "The alarm is at 10:00.", distance),
        _row(second_id, "second", "The alarm is at 09:00.", 0.07),
    ]
    if reverse:
        env.rows.reverse()
    result = await _check("The alarm moved from 09:00 to 10:00.", resolved_policy="manual_review")
    assert result.verdict == "conflict"
    assert [p.memory_id for p in result.peers] == [second_id]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The retry policy is on for billing.",
            "The retry policy was on for billing, but is now off for billing.",
        ),
        (
            "The retry policy is on for billing.",
            "The retry policy was on for billing. It is now off for shipping.",
        ),
        (
            "The retry limit is 12 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch for billing to 40 attempts per batch.",
        ),
        (
            "The retry limit is 12 events per 1000 calls.",
            "The retry limit changed from 12 events per 1000 calls to 40 events per 100 calls.",
        ),
        (
            "The retry limit is 12 events per 1000.",
            "The retry limit changed from 12 events per 1000 to 40 events per 100.",
        ),
        (
            "The retry limit is 12 events per 1000 calls.",
            "The retry limit changed from 12 events per 1000 calls to 40 events per 1000 clients.",
        ),
        (
            "The retry limit is 12 attempts per day for billing.",
            "The retry limit changed from 12 attempts per day for Billing to 40 attempts per batch for billing.",
        ),
        (
            "The retry limit is 12 events per 1000 calls for billing.",
            "The retry limit changed from 12 events per 1000 calls for billing to 40 events per 100 calls.",
        ),
        (
            "The retry limit is 12 attempts per day for billing.",
            "The retry limit was 12 attempts per day for billing, now 40 attempts per batch.",
        ),
        (
            "The retry limit is 12 events per 1000 calls for billing.",
            "The retry limit is 40 events per 100 calls for billing. It was 12 events per 1000 calls.",
        ),
        (
            "The retry limit is 12 attempts per day.",
            "The retry limit changed from 12 attempts per day to 40 attempts per batch.",
        ),
    ],
)
async def test_an_earlier_service_does_not_make_a_change_a_duplicate(
    env: NS, reverse: bool, first: str, second: str
) -> None:
    old, new = (second, first) if reverse else (first, second)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), 0.02)]
    result = await _check(
        json.dumps(new), memory_key="records/next", resolved_policy="manual_review"
    )
    assert result.review and result.verdict == "conflict"
    assert not result.duplicate_of_id


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("threshold", [0.85, 0.97])
@pytest.mark.parametrize(
    "period",
    [
        "March 12",
        "two weeks",
        "Monday",
        "the first month",
        "the 12th",
        "the 3/12/2025 window",
        "the 2025-03-12 outage",
        "the 08:30 run",
        "the next 12h",
        "2 weeks",
        "2.5 hours",
        "12h",
        "the 2-week interval",
        "the two-week interval",
        "the 08:30-09:30 window",
        "the March-April window",
        "mid-March",
        "the 6pm run",
        "Wed 12th",
    ],
)
@pytest.mark.parametrize(
    "change",
    [
        "was 2ms for {period}, now 1ms",
        "was 2ms for {period}. It is now 1ms",
        "used to be 2ms for {period}, but is now 1ms",
        "changed from 2ms for {period} to 1ms",
        "changed from 2ms in production for {period} to 1ms",
        "was 2ms for {period} in production, now 1ms",
        "is 1ms. It was 2ms for {period}",
        "is 1ms, previously 2ms for {period}",
    ],
)
@pytest.mark.parametrize("peer", ["is 1ms", "changed from 4ms to 1ms", "was 4ms, now 1ms"])
async def test_a_period_on_the_first_amount_does_not_move_with_a_change(
    env: NS, reverse: bool, threshold: float, period: str, change: str, peer: str
) -> None:
    changed = "The retry delay " + change.format(period=period) + "."
    site = " in production" if "in production" in change else ""
    note = f"The retry delay {peer}{site} for {period}."
    await _expect_dispute(env, reverse, threshold, changed, note)


@pytest.mark.parametrize("service", ["billing-2025", "api.v2", "node 12", "billing/v2", "api-12th"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_a_numbered_service_stays_the_same_across_a_change(
    env: NS, service: str, reverse: bool
) -> None:
    change = f"The retry delay was 2ms for {service}, now 1ms."
    note = f"The retry delay is 1ms for {service}."
    old, new = (note, change) if reverse else (change, note)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), 0.08)]
    result = await _check(
        json.dumps(new), memory_key="records/next", resolved_duplicate_threshold=0.85
    )
    assert result.verdict == "duplicate"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("threshold", [0.85, 0.97])
@pytest.mark.parametrize("when", ["until Monday", "before launch", "on Monday", "at 10:00"])
@pytest.mark.parametrize(
    "change",
    [
        "was 2ms {when}, now 1ms for billing",
        "was 2ms {when}. It is now 1ms for billing",
        "was 2ms {when}, now it is 1ms for billing",
        "was 2ms {when}; but now it is 1ms for billing",
        "changed from 2ms {when} to 1ms for billing",
        "was 2ms {when} for billing, now 1ms",
        "was 2ms for billing {when}, now 1ms",
        "is 1ms for billing instead of 2ms {when}",
    ],
)
async def test_a_deadline_on_the_old_delay_does_not_move_to_the_new_one(
    env: NS, reverse: bool, threshold: float, when: str, change: str
) -> None:
    changed = "The retry delay " + change.format(when=when) + "."
    note = f"The retry delay is 1ms for billing {when}."
    await _expect_dispute(env, reverse, threshold, changed, note)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("threshold", [0.85, 0.97])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The retry delay was 2ms {when}. It is now 1ms for billing on {day}.",
            "The retry delay is 1ms {when} for billing on {day}.",
        ),
        (
            "The retry delay changed from 2ms {when} to 1ms for billing on {day}.",
            "The retry delay is 1ms for billing {when} on {day}.",
        ),
    ],
)
@pytest.mark.parametrize("when", ["at 10:00", "before launch", "until Monday", "on March 11"])
@pytest.mark.parametrize("day", ["March 12", "March 12, 2025", "2025-03-12"])
async def test_a_date_on_the_new_amount_keeps_the_earlier_deadline(
    env: NS, reverse: bool, threshold: float, first: str, second: str, when: str, day: str
) -> None:
    await _expect_dispute(
        env, reverse, threshold, first.format(when=when, day=day), second.format(when=when, day=day)
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("threshold", [0.85, 0.97])
@pytest.mark.parametrize("day", ["March 13", "March 13, 2025", "2025-03-13"])
@pytest.mark.parametrize("site", ["", " in production"])
@pytest.mark.parametrize("peer", ["changed from 2ms to 1ms", "is 1ms"])
async def test_a_date_on_each_claim_can_be_the_dispute(
    env: NS, reverse: bool, threshold: float, day: str, site: str, peer: str
) -> None:
    await _expect_dispute(
        env,
        reverse,
        threshold,
        f"The retry delay changed from 2ms to 1ms{site} on March 12.",
        f"The retry delay {peer}{site} on {day}.",
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("threshold", [0.85, 0.97])
@pytest.mark.parametrize("suffix", ["", " This applies to billing.", " Keep the queue open."])
@pytest.mark.parametrize(
    "peer",
    [
        "changed on {day} from 2ms to 1ms",
        "changed from 2ms to 1ms on {day}",
        "is 1ms on {day}",
    ],
)
@pytest.mark.parametrize(
    "change", ["changed from 2ms to 1ms on {day}", "changed on {day} from 2ms to 1ms"]
)
async def test_a_date_on_a_change_survives_a_followup(
    env: NS, reverse: bool, threshold: float, suffix: str, peer: str, change: str
) -> None:
    from server.memory.domain.conflicts import same_content_words

    def report(statement: str, day: str) -> str:
        return "The retry delay " + statement.format(day=day) + "." + suffix

    first = report(change, "March 12")
    await _expect_dispute(env, reverse, threshold, first, report(peer, "March 13"))
    assert same_content_words(first, report(peer, "March 12"))


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("threshold", [0.85, 0.97])
@pytest.mark.parametrize(
    "history", [". It was", ", previously", ", formerly", ", down from", " instead of"]
)
@pytest.mark.parametrize(
    "when",
    [
        "until Monday",
        "at 10:00",
        "on March 12",
        "on 2025-03-12",
        "at 10 am",
        "on March 12th",
        "in March",
        "on 3/12",
        "for March 12",
        "for Monday",
        "for the first week",
        "for two weeks",
        "for the next 30 minutes",
        "for Q2",
        "for next year",
        "for tomorrow",
        "for a second",
        "for three hours in production",
        "in production for March 12",
    ],
)
@pytest.mark.parametrize("peer", ["is 1ms", "changed from 4ms to 1ms", "was 4ms, now 1ms"])
async def test_a_date_on_a_past_reading_does_not_date_the_present(
    env: NS, reverse: bool, threshold: float, history: str, when: str, peer: str
) -> None:
    await _expect_dispute(
        env,
        reverse,
        threshold,
        f"The retry delay is 1ms{history} 2ms {when}.",
        f"The retry delay {peer} {when}.",
    )


@pytest.mark.parametrize(
    "site",
    ["in production", "on node 2", "for billing in production", "at station 1", "for billing"],
)
@pytest.mark.parametrize(
    "change",
    [
        "changed from 2ms {site} to 1ms {site} on March 12",
        "changed on March 12 from 2ms to 1ms {site}",
        "was 2ms {site}, now 1ms {site} on March 12",
    ],
)
@pytest.mark.parametrize("suffix", ["", " Ask the operator."])
def test_a_change_dates_the_measurement_and_keeps_the_site(
    site: str, change: str, suffix: str
) -> None:
    from server.memory.domain.conflicts import same_content_words

    changed = "The retry delay " + change.format(site=site) + "." + suffix
    for day in ("", " on March 12", " on March 13"):
        note = f"The retry delay is 1ms {site}{day}." + suffix
        agrees = day != " on March 13"
        assert same_content_words(note, changed) is agrees
        assert same_content_words(changed, note) is agrees


@pytest.mark.parametrize("history", [". It was", ", formerly", ", down from", " instead of"])
def test_a_repeated_site_already_qualifies_the_present_amount(history: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    claim = "The retry delay is 1ms in prod.east for billing."
    change = f"The retry delay is 1ms in prod.east{history} 2ms for billing in prod.east."
    for left, right in ((claim, change), (change, claim)):
        assert same_content_words(left, right)
        assert not same_content_words(left, right.replace("prod.east", "prod.west"))


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("threshold", [0.85, 0.97])
@pytest.mark.parametrize("baseline", ["is 40s", "changed from 22s to 40s"])
@pytest.mark.parametrize("limit", ["is 8", "changed from 3 to 8"])
async def test_a_later_change_uses_the_date_of_its_own_claim(
    env: NS, reverse: bool, threshold: float, baseline: str, limit: str
) -> None:
    from server.memory.domain.conflicts import same_content_words

    changed = (
        "The timeout changed from 12s to 40s. The retry limit changed on March 12 from 4 to 8."
    )
    peer = f"The timeout {baseline}. The retry limit {limit} on March "
    await _expect_dispute(env, reverse, threshold, changed, peer + "14.")
    assert same_content_words(changed, peer + "12.")
    assert same_content_words(peer + "12.", changed)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("threshold", [0.85, 0.97])
@pytest.mark.parametrize(
    "template",
    [
        "The rollout {decision} and the retry delay is 1ms at station {station}.",
        "The retry delay at station {station} is 1ms, but the rollout {decision}.",
        "The rollout {decision}; the station ID is {station} and the retry delay is 1ms.",
        "The rollout {decision} (the retry delay is 1ms at station {station}).",
        "The rollout {decision} — the retry delay is 1ms at station {station}.",
        "The delay is 1ms at station {station} (the rollout {decision}).",
        "The rollout {decision} — the delay is 1ms on node {station}.",
        "The rollout {decision} because the delay is 1ms on node {station}.",
        "The rollout {decision} when the delay is 1ms on node {station}.",
        "The rollout {decision} with the delay set to 1ms at station {station}.",
        "The rollout {decision} (the retry delay is 1ms for service {station}).",
        "The retry delay is 1ms for service {station} (the rollout {decision}).",
        "The retry delay is 1ms for billing — the rollout {decision}.",
        "The retry delay is 1ms for billing since the rollout {decision}.",
        "The retry delay is 1ms for service {station} when the rollout {decision}.",
    ],
)
async def test_a_site_cannot_explain_an_independent_decision(
    env: NS, reverse: bool, threshold: float, template: str
) -> None:
    left = template.format(decision="passed", station=1)
    right = template.format(decision="failed", station=2)
    await _expect_dispute(env, reverse, threshold, left, right)


async def _expect_dispute(
    env: NS, reverse: bool, threshold: float, changed: str, note: str
) -> None:
    old, new = (note, changed) if reverse else (changed, note)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), 0.08)]
    result = await _check(
        json.dumps(new),
        memory_key="records/next",
        resolved_duplicate_threshold=threshold,
        resolved_policy="manual_review",
    )
    assert result.verdict == "conflict" and result.review
    assert not result.duplicate_of_id


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "intro",
    ["", "The timeout is 3ms. ", "Prepare invoices for the archive. Check the service settings. "],
)
@pytest.mark.parametrize("amount", [1, 2, 4])
@pytest.mark.parametrize("threshold", [0.85, 0.97])
@pytest.mark.parametrize(
    "change",
    [
        "The retry delay is 1ms in production, down from 2ms for billing in production.",
        "The retry delay is 1ms in production, down from 2ms in production for billing. This applies to billing.",
        "The retry delay for billing is 1ms in production, down from 2ms in production. This applies to billing.",
        "For billing in production, the retry delay is 1ms. This applies to billing.",
        "The retry delay is 1ms in production for billing, down from 2ms for billing.",
        "The retry delay changed from 2ms in production to 1ms in production for billing.",
        "The retry delay was 2ms in production, now 1ms for billing in production.",
        "The retry delay changed from 2ms in production to 1ms in production. This applies to billing.",
        "The retry delay changed from 2ms in production for billing to 1ms in production for billing.",
        "The retry delay changed from 2ms in production for billing to 1ms in production.",
        "The retry delay was 2ms in production for billing, now 1ms in production. This applies to billing.",
        "The retry delay was 2ms for billing in production, now 1ms in production.",
        "The retry delay is 1ms in production instead of 2ms in production for billing.",
        "The retry delay is 1ms in production for billing, down from 2ms for billing in production.",
    ],
)
async def test_a_repeated_location_can_name_the_service_on_the_earlier_amount(
    env: NS, reverse: bool, amount: int, change: str, intro: str, threshold: float
) -> None:
    note = intro + f"The retry delay is {amount}ms in production for billing."
    change = intro + change
    old, new = (change, note) if reverse else (note, change)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), 0.10)]
    result = await _check(
        json.dumps(new), memory_key="records/next", resolved_duplicate_threshold=threshold
    )
    match = "duplicate" if threshold == 0.85 else "clear"
    assert result.verdict == (match if amount == 1 else "conflict")


@pytest.mark.parametrize("distance", [0.01, 0.08])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "other",
    [
        "The timeout changed from 12 min to 40 seconds.",
        "The timeout changed from 12min to 40 seconds.",
        "The timeout changed from 12ms to 40 seconds.",
        "The timeout changed from 2ms to 40 seconds.",
        "The timeout changed from 12 ms to 40 seconds.",
        "The timeout changed from 12 hr to 40 seconds.",
        "The timeout changed from 12% to 40 seconds.",
        "The timeout changed from 12 kg to 40 seconds.",
    ],
)
async def test_a_short_unit_still_has_to_match_the_current_unit(
    env: NS, reverse: bool, other: str, distance: float
) -> None:
    claim = "The timeout is 40 seconds."
    old, new = (claim, other) if reverse else (other, claim)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), distance)]
    result = await _check(json.dumps(new), memory_key="records/next")
    assert result.verdict == "conflict" and result.review


@pytest.mark.parametrize(
    "after",
    [
        "It went back on.",
        "It was reset.",
        "This change was never applied.",
        "It did not happen.",
        "Reset it to the old value.",
        "Contact Pat. It was rolled back.",
    ],
)
def test_a_shared_rollback_or_denial_still_qualifies_the_change(after: str) -> None:
    from server.memory.domain.conflicts import restates_current, same_content_words

    first = f"The retry policy is off for billing. {after}"
    second = f"The retry policy was on for billing, now off. {after}"
    assert not restates_current(first, second)
    assert not same_content_words(first, second)


@pytest.mark.parametrize(
    ("prior", "value"),
    [
        ("12%", "40 requests per batch"),
        ("12 kg", "40 lb"),
        ("12km", "40 mi"),
        ("12 min", "40 seconds"),
        ("12 hr", "40 min"),
        ("12ms", "40 seconds"),
        ("12MB", "40GB"),
        ("12.5mg", "40 kg"),
        ("12°C", "40°F"),
        ("1ms", "2s"),
        ("12MiB/s", "40GiB/s"),
        ("12MB/s", "40Mb/s"),
        ("12 MB", "40 Mb"),
        ("12MW", "40mW"),
        ("12MB", "12Mb"),
        ("12.5ms", "12.5s"),
        ("12rpm", "40gpm"),
        ("12ppm", "40rpm"),
        ("$12", "€40"),
    ],
)
@pytest.mark.parametrize(
    "change",
    [
        "changed from {prior} to {value}",
        "was {prior}, now {value}",
        "is {value}, up from {prior}",
        "is {value} instead of {prior}",
    ],
)
def test_a_compact_measure_cannot_change_units_in_a_restatement(
    prior: str, value: str, change: str
) -> None:
    from server.memory.domain.conflicts import restates_current, same_content_words

    first = f"The limit is {value}."
    second = "The limit " + change.format(prior=prior, value=value) + "."
    for left, right in ((first, second), (second, first)):
        assert not restates_current(left, right)
        assert not same_content_words(left, right)


@pytest.mark.parametrize(
    "other",
    [
        "The retry policy was on for billing, now off. Contact Lee.",
        "The retry policy was on for billing. It is now off for billing. Contact Lee.",
        "The retry policy was on for billing. It is now off for shipping. Contact Pat.",
        "The retry policy was on for billing. It is now off. Contact Pat. It went back on.",
    ],
)
def test_a_current_service_match_still_requires_the_following_sentences(other: str) -> None:
    from server.memory.domain.conflicts import restates_current

    claim = "The retry policy is off for billing. Contact Pat."
    assert not restates_current(claim, other)
    assert not restates_current(other, claim)


@pytest.mark.parametrize(
    "change",
    [
        "The retry limit changed from 12 attempts per day to 40 attempts per batch for billing.",
        "The retry limit is 40 attempts per batch. It was 12 attempts per day for billing.",
        "The retry limit is 40 attempts per batch. It was 12 attempts per batch for shipping.",
        "The retry limit is 40 attempts per batch for billing. It was 12 seconds.",
        "The retry limit is 40 attempts per batch for billing. It was 12 attempts per batch for shipping.",
        "The retry limit changed from 12 attempts per batch for shipping to 40 attempts per batch for billing.",
        "The retry limit changed from 12 attempts per batch to 40 attempts per batch for shipping.",
        "The retry limit changed from 12 to 40 attempts per batch. This applies to billing. Ask Pat.",
    ],
)
def test_a_rate_restatement_must_match_the_units_target_and_remaining_text(change: str) -> None:
    from server.memory.domain.conflicts import restates_current

    claim = "The retry limit is 40 attempts per batch for billing."
    assert not restates_current(claim, change)
    assert not restates_current(change, claim)


@pytest.mark.parametrize(
    ("unit", "other"),
    [
        ("events per 1000", "events per 100"),
        ("events per 1000 calls", "events per 1000 clients"),
        ("rows per tenant_2", "rows per tenant_1"),
        ("requests per 50 users per day", "requests per 25 users per day"),
    ],
)
def test_a_rate_restatement_must_match_each_denominator(unit: str, other: str) -> None:
    from server.memory.domain.conflicts import restates_current

    current = f"The retry limit is 40 {unit} for billing."
    for ending in ("", " for billing"):
        assert restates_current(current, current + f" It was 12 {unit}{ending}.")
        assert not restates_current(current, current + f" It was 12 {other}{ending}.")
        assert not restates_current(
            current, f"The retry limit changed from 12 {other} to 40 {unit} for billing."
        )


@pytest.mark.parametrize("object_name", ["server", "node", "station", "cluster"])
def test_the_target_of_an_update_is_not_its_date(object_name: str) -> None:
    from server.memory.domain.conflicts import current_claims, same_content_words

    a, b = (f"The maximum retry count changed on {object_name} {n} from 12 to 40." for n in (1, 2))
    assert current_claims(a, b) == (a, b)
    assert not same_content_words(a, b)


@pytest.mark.parametrize(("value", "previous"), [("1", False), ("12", True), ("7", False)])
def test_a_date_alone_cannot_name_the_old_limit(value: str, previous: bool) -> None:
    from server.memory.domain.conflicts import current_claims, quotes_old_value

    change = "The retry limit changed on March 1 from 12 to 40."
    other = f"The retry limit is {value}."
    current, claim = current_claims(change, other)
    assert quotes_old_value(change, current, claim) is previous


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("The minimum request timeout is 12ms.", "The maximum request timeout is 14ms."),
        ("The retry count is 1 attempt.", "The retry delay is 14ms."),
        ("The request timeout is 1.0ms.", "The request timeout is 1 ms."),
    ],
)
async def test_readings_can_be_compatible_after_the_same_intro(
    env: NS, reverse: bool, a: str, b: str
) -> None:
    intro = "Check the settings. Confirm the service. "
    old, new = (b, a) if reverse else (a, b)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(intro + old), 0.08)]
    result = await _check(json.dumps(intro + new), resolved_policy="manual_review")
    assert result.verdict == "clear"
    assert not result.review and not result.peers


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("distance", [0.01, 0.08])
@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("The transfer limit is 12MB.", "The transfer limit is 12Mb."),
        ("The transfer limit is 12MB/s.", "The transfer limit is 12Mb/s."),
        ("The transfer limit is 12 MB.", "The transfer limit is 12 Mb."),
        ("The power limit is 12MW.", "The power limit is 12mW."),
        ("The request timeout is 1.2ms.", "The request timeout is 12ms."),
        ("The request timeout is 1.2 ms.", "The request timeout is 12 ms."),
        ("The alarm is at 5:30.", "The alarm is at 530."),
        ("The service fee is 12%.", "The service fee is 12."),
        ("The service fee is $12.", "The service fee is €12."),
    ],
)
async def test_a_number_or_symbol_survives_word_matching(
    env: NS, reverse: bool, distance: float, a: str, b: str
) -> None:
    old, new = (b, a) if reverse else (a, b)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(old), distance)]
    result = await _check(json.dumps(new), resolved_policy="manual_review")
    assert result.verdict == "conflict"
    assert result.review and [peer.memory_id for peer in result.peers] == [_P1]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The retry delay for billing changed from 12 to 40 ms.",
            "The retry delay for billing changed from 12 to 60 seconds.",
        ),
        (
            "The timeout on server 1 changed from 12 to 40 ms.",
            "The timeout on server 1 changed from 12 to 60 seconds.",
        ),
        ("The retry delay went from 12 to 40 ms.", "The retry delay went from 12 to 60 seconds."),
        (
            "The retry delay for billing rose from 12 to 40 ms.",
            "The retry delay for billing rose from 12 to 60 seconds.",
        ),
        (
            "The request timeout moved from 12 to 40 ms.",
            "The request timeout moved from 12 to 60 seconds.",
        ),
        (
            "The retry delay changed from 12 ms to 40 ms.",
            "The retry delay changed from 12 ms to 41 seconds.",
        ),
        ("The retry delay is 40 ms.", "The retry delay changed from 12 ms to 41 seconds."),
        (
            "The retry delay changed from 12 ms to 40 seconds.",
            "The retry delay changed from 12 ms to 41 minutes.",
        ),
        ("The retry delay was 12 ms, now 40 ms.", "The retry delay was 12 ms, now 41 seconds."),
        (
            "The retry delay is 40 ms, up from 12 ms.",
            "The retry delay is 41 seconds, up from 12 ms.",
        ),
        (
            "The retry delay changed from 12 ms to 40 ms for billing.",
            "The retry delay changed from 12 ms to 41 seconds for billing.",
        ),
        (
            "The retry delay is 40 seconds, up from 12ms in production.",
            "The retry delay is 12ms in production.",
        ),
        (
            "The timeout is 1 ms. The retry delay is 40 seconds, up from 12ms at station 1.",
            "The timeout is 1 ms. The retry delay is 12ms at station 1.",
        ),
    ],
)
async def test_a_change_of_unit_cannot_retire_a_different_reading(
    env: NS, reverse: bool, first: str, second: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    old, new = map(json.dumps, (second, first) if reverse else (first, second))
    env.rows[:] = [_row(_P1, "records/first", old, 0.001)]
    result = await _check(new, memory_key="records/next", resolved_policy="newest_wins")
    assert result.verdict == "conflict"
    assert not intra_batch_supersessions([old, new], ["first", "second"])


@pytest.mark.parametrize(
    ("first", "second", "duplicate"),
    [
        ("The delay for billing is 1 ms.", "The delay for billing is 1.0 ms.", True),
        ("The timeout on server 1 is 1 ms.", "The timeout on server 1 is 1.0 ms.", True),
        ("The request timeout is 1 ms.", "The request timeout is 1.0ms.", True),
        ("The request timeout is 1 ms.", "The request timeout is 1.0 ms.", True),
        ("The transfer limit is 12 MB.", "The transfer limit is 14 Mb.", False),
        ("The pump rate is 12 rpm.", "The pump rate is 14 gpm.", False),
        ("The request timeout is 12 ms.", "The request timeout is 12 s.", False),
        ("The service fee is 12%.", "The service fee is 12.", False),
        ("The power limit is 12 MW.", "The power limit is 14 mW.", False),
        ("The request timeout is 01ms.", "The request timeout is 1ms.", True),
        ("The request timeout is 1,000ms.", "The request timeout is 1000 ms.", True),
        ("The temperature is −5.0°C.", "The temperature is -5°C.", True),
        ("The pump rate is 12rpm.", "The pump rate is 14gpm.", False),
        ("The transfer limit is 12MB.", "The transfer limit is 14Mb.", False),
        ("The download speed is 12MB/s.", "The upload speed is 14MB/s.", False),
        (
            "The temperature at station 12A is 15°C.",
            "The temperature at station 12B is 16°C.",
            False,
        ),
    ],
)
def test_compact_notation_cannot_retire_a_record_on_its_own(
    first: str, second: str, duplicate: bool
) -> None:
    from server.memory.domain.conflicts import (
        intra_batch_supersessions,
        restates_current,
        same_content_words,
    )

    for before, after in ((first, second), (second, first)):
        assert restates_current(before, after) is duplicate
        assert same_content_words(before, after) is duplicate
        assert not intra_batch_supersessions([before, after], ["first", "second"])
        assert not intra_batch_supersessions(
            [json.dumps(before), json.dumps(after)], ["first", "second"]
        )


def test_a_compact_measure_keeps_all_digits_and_the_attached_unit() -> None:
    from server.memory.domain.conflicts import value_tokens

    assert value_tokens("12ms, 2ms, 12.5mg, 40GB, 7°C and 120MiB/s") == {
        "12ms",
        "2ms",
        "12.5mg",
        "40gb",
        "7°c",
        "120mib/s",
    }


@pytest.mark.parametrize("raw", ["-5", "−5"])
def test_a_minus_sign_changes_a_value_but_a_date_is_not_a_negative_number(raw: str) -> None:
    from server.memory.domain.conflicts import canonical, value_tokens

    assert canonical(raw) != canonical("5")
    assert value_tokens(raw) == {"-5"}
    assert value_tokens("2025-04-12") == {"2025", "04", "12"}
    assert canonical("FAQ-5") == canonical("FAQ5")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("distance", [0.02, 0.065])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The meeting changed from noon to 09:00 on March 12.",
            "The meeting changed from noon to 09:00 on March 18.",
        ),
        (
            "The deadline changed from Monday to midnight on March 12.",
            "The deadline changed from Monday to midnight on March 18.",
        ),
        (
            "The alarm changed from 8 am to 9 am on 2025-04-12.",
            "The alarm changed from 8 am to 9 am on 2025-04-18.",
        ),
        (
            "The trip went from 8 December to 26 December.",
            "The trip went from 9 December to 26 December.",
        ),
        ("The outage went from 8 Sep to 30 Sep.", "The outage went from 9 Sep to 30 Sep."),
        ("The road closure went from 5 km to 8 km.", "The road closure went from 4 km to 8 km."),
        (
            "The mountain trail rose from 1200 ft to 1700 ft.",
            "The mountain trail rose from 1500 ft to 1700 ft.",
        ),
        ("The road dropped from 1200 ft to 900 ft.", "The road dropped from 1500 ft to 900 ft."),
        ("The river fell from 1500 m to 700 m.", "The river fell from 1300 m to 700 m."),
        ("The path rose from 8 to 16 metres.", "The path rose from 11 to 16 metres."),
        ("Repairs moved from 4 mi to 10 mi.", "Repairs moved from 6 mi to 10 mi."),
        (
            "The alert went from 12 seconds to 30 seconds.",
            "The alert went from 18 seconds to 30 seconds.",
        ),
        ("The outage went from 210 ms to 450 ms.", "The outage went from 250 ms to 450 ms."),
        (
            "The retry limit changed from 12 to 40, then returned to its original value.",
            "The retry limit changed from 18 to 40, then returned to its original value.",
        ),
        (
            "The cap changed from 12 to 40 before returning to its old value.",
            "The cap changed from 18 to 40 before returning to its old value.",
        ),
        (
            "The retry limit changed from 12 to 40 but was reset to its prior value.",
            "The retry limit changed from 18 to 40 but was reset to its prior value.",
        ),
        ("The report is ready, previously approved.", "The report is ready, previously rejected."),
        ("The report is ready, formerly approved.", "The report is ready, formerly rejected."),
        ("The gate is open, previously accepted.", "The gate is open, previously refused."),
        (
            "The order number is 25, previously 15 days.",
            "The order number is 25, previously 20 days.",
        ),
        (
            "The policy is now public, previously allowed.",
            "The policy is now public, previously blocked.",
        ),
        (
            "The train moved from 14 Street to 34 Street.",
            "The train moved from 23 Street to 34 Street.",
        ),
        ("The workshop went from 1000 to 1700.", "The workshop went from 1100 to 1700."),
        (
            "The outage went from 1000 HKT to 1200 HKT.",
            "The outage went from 1100 HKT to 1200 HKT.",
        ),
        ("The project went from 1999 to 2024.", "The project went from 2000 to 2024."),
        ("The conference went from 1300 to 1600.", "The conference went from 1430 to 1600."),
        ("Maintenance went from 1300 to 1600.", "Maintenance went from 1330 to 1600."),
        ("The handover went from 2100 to 600.", "The handover went from 2200 to 600."),
        (
            "The exhibition went from 1100 BRT to 1440 BRT.",
            "The exhibition went from 1200 BRT to 1440 BRT.",
        ),
        ("The exhibition went from 1897 to 1901.", "The exhibition went from 1898 to 1901."),
        ("The reign went from 1567 to 1582.", "The reign went from 1568 to 1582."),
        (
            "The train went from 14 Street to 34 Street.",
            "The train went from 23 Street to 34 Street.",
        ),
        (
            "The traveler went from 125 Street to 181 Street.",
            "The traveler went from 145 Street to 181 Street.",
        ),
        ("The driver went from 35 Road to 50 Road.", "The driver went from 45 Road to 50 Road."),
        (
            "The maintenance window went from 0800 UTC to 1100 UTC.",
            "The maintenance window went from 0900 UTC to 1100 UTC.",
        ),
        ("The shift went from 2100 GMT to 0600 GMT.", "The shift went from 2200 GMT to 0600 GMT."),
        ("The event went from 8 CET to 10 CET.", "The event went from 9 CET to 10 CET."),
        (
            "The maintenance window went from 0800 to 1100.",
            "The maintenance window went from 0900 to 1100.",
        ),
        ("The outage went from 830 to 2400.", "The outage went from 930 to 2400."),
        (
            "The outage went from 0830 hours to 2300 hours.",
            "The outage went from 0930 hours to 2300 hours.",
        ),
        ("The trip went from 8 April to 22 April.", "The trip went from 9 April to 22 April."),
        ("The shift went from 830 PDT to 1730 PDT.", "The shift went from 930 PDT to 1730 PDT."),
        ("The tour went from 8 Sept to 26 Sept.", "The tour went from 9 Sept to 26 Sept."),
        (
            "The backup window went from 0830Z to 1100Z.",
            "The backup window went from 0930Z to 1100Z.",
        ),
    ],
)
async def test_independent_details_are_neither_a_restatement_nor_a_duplicate(
    env: NS, reverse: bool, distance: float, first: str, second: str
) -> None:
    before, after = (second, first) if reverse else (first, second)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(before), distance)]
    result = await _check(
        json.dumps(after), memory_key="records/next", resolved_policy="manual_review"
    )
    assert result.verdict == "conflict"
    assert not result.duplicate_of_id


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize("distance", [0.01, 0.10])
@pytest.mark.parametrize(
    "intro",
    [
        "",
        "The timeout is 1 ms. ",
        "The timeout is 1 ms, down from 2 ms. ",
        "The limit is 1.5 MB. The gate is on. ",
    ],
)
@pytest.mark.parametrize(
    "scope",
    [
        "at station 1.",
        "at station 1. The gate is open.",
        "at station 1 for billing.",
        "at station 1 for billing. It handles invoices.",
        "in production for billing.",
        "in production for billing. The gate is open.",
    ],
)
@pytest.mark.parametrize(
    ("peer", "current"),
    [("12ms", "40ms"), ("40ms", "40ms"), ("12ms", "40 seconds"), ("40 seconds", "40 seconds")],
)
async def test_a_measurement_keeps_its_history_between_shared_sentences(
    env: NS,
    reverse: bool,
    policy: str,
    distance: float,
    intro: str,
    scope: str,
    peer: str,
    current: str,
) -> None:
    first = f"{intro}The retry delay is {peer} {scope}"
    second = f"{intro}The retry delay is {current}, up from 12ms {scope}"
    old, new = map(json.dumps, (second, first) if reverse else (first, second))
    env.rows[:] = [_row(_P1, "records/first", old, distance)]
    result = await _check(new, memory_key="records/next", resolved_policy=policy)
    if peer == "40ms":
        assert result.verdict == ("duplicate" if distance == 0.01 else "clear")
        assert not result.review
    else:
        assert result.verdict == "conflict" and result.review


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize("distance", [0.01, 0.1])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The retry delay is 1ms in production. This applies to billing. The retry policy is off in production for billing.",
            "The retry delay is 1ms, down from 2ms in production. This applies to billing. The retry policy is off in production for billing.",
        ),
        (
            "The retry delay is 1ms for billing in production.",
            "The retry delay changed from 2ms to 1ms in production. This applies to billing.",
        ),
        (
            "The retry delay for billing is 1ms at station 1.",
            "The retry delay is 1ms, down from 2ms for billing at station 1.",
        ),
        (
            "The retry delay is 1ms for billing in production. The retry policy is off in production for billing.",
            "The retry delay is 1ms, down from 2ms for billing in production. The retry policy is off in production for billing.",
        ),
        (
            "The retry delay is 1ms in production for billing. The retry policy is off for billing in production.",
            "The retry delay is 1ms, down from 2ms in production for billing. The retry policy is off for billing in production.",
        ),
        (
            "The retry delay is 1ms at station 1 for billing:api. The retry policy is off for billing:api at station 1.",
            "The retry delay is 1ms, down from 2ms at station 1 for billing:api. The retry policy is off for billing:api at station 1.",
        ),
        (
            "The retry delay is 1ms at station 1 for api-1/sync.v1. The retry policy is off for api-1/sync.v1 at station 1.",
            "The retry delay is 1ms, down from 2ms at station 1 for api-1/sync.v1. The retry policy is off for api-1/sync.v1 at station 1.",
        ),
        (
            "The retry limit is now 40. It was 12.",
            "The retry limit is now 40. It was 20.",
        ),
        (
            "The timeout is 1 ms, down from 2 ms. The retry limit is now 40. It was 12.",
            "The timeout is 1 ms, down from 2 ms. The retry limit is now 40. It was 20.",
        ),
        (
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms in production. Reset the timer.",
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms, up from 12 ms in production. Reset the timer.",
        ),
        (
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms in production. Do not reset the counters.",
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms, up from 12 ms in production. Do not reset the counters.",
        ),
        (
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms in production. Don't reset the timer.",
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms, up from 12 ms in production. Don't reset the timer.",
        ),
        (
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms in production. Reset the timer.",
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms instead of 12 ms in production. Reset the timer.",
        ),
    ],
)
async def test_the_current_reading_agrees_across_different_histories(
    env: NS, reverse: bool, policy: str, distance: float, first: str, second: str
) -> None:
    old, new = map(json.dumps, (second, first) if reverse else (first, second))
    env.rows[:] = [_row(_P1, "records/first", old, distance)]
    result = await _check(new, memory_key="records/next", resolved_policy=policy)
    assert result.verdict == ("duplicate" if distance == 0.01 else "clear")
    assert not result.review


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize(
    "change", ["is 40ms, up from 12ms", "changed from 12ms to 40ms", "is now 40ms. It was 12ms"]
)
@pytest.mark.parametrize("limit", ["12ms", "40ms"])
async def test_a_shared_scoped_opening_does_not_hide_a_new_delay(
    env: NS, reverse: bool, policy: str, change: str, limit: str
) -> None:
    intro = "The timeout is 1ms, down from 2ms. This applies to billing. The retry delay "
    first, second = f"{intro}is {limit}.", f"{intro}{change}."
    old, new = map(json.dumps, (second, first) if reverse else (first, second))
    env.rows[:] = [_row(_P1, "records/first", old, 0.01)]
    result = await _check(new, memory_key="records/next", resolved_policy=policy)
    assert result.verdict == ("duplicate" if limit == "40ms" else "conflict")
    assert result.review == (limit != "40ms")


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The gate is off and the retry count is 3 attempts.",
            "The gate is on and the retry delay is 5 seconds.",
        ),
        (
            "The gate is off. The retry count is 3 attempts.",
            "The gate is on. The retry delay is 5 seconds.",
        ),
        (
            "The retry count is 3 attempts; the gate is off.",
            "The retry delay is 5 seconds; the gate is on.",
        ),
        (
            "The limit is 5, the retry count is 3 attempts.",
            "The limit is 10, the retry delay is 5 seconds.",
        ),
        (
            "The retry count is 3 attempts or the gate is off.",
            "The retry delay is 5 seconds or the gate is on.",
        ),
        (
            "The connection limit is 10 and the retry count is 3 attempts.",
            "The connection limit is 20 and the retry delay is 5 seconds.",
        ),
        (
            "The retry delay is 2ms for billing in production.",
            "The retry delay changed from 2ms to 1ms in production. This applies to billing.",
        ),
    ],
)
async def test_a_measurement_cannot_hide_a_dispute(
    env: NS, reverse: bool, policy: str, first: str, second: str
) -> None:
    old, new = map(json.dumps, (second, first) if reverse else (first, second))
    env.rows[:] = [_row(_P1, "records/first", old, 0.001)]
    result = await _check(new, memory_key="records/next", resolved_policy=policy)
    assert result.verdict == "conflict" and result.review


@pytest.mark.parametrize(
    ("follow_up", "separate"),
    [
        ("The new limit is 40 attempts.", False),
        ("The current limit is 40.0 attempts per batch.", False),
        ("The new limit is 41 attempts.", True),
        ("The new limit is 40 seconds.", True),
        ("The new limit is 40 attempts per user.", True),
        ("The new limit is 40 attempts for shipping.", True),
        ("The delay is 40 seconds.", True),
        ("The threshold is 40 attempts.", True),
    ],
)
def test_a_repeated_limit_adds_no_second_change(follow_up: str, separate: bool) -> None:
    old = "The maximum retry count is 12 attempts per batch."
    new = f"The maximum retry count changed from 12 to 40 attempts per batch. {follow_up}"
    assert conflict_rules.several_changes(old, new) is separate
    assert conflict_rules.several_changes(new, old) is separate


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize(
    ("short", "repeat"),
    [
        ("40 attempts.", True),
        ("40.0 attempts per batch.", True),
        ("41 attempts.", False),
        ("40 seconds.", False),
        ("40 attempts per user.", False),
        ("40 attempts for shipping.", False),
    ],
)
@pytest.mark.parametrize(
    ("subject", "amount", "site"),
    [
        ("The maximum retry count", "40", ""),
        ("The maximum retry count", "40.0", ""),
        ("The maximum retry count", "40", " in production"),
        ("The timeout is 1 ms, down from 2 ms. The maximum retry count", "40.0", " in production"),
        ("The max retry count", "40", ""),
        ("The retry limit for billing", "40", ""),
        ("The request cap for billing in production", "40", ""),
        ("The timeout is 1 ms. The retry limit for billing", "40", ""),
        ("The timeout is 1 ms. The request cap for billing in production", "40", ""),
    ],
)
async def test_a_second_limit_must_agree_with_the_first(
    env: NS,
    reverse: bool,
    policy: str,
    subject: str,
    amount: str,
    site: str,
    short: str,
    repeat: bool,
) -> None:
    old = f"{subject} changed from 9 to {amount} attempts per batch{site}."
    revised = subject.replace("1 ms, down from 2 ms", "1ms, down from 3ms")
    new = f"{revised} changed from 12 to 40 attempts per batch{site}. The new limit is {short}"
    first, second = (new, old) if reverse else (old, new)
    assert conflict_rules.same_content_words(first, second) is repeat
    assert conflict_rules.several_changes(first, second) is not repeat
    for distance in (0.001, 0.08):
        env.rows[:] = [_row(_P1, "records/first", json.dumps(first), distance)]
        verdict = await _check(
            json.dumps(second), memory_key="records/next", resolved_policy=policy
        )
        if repeat and distance == 0.08:
            assert verdict.verdict == "clear"
            assert not verdict.review and not verdict.peers
        else:
            assert verdict.verdict == ("duplicate" if repeat else "conflict")
            assert verdict.review is not repeat


@pytest.mark.parametrize("station", ["5", "−5"])
def test_the_station_number_is_not_the_old_temperature(station: str) -> None:
    from server.memory.domain.conflicts import current_claims, quotes_old_value

    other = f"The temperature at station {station} is 5 degrees."
    for value in ("5", "15", "-5"):
        change = f"The temperature at station {station} changed from {value} to -5 degrees."
        a, b = current_claims(other, change)
        assert quotes_old_value(change, b, a) == (value == "5")


def test_an_alarm_change_must_quote_the_whole_time() -> None:
    from server.memory.domain.conflicts import current_claims, quotes_old_value

    other = "The alarm is at 09:59."
    change = "The alarm moved from 10:59 to 09:42."
    a, b = current_claims(other, change)
    assert not quotes_old_value(change, b, a)


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("The temperature is -5 degrees.", "The temperature changed from -5 to 5 degrees."),
        ("The temperature is 5 degrees.", "The temperature changed from 5 to −5 degrees."),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to -5 degrees.",
        ),
        (
            "The temperature at station 5 is -5 degrees.",
            "The temperature at station 5 changed from −5 to 5 degrees.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to −5 degrees.",
        ),
        ("The temperature is −0.5 degrees.", "The temperature changed from -0.5 to 0.5 degrees."),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40 on March 12."),
        (
            "The retry limit for server 12 is 12.",
            "The retry limit for server 12 changed from 12 to 40.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to 15 degrees.",
        ),
        (
            "The maintainer for project Robin is Robin.",
            "The maintainer for project Robin changed from Robin to Pat.",
        ),
        (
            "The retry limit is 12 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch to 40 attempts per batch for billing.",
        ),
        (
            "The retry limit is 12 attempts per batch.",
            "The retry limit is 40 attempts per batch. It was 12 attempts per batch.",
        ),
        (
            "The timeout is 12 seconds.",
            "The timeout is 40 seconds. It changed from 12 seconds.",
        ),
        (
            "The retry limit is 12 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch for billing"
            " to 40 attempts per batch for billing.",
        ),
        (
            "The retry limit is 12 requests per client each hour for billing.",
            "The retry limit changed from 12 requests per client each hour "
            "to 40 requests per client each hour. This applies to billing.",
        ),
        (
            "The retry limit is 12 attempts per batch for billing.",
            "The retry limit is 40 attempts per batch instead of 12 attempts per batch for billing.",
        ),
        (
            "The retry limit is 12.",
            "The retry limit changed from 12 to 40. Another service has a limit of 12.",
        ),
        (
            "The lead is Sam.",
            "The lead changed from Sam to Kim. Another team works with Sam.",
        ),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40 on 2025-04-12."),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40 on March 12, 2025."),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40 on 12 March 2025."),
        ("The retry limit is 12.", "The retry limit is 40. Another service has a limit of 12."),
        (
            "The retry limit is 12.",
            "The retry limit was 12. It is now 40. Another service has a limit of 12.",
        ),
        ("The lead is Sam.", "The lead is Kim. Another team works with Sam."),
        ("The release owner is Sam.", "We switched the release owner from Sam to Pat."),
        (
            "The maintenance window went from 8 to 10 pm.",
            "The maintenance window went from 9 to 10 pm.",
        ),
        ("The outage went from 8 to 10:30.", "The outage went from 9 to 10:30."),
        ("The meeting went from 8 to 10.", "The meeting went from 9 to 10."),
        ("The shift went from 22 to 6.", "The shift went from 23 to 6."),
        ("The outage went from 8 to 9.", "The outage went from 7 to 9."),
        (
            "The retry limit changed from 12 to 40 and was changed back.",
            "The retry limit changed from 24 to 40 and was changed back.",
        ),
        (
            "The retry limit changed from 12 to 40 but is back to its original value.",
            "The retry limit changed from 24 to 40 but is back to its original value.",
        ),
        (
            "The retry limit never changed from 12 to 40.",
            "The retry limit never changed from 24 to 40.",
        ),
        (
            "The limit has not been changed from 12 to 40.",
            "The limit has not been changed from 24 to 40.",
        ),
        (
            "The lead was never switched from Kim to Lee.",
            "The lead was never switched from Sam to Lee.",
        ),
        ("The lead hasn't changed from Kim to Lee.", "The lead hasn't changed from Sam to Lee."),
        (
            "The train is now on time. It moved from Rome.",
            "The train is now on time. It moved from Berlin.",
        ),
        (
            "The service is now back online. It moved from Paris.",
            "The service is now back online. It moved from Madrid.",
        ),
        ("The temperature is -5 degrees.", "The temperature is 5 degrees."),
        (
            "The current office of the Atlas design team is now Rome. It moved from Paris.",
            "The current office of the Atlas design team is Paris.",
        ),
        (
            "The current lead of the Sol reporting team is Taylor.",
            "The current lead of the Sol reporting team is now Dana, who took over from Taylor.",
        ),
        (
            "The request limit is 12 per hour.",
            "The request limit is now 40 per hour instead of 12.",
        ),
        ("The batch limit is 12.", "The batch limit was 12, now 40."),
        ("The batch limit is 12.", "The batch limit changed on March 1 from 12 to 40."),
        ("The timeout for GET is 100 ms.", "The timeout for GET is 200 ms, up from 100 ms."),
        ("The queue capacity is 50.", "The queue capacity is 100. It was 50."),
        ("The alarm is set for 4 pm.", "The alarm is now set for 6 pm. It was 4 pm."),
        (
            "The primary is North America.",
            "The primary was North America. Now it is South America.",
        ),
        ("The office is in Montréal.", "The office is now in Zurich. It moved from Montréal."),
        ("The report is ready. It was approved.", "The report is ready. It was rejected."),
        (
            "The request is queued. It was approved by Jo.",
            "The request is queued. It was denied by Jo.",
        ),
        (
            "The release is ready. It was delayed twice.",
            "The release is ready. It was delayed once.",
        ),
        ("The migration is done. It was dry run 2.", "The migration is done. It was dry run 3."),
        ("Our flight went from London to Paris.", "Our flight went from Berlin to Paris."),
        ("The train moved from Seoul to Busan.", "The train moved from Daegu to Busan."),
        ("The report was rejected. Now send it.", "The report was approved. Now send it."),
        ("The report was approved. It is now ready.", "The report was rejected. It is now ready."),
        (
            "The reports were accepted. They are now ready.",
            "The reports were declined. They are now ready.",
        ),
        (
            "The request was approved. Now it is public.",
            "The request was denied. Now it is public.",
        ),
        (
            "The report was approved, but is now ready.",
            "The report was rejected, but is now ready.",
        ),
        (
            "The gate was open. It is now locked for inspection.",
            "The gate was closed. It is now locked for inspection.",
        ),
        ("The transfer was $50. It is now 6 pm.", "The transfer was $80. It is now 6 pm."),
        (
            "The queue was enabled. It is now open to everyone.",
            "The queue was disabled. It is now open to everyone.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 is -5 degrees.",
        ),
        (
            "The temperature at station 5 is −5 degrees.",
            "The temperature at station 5 is 5 degrees.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to -5 degrees.",
        ),
        (
            "The temperature at station 5 is -5 degrees.",
            "The temperature at station 5 changed from −5 to 5 degrees.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to −5 degrees.",
        ),
        ("The report was rejected, now send it.", "The report was approved, now send it."),
        ("The server was online. Now open a ticket.", "The server was offline. Now open a ticket."),
        (
            "The batch limit was 40. Now 7 jobs are pending.",
            "The batch limit was 20. Now 7 jobs are pending.",
        ),
        (
            "The queue was enabled, now open the panel.",
            "The queue was disabled, now open the panel.",
        ),
        (
            "The status was off. Now on-call staff can read it.",
            "The status was on. Now on-call staff can read it.",
        ),
        (
            "The outage went from 09:00 to 10:00.",
            "The outage went from 08:00 to 10:00.",
        ),
        ("The check went from 9 am to 2 pm.", "The check went from 7 am to 2 pm."),
        (
            "The train arrived in Paris. It moved from Rome.",
            "The train arrived in Paris. It moved from Madrid.",
        ),
        (
            "The invoice for order 123 arrived. It was $40.",
            "The invoice for order 123 arrived. It was $60.",
        ),
        (
            "The price is $123. It was 40%.",
            "The price is $123. It was 60%.",
        ),
        (
            "The retry limit changed from 12 to 40, but then reverted.",
            "The retry limit changed from 18 to 40, but then reverted.",
        ),
        (
            "The retry limit changed from 12 to 40, then rolled back.",
            "The retry limit changed from 18 to 40, then rolled back.",
        ),
        (
            "The limit changed from 20 to 40. The next review is due on March 12.",
            "The limit changed from 20 to 40. The next review is due on March 18.",
        ),
        (
            "The meeting changed from noon to 09:00 on March 12.",
            "The meeting changed from noon to 09:00 on March 18.",
        ),
        (
            "The deadline changed from Monday to midnight on March 12.",
            "The deadline changed from Monday to midnight on March 18.",
        ),
        (
            "The alarm changed from 8 am to 9 am on 2025-04-12.",
            "The alarm changed from 8 am to 9 am on 2025-04-18.",
        ),
        (
            "The train is now in transit. It moved from Rome.",
            "The train is now in transit. It moved from London.",
        ),
        (
            "The train is now in Berlin. It moved from Rome.",
            "The train is now in Berlin. It moved from London.",
        ),
        ("The driver went from 9 to 7 Card Street.", "The driver went from 3 to 7 Card Street."),
        (
            "The rate changed from 12 to 40, then back.",
            "The rate changed from 17 to 40, then back.",
        ),
        (
            "The retry limit is 12 events per 1000 for billing.",
            "The retry limit changed from 12 events per 1000 to 40 events per 1000 for billing.",
        ),
        (
            "The retry limit is 12 requests per 1,000 clients.",
            "The retry limit is 40 requests per 1,000 clients. It was 12 requests per 1,000 clients.",
        ),
        (
            "The responses were accepted. Now we can ship.",
            "The responses were refused. Now we can ship.",
        ),
    ],
)
async def test_a_stored_change_keeps_the_current_value_in_either_write_order(
    env: NS,
    reverse: bool,
    old: str,
    new: str,
) -> None:
    before, after = (old, new) if not reverse else (new, old)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(before), 0.02)]
    res = await _check(json.dumps(after), memory_key="records/next")
    assert res.verdict == "conflict"
    assert not res.duplicate_of_id


@pytest.mark.parametrize(
    ("statement", "warning"),
    [
        ("The backup is complete.", "It was never restored."),
        ("The service handles uploads.", "It was not tested."),
        ("The service is running.", "It was stopped yesterday."),
    ],
)
def test_a_negative_qualification_is_not_just_an_earlier_value(
    statement: str, warning: str
) -> None:
    from server.memory.domain.conflicts import same_content_words

    more = json.dumps(f"{statement} {warning}")
    assert not same_content_words(json.dumps(statement), more)
    assert not same_content_words(more, json.dumps(statement))


@pytest.mark.asyncio
async def test_a_write_that_quotes_the_limit_it_replaces_stays_in_review(env: NS) -> None:
    env.rows[:] = [
        _row(
            _P1,
            "sync/old",
            "The maximum retry count for the sync service is 12 attempts per batch.",
            0.02,
        )
    ]
    res = await _check(
        "The maximum retry count for the sync service changed from 12 to 40 attempts per batch. The new limit is 40 attempts.",
        memory_key="sync/new",
    )
    assert res.verdict == "conflict"
    assert not res.duplicate_of_id


@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The retry policy for billing is on in production.",
            "The retry policy is off for billing in production.",
        ),
        (
            "The retry policy for billing is currently on in production.",
            "The retry policy is off in production for billing.",
        ),
        (
            "The retry policy for billing is now on in production.",
            "The retry policy is off in production. This applies to billing.",
        ),
        (
            "The retry policy is on for billing in production.",
            "The retry policy is off. This applies to billing in production.",
        ),
        ("The retry policy is on for billing.", "The retry policy for billing is now off."),
        ("The retry policy for billing is on.", "The Retry Policy is currently off for billing."),
        ("The retry policy is on for billing.", "The Retry Policy for billing is off."),
        (
            "The retry policy for billing is now on.",
            "The retry policy is off. This applies to billing.",
        ),
        ("The retry policy is on for billing.", "The retry policy is now off for billing."),
        ("The retry policy is on for billing.", "The Retry Policy for billing was on, now off."),
        ("The retry policy is on for billing.", "The retry policy for billing is off."),
        ("The retry policy for billing is on.", "The retry policy is off for billing"),
        (
            "The timeout is 1ms. The retry policy for billing is on.",
            "The timeout is 1.0 ms. The retry policy is off for billing.",
        ),
        (
            "The retry policy is on for billing.",
            "The retry policy is off. This applies to billing.",
        ),
    ],
)
async def test_a_policy_with_the_opposite_state_is_never_a_duplicate(
    env: NS, policy: str, reverse: bool, first: str, second: str
) -> None:
    from server.memory.domain.conflicts import same_content_words

    old, new = map(json.dumps, (second, first) if reverse else (first, second))
    env.rows[:] = [_row(_P1, "records/first", old, 0.001)]
    result = await _check(new, memory_key="records/next", resolved_policy=policy)
    assert not result.duplicate_of_id
    assert result.verdict == "conflict"
    assert not same_content_words(old, new)


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize(
    "left,right,disputed",
    [
        (
            "The retry delay changed from 12 ms to 40 seconds on server 1.",
            "The retry delay is 40 seconds on server 2.",
            False,
        ),
        (
            "The retry delay is 40 ms on server 1.",
            "The retry delay is 40 seconds on server 1.",
            True,
        ),
        (
            "The retry delay is 40 ms on server 1.",
            "The retry delay is 40 seconds on server 01.",
            True,
        ),
        (
            "The retry delay was 12ms, now 40 seconds in production.",
            "The retry delay changed from 12ms to 50 seconds in staging.",
            False,
        ),
        (
            "The retry delay is 40 seconds in production.",
            "The retry delay is 50 seconds in staging.",
            False,
        ),
        ("The retry delay is 40 seconds in production.", "The retry delay is 50 seconds.", True),
        (
            "The retry delay is 40 seconds in production. The gate is on.",
            "The retry delay is 40 seconds in staging. The gate is off.",
            True,
        ),
        (
            "The rollout was approved and the retry delay is 1ms in production.",
            "The rollout was rejected and the retry delay is 1ms in staging.",
            True,
        ),
        (
            "The rollout passed, and the retry delay is 1ms for billing.",
            "The rollout failed, and the retry delay is 1ms for shipping.",
            True,
        ),
        (
            "The retry delay is 1ms for billing, and the retry limit is 20.",
            "The retry delay is 1ms for billing, and the retry limit is 30.",
            True,
        ),
        (
            "The temperature is 3 degrees at station 1, global retry limit 2.",
            "The temperature is 3 degrees at station 2, global retry limit 4.",
            True,
        ),
        (
            "The current temperature is 4 at station 1 with 2 retries.",
            "The current temperature is 4 at station 2 with 4 retries.",
            True,
        ),
        (
            "The global retry limit is 12 and the temperature is 5 degrees at station 1.",
            "The global retry limit is 40 and the temperature is 5 degrees at station 2.",
            True,
        ),
        (
            "The temperature at station 1 is 5 degrees but the global retry limit is 12.",
            "The temperature at station 2 is 5 degrees but the global retry limit is 40.",
            True,
        ),
        (
            "The gate is off but the temperature is 5 degrees at station 1.",
            "The gate is on but the temperature is 5 degrees at station 2.",
            True,
        ),
        (
            "The retry delay is 2 ms for MB records.",
            "The retry delay changed from 1 s for MB records to 1 ms.",
            True,
        ),
        (
            "The retry delay is 2 ms for MB records.",
            "The retry delay changed from 1 s for billing to 1 ms.",
            True,
        ),
        (
            "The retry delay is 1 ms for MB records.",
            "The retry delay changed from 2 ms to 1 ms for Mb records.",
            True,
        ),
        (
            "The retry delay was 2ms, now 1ms for MB records.",
            "The retry delay was 3ms, now 4ms for Mb records.",
            True,
        ),
        (
            "The retry delay was 2 ms, now 1 ms. This applies to MB records.",
            "The retry delay was 3 ms, now 4 ms. This applies to Mb records.",
            True,
        ),
        (
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in MB.",
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in MB.",
            "The timeout is 1.0 ms. The delay is 5 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in MB.",
            "The timeout is 1.0 ms. The delay is 5.0 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The retry delay is 14 ms for version 2 in MB mode.",
            "The retry delay is 12 ms for version 2 in Mb mode.",
            True,
        ),
        (
            "The timeout is 1 ms. Measure transfer sizes in MB.",
            "The timeout is 1.0 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The timeout is 1 ms. Measure transfer sizes in MB.",
            "The timeout is 1 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The retry delay is 12ms. Measure transfer sizes in MB.",
            "The retry delay is 14ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The retry delay is 12 ms for MB records.",
            "The retry delay is 14 ms for Mb records.",
            True,
        ),
        ("The upload payload is 12 MB.", "The download payload is 12 Mb.", False),
        (
            "The upload payload is 12MB in staging.",
            "The upload payload is 14Mb in production.",
            False,
        ),
        ("The upload payload is 12MB in staging.", "The upload payload is 14Mb in staging.", True),
        ("The upload and download limit is 2 MB.", "The download limit is 3 MB.", True),
        (
            "The retry count is 12 and the upload payload is 5 MB.",
            "The retry count is 40 and the download payload is 6 MB.",
            True,
        ),
        (
            "The gate is off but the retry delay is 5 seconds in staging.",
            "The gate is on but the retry delay is 5 seconds in production.",
            True,
        ),
    ],
)
async def test_only_independent_readings_skip_the_queue(
    env: NS, reverse: bool, policy: str, left: str, right: str, disputed: bool
) -> None:
    prefix = "Check the settings. "
    before, after = (right, left) if reverse else (left, right)
    env.rows[:] = [_row(_P1, "records/first", json.dumps(prefix + before), 0.001)]
    result = await _check(
        json.dumps(prefix + after), memory_key="records/next", resolved_policy=policy
    )
    assert result.verdict == ("conflict" if disputed else "clear")
    assert result.review is disputed
    assert not result.duplicate_of_id and not result.refined_peers


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize("measure", ["wait", "delay", "timeout"])
async def test_a_duration_and_count_with_the_same_number_are_not_duplicates(
    env: NS, policy: str, reverse: bool, measure: str
) -> None:
    first = "The retry count is 12 attempts."
    second = f"The {measure} is 12 seconds."
    old, new = map(json.dumps, (second, first) if reverse else (first, second))
    env.rows[:] = [_row(_P1, "records/first", old, 0.001)]
    result = await _check(new, memory_key="records/next", resolved_policy=policy)
    assert result.verdict == "clear" and not result.review
    assert not result.duplicate_of_id and not result.peers


@pytest.mark.asyncio
async def test_a_channel_name_is_not_a_measurement(env: NS) -> None:
    before = json.dumps("The default channel is upload.")
    env.rows[:] = [_row(_P1, "records/first", before, 0.001)]
    result = await _check(
        json.dumps("The default channel is download."), resolved_policy="manual_review"
    )
    assert result.verdict == "conflict" and result.review


@pytest.mark.asyncio
async def test_a_one_word_update_is_a_conflict_not_a_duplicate(env: NS) -> None:
    env.rows[:] = [
        _row(_P1, "ivo_lark_profession", "Ivo Lark works in the field of politician", 0.02)
    ]
    res = await _check("Ivo Lark works in the field of soldier", memory_key="lark_field")
    assert res.verdict == "conflict"


@pytest.mark.asyncio
async def test_templated_substitution_supersedes_under_newest_wins_only(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.rows[:] = [
        _row(
            _P1,
            "basketball_creat_in",
            "User read that basketball was created in the country of United States of America.",
            0.03,
        )
    ]
    new = "User read that basketball was created in the country of Soviet Union."

    async def newest(*a: Any, **k: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(cf, "namespace_conflict_policy", newest)
    res = await _check(new, memory_key="user_basketball_origin")
    assert res.verdict == "refines" and [p.memory_id for p in res.refined_peers] == [_P1]

    async def default(*a: Any, **k: Any) -> str:
        return ""

    monkeypatch.setattr(cf, "namespace_conflict_policy", default)
    assert (await _check(new, memory_key="user_basketball_origin")).verdict == "conflict"


# (old key, old value, new key, new value): each key names its own value.
_MEMBERS = [
    (
        "alice_allergy_peanut",  # another number of the word
        "Alice is allergic to peanuts",
        "alice_allergy_shellfish",
        "Alice is allergic to shellfish",
    ),
    (
        "alice_symptom_headache",  # its plural reads "headach"
        "Alice suffers from headaches",
        "alice_symptom_migraine",
        "Alice suffers from migraines",
    ),
    (
        "deps/billing/postgres",
        "The billing service depends on Postgres",
        "deps/billing/redis",
        "The billing service depends on Redis",
    ),
    (
        "ci-secret:NPM_TOKEN",
        "The CI pipeline requires the secret NPM_TOKEN",
        "ci-secret:PYPI_TOKEN",
        "The CI pipeline requires the secret PYPI_TOKEN",
    ),
    (
        "grant-mailbox-read",
        '{"tool": "mailbox", "access": "read"}',
        "grant-mailbox-write",
        '{"tool": "mailbox", "access": "write"}',
    ),
    (
        "anna_allergie_nüsse",
        "Anna reagiert allergisch auf Nüsse",
        "anna_allergie_schalentiere",
        "Anna reagiert allergisch auf Schalentiere",
    ),
    (
        "anna_adresse_hauptstrasse",  # "ß" and "ss" are one spelling
        "Die Adresse von Anna ist die Hauptstraße",
        "anna_adresse_gartenstrasse",
        "Die Adresse von Anna ist die Gartenstraße",
    ),
]
# The same shape, where the keys do not each name their own value.
_UPDATES = [
    ("timeout", "The default timeout is 30s", "default_timeout", "The default timeout is 60s"),
    # only one key names its value
    (
        "italy_capital",
        "The capital of Italy is Rome",
        "italy_capital_milan",
        "The capital of Italy is Milan",
    ),
    # the new key names the value it replaces
    (
        "queue_redis",
        "The job queue runs on Redis",
        "queue_kafka_replaces_redis",
        "The job queue runs on Kafka",
    ),
    # a word both values hold names neither
    (
        "ui_mode",
        "The dashboard opens in dark mode",
        "ui_light",
        "The dashboard opens in light mode",
    ),
    ("fact-1", "Alice is allergic to peanuts", "fact-2", "Alice is allergic to shellfish"),
]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "old, new",
    [
        (
            "The retry limit is 40 instead of 12 for the billing service.",
            "The retry limit is 40 instead of 12 for the shipping service.",
        ),
        (
            "The retry limit changed from 12 for the billing service to 40.",
            "The retry limit changed from 12 for the shipping service to 40.",
        ),
        (
            "The retry limit is 40 attempts, up from 12 attempts for billing.",
            "The retry limit is 40 attempts, up from 12 attempts for shipping.",
        ),
        (
            "The release owner changed from Sam to Pat in London.",
            "The release owner changed from Sam to Pat in Berlin.",
        ),
        (
            "The retry limit is 40. This applies to billing.",
            "The retry limit is 40. This applies to shipping.",
        ),
        ("The retry limit is 12 for billing.", "The retry limit is 40 for shipping."),
        (
            "The retry limit changed from 12 for billing to 40.",
            "The retry limit changed from 12 for shipping to 40.",
        ),
        (
            "The meeting is now at 10:00 instead of 09:00 on March 4.",
            "The meeting is now at 10:00 instead of 09:00 on March 6.",
        ),
    ],
)
async def test_newest_wins_cannot_replace_the_qualifier_of_a_measurement(
    env: NS, reverse: bool, old: str, new: str
) -> None:
    values = [json.dumps(v) for v in ((new, old) if reverse else (old, new))]
    keys = ["records/first", "records/second"]
    env.rows[:] = [_row(_P1, keys[0], values[0], 0.02)]
    result = await _check(values[1], memory_key=keys[1], resolved_policy="newest_wins")
    assert result.verdict == "conflict" and result.review and not result.refined_peers
    assert not conflict_rules.intra_batch_supersessions(values, keys)


@pytest.mark.asyncio
@pytest.mark.parametrize("dist", [0.02, 0.1])  # above the duplicate gate, and below it
@pytest.mark.parametrize(
    ("pair", "verdict"),
    [*((p, "conflict") for p in _MEMBERS), *((p, "refines") for p in _UPDATES)],
)
async def test_newest_wins_keeps_a_value_when_each_key_names_its_own(
    env: NS, pair: tuple[str, str, str, str], verdict: str, dist: float
) -> None:
    """A key names the subject and the attribute, so keys that each hold their own value
    list the members of a set: the pair is a conflict to judge. Both write paths apply it to
    the stored form of a value, which escapes a letter outside ASCII."""
    old_key, old, new_key, new = pair
    old, new = (v if v.startswith("{") else json.dumps(v) for v in (old, new))
    env.rows[:] = [_row(_P1, old_key, old, dist)]
    res = await _check(new, memory_key=new_key, resolved_policy="newest_wins")
    assert res.verdict == verdict and [p.memory_id for p in res.peers] == [_P1]
    assert res.review is (verdict == "conflict")  # the resolver judges a kept pair
    batch = conflict_rules.intra_batch_supersessions([old, new], [old_key, new_key])
    assert batch == ([(0, 1)] if verdict == "refines" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize(
    ("beside", "owed"),
    [
        (None, False),
        (_row("p2", "storage_sqlite", "The default storage is SQLite", 0.05), True),
        # the new value under another key: the same fact, no conflict
        (_row("p2", "storage_now", "By default the storage is chDB", 0.01), False),
    ],
)
async def test_a_member_left_live_beside_a_replaced_row_is_owed_a_judgement(
    env: NS, beside: dict[str, Any] | None, owed: bool, later: bool
) -> None:
    """One write can replace one row and leave another, whose key names its own value. No
    flag links that pair, so the resolver is asked to judge it. Where the first row is dated
    after the write, nothing is replaced and the conflict names both."""
    note = _row(_P1, "storage_note", "The default storage is Redis", 0.02)
    env.rows[:] = [note | {"valid_at": datetime(2026, 6, 1)} if later else note]
    if beside is not None:
        env.rows.append(beside)
    res = await _check(
        "The default storage is chDB",
        memory_key="storage_chdb",
        new_valid_at=datetime(2026, 1, 1),
        resolved_policy="newest_wins",
    )
    if later:
        assert res.verdict == "conflict"
        assert [p.memory_id for p in res.peers] == ([_P1, "p2"] if owed else [_P1])
    else:
        assert res.verdict == "refines" and [p.memory_id for p in res.refined_peers] == [_P1]
    assert res.review is owed and [p.memory_id for p in res.disputed] == (["p2"] if owed else [])


def test_templated_substitution_shape() -> None:
    from server.memory.domain.conflicts import templated_substitution as ts

    assert ts(
        "User read that basketball was created in the country of United States of America.",
        "User read that basketball was created in the country of Soviet Union.",
    )
    assert ts("The chairperson of Fatah is Hugo Banks", "The chairperson of Fatah is Ivo Lark")
    assert not ts("User likes the beach.", "This user enjoys spending time by the seashore.")
    assert not ts("PR 1 has a bug", "PR 1 has a bug: the root cause is a missing null check")


def test_duplicate_step_requires_the_same_content_words() -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words("The user likes hiking", "user likes hiking.")
    assert same_content_words(
        "PR 1 has a bug", "PR 1 has a bug: the root cause is a missing null check"
    )
    assert not same_content_words("Nolan Pierce is 26 years old", "Nolan Pierce is 27 years old")
    assert not same_content_words(
        "Ivo Lark works in the field of politician",
        "Ivo Lark works in the field of soldier",
    )
    # A new value in new words is an update, not a paraphrase.
    assert not same_content_words("my PB is 27:10", "beat my PB, 26:30")
    assert same_content_words("my PB is 27:10", "my PB is 27:10 in the 5k")
    # A value spelt another way reads as a new one, so the pair goes to the conflict check;
    # a currency is part of the value.
    assert not same_content_words("the plan costs $40", "the plan costs 40 dollars")
    assert not same_content_words("the plan costs $40", "the plan costs €40")
    # a thousands separator is not
    assert same_content_words("the plan has 1,000 seats", "the plan has 1000 seats")
    assert not same_content_words("the plan has 1,000 seats", "the plan has 1,500 seats")


# Restatements that differ only in number: a noun whose singular ends in "e", one of
# four letters, one ending in "-ing" or "-y", a verb that agrees with its subject, an
# acronym's plural and a singular that ends in "s".
_NUMBER_ONLY = [
    (
        "The payments team owns the billing service and answers its pages",
        "The payments team owns the billing services and answers its pages",
    ),
    (
        "The ingest worker retries the failed job three times before it parks the batch",
        "The ingest worker retries the failed jobs three times before it parks the batch",
    ),
    (
        "Deploys go out after the weekly release review meeting",
        "Deploys go out after the weekly release review meetings",
    ),
    (
        "The retention policy applies to every namespace",
        "The retention policies apply to every namespace",
    ),
    (
        "Every night the integration test runs against a private ClickHouse",
        "Every night the integration tests run against a private ClickHouse",
    ),
    ("The extractor reads the uploaded PDF", "The extractor reads the uploaded PDFs"),
    ("The tracker syncs the issue status", "The tracker syncs the issue statuses"),
    ("The worker reads from the event bus", "The worker reads from the event buses"),
]


# Other forms of one word: a verb's tenses (a short base that drops its "e" or turns its
# "y", one that doubles its last consonant, one whose base ends in "ing", "ed", "ee",
# "ue" or "ie"), and plurals of words ending in a vowel or "e" after "ch".
_OTHER_FORMS = [
    ("The nightly job deletes expired sessions", "The nightly job deleted expired sessions"),
    ("The importer brings the history in", "The importer is bringing the history in"),
    ("The pass exceeds its budget", "The pass exceeded its budget"),
    ("The release manager saves the deploy notes", "The release manager saved the deploy notes"),
    ("The client tries the primary region first", "The client tried the primary region first"),
    ("The importer relies on the manifest", "The importer relied on the manifest"),
    ("The deploy pins the old workers", "The deploy pinned the old workers"),
    ("The bot commits the generated files", "The bot committed the generated files"),
    ("The script uses the staging bucket", "The script is using the staging bucket"),
    ("The owners agree on the schema", "The owners agreed on the schema"),
    ("The new row supersedes the old one", "The new row superseded the old one"),
    ("The worker retries the failed job", "The worker retried the failed job"),
    ("The script creates the bucket", "The script is creating the bucket"),
    ("The rule applies to every namespace", "The rule applied to every namespace"),
    ("The dashboard menu lists the reports", "The dashboard menus list the reports"),
    ("The public api returns JSON", "The public apis return JSON"),
    ("Clear the cache after each deploy", "Clear the caches after each deploy"),
    ("The worker embeds each row", "The worker embedded each row"),
    ("The runbook states the limit", "The runbook stated the limit"),
    ("The worker ties each row to its source", "The worker tied each row to its source"),
    ("The scheduler queues each task", "The scheduler queued each task"),
]


@pytest.mark.parametrize(("old", "new"), _NUMBER_ONLY + _OTHER_FORMS)
def test_forms_of_one_word_are_the_same_content_word(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words, templated_substitution

    assert same_content_words(old, new) and same_content_words(new, old)
    # the same statement with another form of a word has no other fill
    assert not templated_substitution(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "Every night the integration test runs against a private ClickHouse",
            "The integration test runs against a private ClickHouse every night",
        ),
        ("The cache layer uses Redis", "the cache layer uses redis for sessions"),
        ("Release notes go in the changelog", "The release notes go in the changelog"),
        ("Deploys wait for the release review", "The deploy waits for the release review"),
    ],
)
def test_a_word_in_another_case_is_the_same_word(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words, templated_substitution

    assert same_content_words(old, new) and same_content_words(new, old)
    assert not templated_substitution(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Serve the dashboard over http", "Serve the dashboard over https"),
        ("The new feed loads first", "The news feed loads first"),
        # a word and the same word plus "e" stay apart unless a cut tail left the shorter
        ("The worker flushes its state every minute", "The worker flushes its stats every minute"),
        ("The control plane runs on one node", "The control plans run on one node"),
        ("The dashboard keeps the theme", "The dashboard keeps them"),
        ("The crawler keeps each scrape", "The crawler keeps each scrap"),
        # a doubled consonant never stands for a word ending in "e"
        ("The crawler scraped the page", "The crawler scrapped the page"),
        (
            "Planning jobs run on the control plane",
            "Planning jobs run on the control node",
        ),
        ("The parser reads the local file", "The parser reads the locale file"),
        # a name that ends in "y", "ie" or "e", and a protocol whose "s" makes another one
        ("The billing on-call is Katie", "The billing on-call is Katy"),
        ("The billing on-call is Kelly", "The billing on-call is Kelli"),
        ("The billing on-call is Simon", "The billing on-call is Simone"),
        ("The release owner is Justin", "The release owner is Justine"),
        ("Mail goes out over SMTP", "Mail goes out over SMTPS"),
    ],
)
def test_different_words_stay_apart(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert not same_content_words(old, new)


@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Room 3 is free.", "Room 3 Is Free."),
        ("A service timeout is 1ms.", "a service timeout is 1ms."),
        ("The timeout is 1ms for a database.", "The timeout is 1ms for A database."),
        ("The report is due on 1 January.", "The report is due on 1 january."),
        ("The limit is 12 attempts.", "The limit is 12 Attempts."),
        ("The delay is 12 seconds.", "The delay is 12 Seconds."),
        ("The rate is 12 attempts/day.", "The rate is 12 Attempts/Day."),
        ("Change 12 is pending.", "Change 12 Is Pending."),
    ],
)
async def test_capitalization_after_a_number_does_not_change_the_claim(
    env: NS, first: str, second: str, reverse: bool, policy: str
) -> None:
    old, new = (second, first) if reverse else (first, second)
    rows = [_row(_P1, "old_key", json.dumps(old), dist=0.01)]
    result = await _check(json.dumps(new), resolved_policy=policy, candidate_rows=rows)
    assert result.verdict == "merge" and [p.memory_id for p in result.peers] == [_P1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), _NUMBER_ONLY)
async def test_a_restatement_in_another_number_above_the_duplicate_gate_is_a_duplicate(
    env: NS, old: str, new: str
) -> None:
    env.rows[:] = [_row(_P1, "old_key", old, dist=0.02)]
    res = await _check(new)
    assert (res.verdict, res.duplicate_of_id) == ("duplicate", _P1)


# A statement and its negation: the negated side holds every content word of the other.
_NEGATED = [
    (
        "The ingest worker supports resumable uploads",
        "The ingest worker does not support resumable uploads",
    ),
    (
        "The search service caches empty results",
        "The search service never caches empty results",
    ),
    ("The importer skips failed uploads", "The importer doesn't skip failed uploads"),
    ("The bot merged its own pull requests", "The bot hasn't merged its own pull requests"),
    ("Deploys wait for a review", "Deploys don\u2019t wait for a review"),
    ("Deploys need a review", "Deploys need no review"),
    ("The workers retry uploads", "None of the workers retry uploads"),
    (
        "The importer retries uploads and downloads",
        "The importer retries neither uploads nor downloads",
    ),
    ("The importer skips failed uploads", "The importer doesnt skip failed uploads"),
    ("The build starts on push", "The build wont start on push"),
    ("Uploads are resumable in Safari", "Uploads are resumable (not in Safari)"),
    # a negation left only in an aside: the main clauses say the opposite
    (
        "The ingest worker does not support resumable uploads",
        "The ingest worker supports resumable uploads (updated from does not support them)",
    ),
    ("Uploads are resumable (not in Safari)", "Uploads are not resumable"),
    # every form of a negation counts, "just" and "only" after it too
    ("Agents push to main", "Agents can't just push to main"),
    ("Agents push to main", "Agents should not just push to main"),
    ("Agents push to main", "Agents must not just push to main"),
    ("Agents push to main", "Agents will not just push to main"),
    ("Agents push to main", "Agents won't just push to main"),
    ("Uploads are only resumable in Chrome", "Uploads are not only resumable in Chrome"),
    ("The alert log is read", "The alert log is read by no-one"),
    ("The worker retries uploads", "The workers don't retry uploads"),
    # an aside that qualifies the statement is no history
    ("Uploads resume in Safari", "Uploads resume in Safari (was not tested in Safari)"),
    # a word that only reads as a negation on both sides does not hide the real one
    ("The Stop hook captures the transcript", "The Stop hook does not capture the transcript"),
    ("The tokenizer drops stop words", "The tokenizer no longer drops stop words"),
    ("The janitor removes stopped containers", "The janitor does not remove stopped containers"),
    # negations are counted, so a second one beside a look-alike is no restatement
    ("The lookup returns None", "The lookup does not return None"),
]


@pytest.mark.parametrize(("old", "new"), _NEGATED)
def test_a_negation_on_one_side_only_is_not_the_same_content(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert not same_content_words(old, new) and not same_content_words(new, old)


def test_a_restatement_that_adds_a_negated_clause_is_not_the_same_content() -> None:
    from server.memory.domain.conflicts import same_content_words

    # the cautious side: the added clause goes to the conflict check, not hidden as a
    # duplicate of the shorter statement
    assert not same_content_words(
        "PR 1 has a bug in the hash join",
        "PR 1 has a bug in the hash join; it does not affect the merge join",
    )


@pytest.mark.parametrize("aside", ["(updated from none)", "(updated from does not support them)"])
def test_the_old_value_an_update_names_is_no_negation(aside: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    plain = "The ingest worker supports resumable uploads"
    assert same_content_words(plain, f"{plain} {aside}")
    assert same_content_words(f"{plain} {aside}", plain)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "The importer stops retrying after three failures",
            "The importer stopped retrying after three failures",
        ),
        ("The worker quits after an hour", "The worker quit after an hour"),
    ],
)
def test_every_form_of_stop_or_quit_is_the_same_negation(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words(old, new) and same_content_words(new, old)


# one negation in other words: every negation word reads as "not"
_SAME_NEGATION = [
    ("The importer does not skip failed uploads", "The importer never skips failed uploads"),
    ("The importer doesn't skip failed uploads", "The importer does not skip failed uploads"),
    ("The user has no pets", "The user doesn't have pets"),
    ("The API has no rate limit", "The API does not have a rate limit"),
]


@pytest.mark.parametrize(("old", "new"), _SAME_NEGATION)
def test_one_negation_in_other_words_is_the_same_content(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words(old, new) and same_content_words(new, old)


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), _SAME_NEGATION)
async def test_one_negation_in_other_words_above_the_duplicate_gate_is_a_duplicate(
    env: NS, old: str, new: str
) -> None:
    env.rows[:] = [_row(_P1, "old_key", old, dist=0.02)]
    res = await _check(new)
    assert (res.verdict, res.duplicate_of_id) == ("duplicate", _P1)


def test_a_negation_on_both_sides_is_judged_by_its_words() -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words(
        "The ingest worker does not support resumable uploads",
        "The ingest worker does not support resumable uploads from the browser",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), _NEGATED)
async def test_a_negation_above_the_duplicate_gate_is_a_conflict(
    env: NS, old: str, new: str
) -> None:
    env.rows[:] = [_row(_P1, "old_key", old, dist=0.02)]
    res = await _check(new)
    assert (res.verdict, [p.memory_id for p in res.peers]) == ("conflict", [_P1])


# One span replaced: a changed value, though most of these pairs share under half of their
# content words or differ in words too short to count.
_CHANGED_VALUES = [
    ("dark_mode is enabled", "dark_mode is disabled"),
    ("The repo is public", "The repo is private"),
    ("The user lives in Berlin", "The user lives in Munich"),
    ("The user lives in Berlin", "Alice lives in Berlin"),
    ("The API is written in Go", "The API is written in Rust"),
    # function words and words under three letters are no content words
    ("Feature flag new_checkout is on", "Feature flag new_checkout is off"),
    ("Dark mode is on for mobile", "Dark mode is off for mobile"),
    ("The login bug is P1", "The login bug is P2"),
    ("Priority P1 applies to the login bug", "Priority P2 applies to the login bug"),
    ("The deploy region is us", "The deploy region is eu"),
    ("The us region hosts the primary", "The eu region hosts the primary"),
    ("Option A is approved", "Option B is approved"),
    ("Go is the backend language", "JS is the backend language"),
    ("Li owns the billing service", "Wu owns the billing service"),
    (
        "Notifications are on for email and off for SMS",
        "Notifications are off for email and off for SMS",
    ),
    # a short value beside one negation in other words
    ("The user has no PC", "The user does not have a laptop"),
    # two words, and names whose parts a mark joins
    ("theme: dark", "theme: light"),
    ("theme: dark", "theme: solarized light"),
    ("editor: vim", "editor: VS Code"),
    ("status: active", "status: inactive"),
    ("tool:mailbox:read", "tool:mailbox:write"),
    ("skill:repo-edits", "skill:repo-sync"),
    ("db-read", "db-write"),
    # five words that keep two
    ("User works at Acme Corp", "User works for Globex Inc"),
    # a value in parentheses, and one beside an aside only one text has
    ("Dark mode (enabled)", "Dark mode (disabled)"),
    ("The API gateway (Kong) terminates TLS", "The API gateway (Envoy) terminates TLS"),
    ("The flag (see the team wiki) is on", "The flag is off"),
    # a possessive is no contraction of a longer name, nor "she's" one of another verb
    ("The dog is Al's", "The dog is Alice's"),
    ("She's a nurse", "She needs a nurse"),
    # the same short words in another order
    ("The user flies from NY to LA", "The user flies from LA to NY"),
    # scripts written without spaces between words
    ("用户住在柏林", "用户住在慕尼黑"),
    ("ユーザーは東京に住んでいます", "ユーザーは大阪に住んでいます"),
    ("ผู้ใช้อาศัยอยู่ในเบอร์ลิน", "ผู้ใช้อาศัยอยู่ในมิวนิก"),
    ("用户使用Postgres", "用户使用MySQL"),
    # short words before a verb that comes last
    ("사용자는 차를 마신다", "사용자는 술을 마신다"),
    # a synonym or a pronoun cannot be told from a new value: the conflict check judges it
    ("The user likes tea", "The user enjoys tea"),
    (
        "The job runs nightly and the job posts to Slack",
        "The job runs nightly and it posts to Slack",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["memory.set", "memory.bulk_set"])
@pytest.mark.parametrize(("old", "new"), _CHANGED_VALUES)
async def test_a_changed_value_above_the_duplicate_gate_is_a_conflict(
    env: NS, old: str, new: str, write: str
) -> None:
    for stored, written in ((old, new), (new, old)):
        env.rows[:] = [_row(_P1, "old_key", stored, dist=0.02)]
        res = await (_check(written) if write == "memory.set" else _check_in_bulk(written))
        assert (res.verdict, [p.memory_id for p in res.peers]) == ("conflict", [_P1])


async def _check_in_bulk(value: str) -> Any:
    entry = NS(memory_type="semantic", memory_key="new_key")
    out = await bulk_set._bulk_conflict_verdicts(
        NS(org="o", namespace="n", agent="ag", user_id="-", session_id="-"),
        [{"memory_type": "semantic"}],
        [(entry, value, [], None, None)],
        [(0, value, value, "new key")],
        [[0.1, 0.2, 0.3]],
        floors={"semantic": (0.85, 0.85)},
        ns_row=None,
    )
    return out[0]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # one side only adds words
        ("The user lives in Berlin", "The user lives in Berlin, Germany"),
        ("The user has a dog", "The user has a big dog"),
        ("The user lives in NY", "The user lives in downtown NY since May"),
        ("Auto-merge is on", "Auto-merge is now on for the loom repo"),
        ("The importer relied on the manifest", "The importer relies upon the manifest"),
        ("用户住在柏林", "用户住在柏林市中心"),
        # another spacing or spelling of the same characters
        ("The run is 10 km", "The run is 10km"),
        ("The user lives in the US", "The user lives in the U.S."),
        # another form of the same word
        ("retries", "retried"),
        ("I live in Berlin", "The user lives in Berlin"),
        # a contraction, with either apostrophe
        ("I'm allergic to nuts", "I am allergic to nuts"),
        ("She’s allergic to nuts", "She is allergic to nuts"),
        ("I've a dog", "I have a dog"),
        # function words alone
        ("The user fixed a bug in login", "The user fixed the bug in login"),
    ],
)
def test_a_replaced_span_that_says_the_same_is_no_changed_value(old: str, new: str) -> None:
    from server.memory.domain.conflicts import same_content_words

    assert same_content_words(old, new) and same_content_words(new, old)


def test_one_calibration_paraphrase_differs_by_a_replaced_span() -> None:
    from server.memory.app.embedder_calibration import PARAPHRASE_PAIRS

    # its words alone already keep it apart
    assert [p for p in PARAPHRASE_PAIRS if conflict_rules._value_replaced(*p)] == [
        ("User's car is a Tesla Model 3.", "The user drives a Tesla Model 3.")
    ]


def test_later_valid_peers_needs_both_dates() -> None:
    from server.memory.domain.conflicts import later_valid_peers

    def peer(mid: str, valid_at: Any) -> ConflictPeer:
        return ConflictPeer(mid, "k", 0.9, False, "c", valid_at=valid_at)

    d18, d27 = datetime(2022, 12, 18), datetime(2022, 12, 27)
    peers = [peer("later", d27), peer("earlier", d18), peer("undated", None)]
    assert [p.memory_id for p in later_valid_peers(peers, d18)] == ["later"]
    assert later_valid_peers(peers, d27) == []
    assert later_valid_peers(peers, None) == []  # new row undated: arrival order


# --- prefetch: the namespace's write-time reads in one round trip ------------


@pytest.mark.asyncio
async def test_prefetch_reads_type_row_namespace_row_and_allowlist_once(monkeypatch) -> None:
    ch = _RowsCH([])
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def _thr(default: float, *a: Any, **k: Any) -> float:
        return default

    monkeypatch.setattr(
        "server.memory.app.embedder_calibration.effective_conflict_threshold_for_ns", _thr
    )
    monkeypatch.setattr(
        "server.memory.app.embedder_calibration.effective_duplicate_threshold_for_ns", _thr
    )
    cfg = await cf.prefetch_write_config("o", "n", "semantic", "k1")
    assert cfg.threshold == settings.conflict_threshold
    assert cfg.duplicate_threshold == settings.duplicate_threshold
    assert cfg.policy == "auto_reinforce" and cfg.allowlisted == {}
    assert cfg.memory_type == "semantic" and cfg.type_config is not None
    tables = [
        t
        for t in ("loom.namespace_types", "loom.namespaces", "loom.conflict_allowlist")
        if any(t in s for s in ch.sql)
    ]
    assert len(ch.sql) == 3 and len(tables) == 3, ch.sql


@pytest.mark.asyncio
async def test_the_check_with_prefetched_config_issues_only_the_peer_statement(monkeypatch) -> None:
    ch = _RowsCH([_row(_P1, "old_key", "PR 1 has a bug in the hash join", dist=0.08)])
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def cached_method(org: str, namespace: str) -> str:
        return "codes_first"

    # The vector method comes from the org's state, which is cached across writes.
    monkeypatch.setattr(cf, "_serving_method", cached_method)
    cfg = conflict_rules.WriteConfig(0.85, 0.97, "auto_reinforce", {}, None, "semantic")
    res = await _check("PR 1 is about the merge join", **cfg.check_kwargs())
    assert res.verdict == "conflict"
    # The peer read is two statements — the vectors, then the candidates' rows.
    assert len(ch.sql) == 2 and "loom.memory_embeddings" in ch.sql[0], ch.sql
    assert "{ids:Array(Tuple" in ch.sql[1], ch.sql


@pytest.mark.asyncio
async def test_a_failed_prefetch_falls_back_to_per_read(monkeypatch) -> None:
    class Boom:
        async def query_one(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("down")

        async def query_all(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("down")

    monkeypatch.setattr(cf, "get_client", lambda: Boom())
    monkeypatch.setattr("server.core.ch.get_client", lambda: Boom())
    cfg = await cf.prefetch_write_config("o", "n", "semantic", "k1")
    assert cfg == conflict_rules.WriteConfig()
    assert all(v is None for v in cfg.check_kwargs().values())


# --- an update retires its predecessor whatever the changed fill: a number, a None ----


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("The office lease ends in 2025", "The office lease ends in 2027"),
        ("The team standup is at 10:00 on Mondays", "The team standup is at 11:30 on Mondays"),
        ("The default value of max_retries is None", "The default value of max_retries is 5"),
        (
            "Without a config file the default timeout is None",
            "Without a config file the default timeout is 30",
        ),
    ],
)
async def test_a_changed_fill_is_an_update_under_newest_wins(
    env: NS, monkeypatch: pytest.MonkeyPatch, old: str, new: str
) -> None:
    env.rows[:] = [_row(_P1, "office_lease_end", old, 0.03)]

    async def newest(*a: Any, **k: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(cf, "namespace_conflict_policy", newest)
    res = await _check(new, memory_key="lease_end")
    assert res.verdict == "refines" and [p.memory_id for p in res.refined_peers] == [_P1]


@pytest.mark.asyncio
async def test_a_rescheduled_date_retires_the_old_row(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.memory.app.ops as ops
    import server.memory.store as repo

    victims: list[Any] = []

    async def supersede(org: str, v: list[dict[str, Any]], **_kw: Any) -> int:
        victims.extend(v)
        return len(v)

    async def no_row(*a: Any, **k: Any) -> None:
        return None

    async def link(inp: Any) -> Any:
        return NS(linked=True)

    monkeypatch.setattr(repo, "supersede_duplicates", supersede)
    monkeypatch.setattr(repo, "get_by_id", no_row)
    monkeypatch.setattr(ops, "handle_memory_link", link)
    old = ConflictPeer(
        "p1",
        "standup_time",
        0.9,
        False,
        "c",
        agent="ag",
        user_id="u",
        session_id="s",
        value="Standup is on 2026-03-04 at 10:00",
    )
    await cf.apply_refines(
        org="o",
        namespace="ns",
        new_memory_id="n1",
        new_memory_key="standup_day",
        refined_peers=[old],
        ch=object(),
    )
    assert [v["memory_id"] for v in victims] == ["p1"], "the old date does not stay live"


@pytest.mark.asyncio
async def test_a_peer_erased_from_the_postgres_authority_is_no_peer(
    env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse still holds an erased memory until the erasure's ClickHouse steps run:
    a verdict reached on it would be refused at commit again and again."""
    from server.memory.store import pg_memory
    from server.settings import settings

    asked: list[list[str]] = []

    async def _erased(org: str, namespace: str, ids: list[str]) -> set[str]:
        asked.append(ids)
        return set(ids)

    async def _heads(keys: Any, **k: Any) -> dict[Any, Any]:
        # The candidates' heads, which stage B reads under this authority.
        ns = keys[0][1]
        return {
            i: {**r, "namespace": ns, "memory_type": "semantic", "tags": []}
            for i, r in enumerate(env.rows)
        }

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "erased_ids", _erased)
    monkeypatch.setattr(pg_memory, "heads_by_keys", _heads)
    res = await _check("PR 1 is about the merge join")
    assert asked == [[_P1]], "the peer reached the erasure check"
    assert res.verdict == "clear" and res.peers == []


@pytest.mark.asyncio
async def test_check_on_commit_with_the_callers_peer_rows_issues_no_peer_statement(
    monkeypatch,
) -> None:
    """The Postgres authority passes the peers it read (`candidate_rows`)."""
    ch = _RowsCH([])
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    res = await cf.check_on_commit(
        write_scope=EVERYWHERE_KEY,
        new_user_id="-",
        org="o",
        namespace="ns",
        agent="a",
        memory_type="semantic",
        memory_key="user_home_city",
        new_value="Lisbon",
        new_embedding=[0.1, 0.2],
        candidate_rows=[_row("p1", "user_city", "Lisbon", dist=0.05)],
        resolved_threshold=0.85,
        resolved_policy="auto_reinforce",
    )
    # Only the allowlist read hit ClickHouse; no threshold lookups, no peer statement.
    assert ch.sql and all("conflict_allowlist" in sql for sql in ch.sql)
    assert res.verdict == "merge" and res.peers[0].memory_key == "user_city"


@pytest.mark.asyncio
async def test_checks_against_bound_pairs_make_the_same_number_of_statements(
    monkeypatch,
) -> None:
    """A check passed the peers its caller read (`candidate_rows`): an allowed pair that
    holds hashes is judged on values the check already holds, so it costs no statement a
    pair without hashes does not."""

    async def statements(hashes: tuple[str, str] | None) -> tuple[int, str]:
        ch = _RowsCH([])

        async def query_all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            ch.sql.append(sql)
            assert "loom.conflict_allowlist" in sql, "the peers were passed in"
            if hashes is None:
                return []
            pair = {"memory_key_a": "city", "memory_key_b": (params or {})["keys"][0]}
            return [{**pair, "content_sha256_a": hashes[0], "content_sha256_b": hashes[1]}]

        ch.query_all = query_all  # type: ignore[method-assign]
        monkeypatch.setattr(cf, "get_client", lambda: ch)
        res = await cf.check_on_commit(
            write_scope=EVERYWHERE_KEY,
            new_user_id="-",
            org="o",
            namespace="ns",
            agent="a",
            memory_type="semantic",
            memory_key="home_city",
            new_value='"Porto"',
            new_embedding=[0.1, 0.2],
            candidate_rows=[_row("p1", "city", '"Lisbon"', dist=0.05)],
            resolved_threshold=0.85,
            resolved_policy="auto_reinforce",
        )
        return len(ch.sql), res.verdict

    from server.core.hashing import sha256_value_json

    lisbon, porto = sha256_value_json('"Lisbon"'), sha256_value_json('"Porto"')
    by_key, exempt = await statements(("", ""))
    bound, allowed = await statements((lisbon, porto))
    assert (exempt, allowed) == ("clear", "clear")
    assert bound == by_key > 0, "an exempt write costs what it cost under a pair by key"
    # A pair bound to other text exempts nothing: the write costs what it costs with no pair.
    no_pair, flagged = await statements(None)
    edited, judged = await statements((lisbon, "f" * 64))
    assert (flagged, judged) == ("conflict", "conflict")
    assert edited == no_pair


def test_a_fact_with_an_end_and_no_start_is_dated_a_second_before_its_end() -> None:
    """`memory.set` and `memory.bulk_set` order a new fact against its peers by this date:
    its start, else, for a fact with an end and no start, a second before that end, so a
    peer that starts at or after the end (the fact that replaced it, or a later plan) is
    later and never retired by it. Fails when such a fact is undated, or dated at its end,
    where a successor dated at that end is not later."""
    end = datetime(2026, 3, 1)
    date = conflict_rules.conflict_date
    assert date(datetime(2025, 1, 1), end) == datetime(2025, 1, 1)
    assert date(None, end) == datetime(2026, 2, 28, 23, 59, 59)
    assert date(None, None) is None
    successor = ConflictPeer(
        memory_id="p", memory_key="k", similarity=0.9, pinned=False, canonical="v", valid_at=end
    )
    assert conflict_rules.later_valid_peers([successor], date(None, end)) == [successor]
    coming = datetime(2027, 3, 1)
    plan = replace(successor, valid_at=datetime(2027, 4, 1))
    assert conflict_rules.later_valid_peers([plan], date(None, coming)) == [plan]
    # An end with an offset is compared in UTC: midnight at +09:00 is 15:00 the day before.
    tokyo = datetime(2027, 3, 1, tzinfo=timezone(timedelta(hours=9)))
    evening = replace(successor, valid_at=datetime(2027, 2, 28, 18))
    assert conflict_rules.later_valid_peers([evening], date(None, tokyo)) == [evening]
