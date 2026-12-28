"""Value-update supersession (memory.app.value_updates): the pure test that
tells an UPDATE (same statement, different value) from a mere neighbour, the
older/newer decision, the linker's writes, and fail-open."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from typing import Any

import pytest

from server.memory.app import value_updates as vu
from server.memory.domain.conflicts import value_tokens

OLD = '"User recently set a personal best time of 27:12 in a charity 5K run."'
NEW = '"User\'s personal best time for the 5K run is 25:50."'
TRAIN = (
    '"User is training for a charity 5K run and hopes to beat their personal best time of 25:50."'
)


@pytest.mark.parametrize("site", ["in production", "on node 1", "at station 2"])
@pytest.mark.parametrize(
    "again",
    [
        "For billing {site}, the retry delay is 1ms.",
        "{site} for billing, the retry delay is 1ms.",
        "For billing, the retry delay {site} is 1ms.",
        "For billing, the retry delay is 1ms {site}.",
        "For billing, the retry delay is 1ms {site}, previously 4ms.",
        "The retry delay for billing is 1ms {site}, down from 4ms.",
        "The retry delay is 1ms for billing {site} instead of 4ms.",
        "The retry delay {site} is 1ms. It was 4ms. This applies to billing.",
        "For billing, the retry delay changed from 4ms to 1ms {site}.",
        "For billing, the retry delay was 4ms, now 1ms {site}.",
        "The retry delay {site} is 1ms. This applies to billing.",
        "The retry delay {site} for billing changed from 4ms to 1ms.",
        "The retry delay {site} for billing was 4ms, now 1ms.",
        "The retry delay {site} for billing used to be 4ms, now 1ms.",
        "The retry delay {site} for billing was reduced from 4ms to 1ms.",
        "The retry delay {site} for billing was changed from 4ms to 1ms.",
        "The retry delay {site} for billing went from 4ms to 1ms.",
        "The retry delay {site} for billing increased from 4ms to 1ms.",
        "The retry delay for billing was 4ms, now 1ms {site}.",
    ],
)
def test_a_repeated_reading_has_one_target(site: str, again: str) -> None:
    from server.memory.domain.conflicts import multiple_targets

    note = f"The retry delay is 1ms for billing {site}. " + again.format(site=site)
    assert not multiple_targets(note)


@pytest.mark.parametrize(
    "other", ["4ms in staging", "4ms for shipping", "4ms at station 1", "4ms on node 2"]
)
def test_a_history_with_another_target_keeps_both(other: str) -> None:
    from server.memory.domain.conflicts import multiple_targets

    note = f"For billing, the retry delay is 1ms in production, down from {other}."
    assert multiple_targets(note)


@pytest.mark.parametrize(
    ("site", "other"),
    [("in production", "in staging"), ("at station 1", "at station 2"), ("on node 1", "on node 2")],
)
def test_a_site_on_each_side_of_an_alternative(site: str, other: str) -> None:
    from server.memory.domain.conflicts import multiple_targets

    def claim(n: int, prior: str) -> str:
        return f"For billing, the retry delay is {n}ms {site} instead of 4ms {prior}."

    assert not multiple_targets(claim(1, site))
    assert multiple_targets(claim(1, other))
    peer = _peer("one", "first", claim(1, other), "2023-05-23") | {"cos": 0.99}
    assert not vu.decide_links("two", "next", claim(2, other), "2023-05-24", [peer])


def test_value_tokens_find_times_money_and_units() -> None:
    assert value_tokens(OLD) == {"27:12", "5k"}
    assert value_tokens("paid $40 and 12% tax at 5:30pm") == {"$40", "12%", "5:30pm"}
    assert value_tokens("no numbers here") == set()
    assert value_tokens("1,000 seats and 12,345.67 paid") == {"1000", "12345.67"}
    assert value_tokens("ran 5\u00a0km") == value_tokens("ran 5km") == {"5km"}


def test_a_thousands_separator_alone_is_no_value_update() -> None:
    assert not vu.is_value_update("the venue has 1,000 seats", "the venue has 1000 seats")
    assert vu.is_value_update("the venue has 1,000 seats", "the venue has 1,500 seats")


def test_content_tokens_drop_stopwords_and_numbers() -> None:
    toks = vu.content_tokens(NEW)
    assert {"personal", "best", "time", "5k", "run"} <= toks
    assert "user" not in toks and "is" not in toks


def test_is_value_update_on_the_measured_pair() -> None:
    # The LongMemEval 5K pair: cosine 0.82 (below the conflict threshold),
    # same attribute, different clock value.
    assert vu.is_value_update(OLD, NEW)
    assert vu.is_value_update(OLD, TRAIN)
    # Same value restated with extra words is not an update.
    assert not vu.is_value_update(NEW, TRAIN)
    # Different subjects sharing a value are not an update.
    assert not vu.is_value_update(
        "User baked a chocolate cake for a friend's party on 2022-04-09",
        "User plans to add tofu to the Vegetable Korma recipe, cooking for 25 minutes",
    )
    # No value tokens at all.
    assert not vu.is_value_update("User likes tea", "User likes coffee")


def _peer(mid: str, key: str, value: str, valid_at: str | None) -> dict[str, Any]:
    return {
        "memory_id": mid,
        "memory_key": key,
        "value": value,
        "valid_at": datetime.fromisoformat(valid_at) if valid_at else None,
        "cos": 0.82,
    }


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("intro", ["", "The timeout is 1 ms, down from 2 ms. "])
def test_a_different_history_does_not_change_the_current_reading(reverse: bool, intro: str) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    a, b = (f'"{intro}The retry limit is now 40. It was {n}."' for n in (12, 20))
    if reverse:
        a, b = b, a
    assert not intra_batch_supersessions([a, b], ["first", "next"])
    peer = _peer("one", "first", a, "2023-05-23") | {"cos": 0.99}
    assert not vu.decide_links("two", "next", b, "2023-05-24", [peer])


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("backfill", [True, False])
def test_a_different_prior_limit_on_another_day_does_not_replace_the_same_current_limit(
    stored: bool, backfill: bool
) -> None:
    new = "The retry limit changed from 12 to 40."
    same = "The retry limit changed from 16 to 40."
    different = "The retry limit changed from 24 to 32."
    if stored:
        new, same, different = (f'"{text}"' for text in (new, same, different))
    date = "2023-05-22" if backfill else "2023-05-30"
    peers = [
        _peer("p1", "first", same, "2023-05-23"),
        _peer("p2", "second", different, "2023-05-23"),
    ]
    links = vu.decide_links("n1", "next", new, date, peers)
    assert [(link.older_id, link.newer_id) for link in links] == [
        ("n1", "p2") if backfill else ("p2", "n1")
    ]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("period", ["", "."])
@pytest.mark.parametrize(
    "template, first, second",
    [
        (
            "The temperature is {} degrees for cold storage. The temperature is 10 degrees for shipping",
            "-5",
            "5",
        ),
        ("The retry limit changed from 12 for billing to {} for shipping", "40", "20"),
        (
            "The retry delay is {}ms in production. This applies to billing. The retry policy is off in staging. It applies to billing",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms in production. The retry delay is 3ms in staging",
            "1",
            "2",
        ),
        (
            "The retry delay changed from 4ms to {}ms at station 1. The retry delay is 3ms at station 2",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms on node 1. The retry policy is off on node 2",
            "1",
            "2",
        ),
        (
            "The retry delay in production changed from 4ms to {}ms. The retry delay in staging is 3ms",
            "1",
            "2",
        ),
        (
            "In production, the retry delay is {}ms. In staging, the retry delay is 3ms",
            "1",
            "2",
        ),
        (
            "On node 1, the retry delay is {}ms. On node 2, the retry delay is 3ms",
            "1",
            "2",
        ),
        (
            "The retry delay in prod.east changed from 4ms to {}ms. The retry delay in prod.west is 3ms",
            "1",
            "2",
        ),
        (
            "The retry delay in production is {}ms. The retry delay in staging is 3ms",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms in prod.east and the retry delay is 3ms in prod.west",
            "1",
            "2",
        ),
        (
            "The retry delay for billing is {}ms in production. The retry delay for billing is 3ms in staging",
            "1",
            "2",
        ),
        (
            "The retry delay for billing changed from 4ms to {}ms at station 1. The retry delay for billing is 3ms at station 2",
            "1",
            "2",
        ),
        (
            "The retry delay for billing is {}s, down from 4s on node 1. The retry delay for billing is 3s on node 2",
            "1",
            "2",
        ),
        (
            "The retry delay for billing was 4 ms, now {} ms in production. The retry delay for billing is 3 ms in staging",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms in production for billing. The retry policy is off in staging for billing",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms for billing in production. The retry policy is off in staging for billing",
            "1",
            "2",
        ),
        (
            "The retry delay for billing is {}ms in production. The retry policy for billing is off in staging",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms. This applies to billing. The retry policy is off. This applies to shipping",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms in production for billing.api. The retry policy is off for billing.worker",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms. It applies to billing.api. The retry policy is off. That applies to billing.worker",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms in prod.east for billing/api. The retry policy is off for billing/worker",
            "1",
            "2",
        ),
        (
            "The retry delay for billing.api is {}ms. The retry policy for billing.worker is off",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms for billing:api. The retry policy is off for billing:worker",
            "1",
            "2",
        ),
        (
            "The retry delay is {}ms in production for billing. The retry policy is off for shipping",
            "1",
            "2",
        ),
        (
            "In production for billing, the retry delay is {}ms. In production for shipping, the retry delay is 3ms",
            "1",
            "2",
        ),
        (
            "For billing in production, the retry delay is {}ms. For shipping in production, the retry delay is 3ms",
            "1",
            "2",
        ),
        (
            "For billing, the retry delay is {}ms in production. For shipping, the retry delay is 3ms in production",
            "1",
            "2",
        ),
        (
            "For billing, the retry delay is {}ms. For shipping, the retry delay is 3ms",
            "1",
            "2",
        ),
        (
            "On node 2 for billing, the retry delay is {}ms. For shipping on node 2, the retry delay is 3ms",
            "1",
            "2",
        ),
        (
            "For billing, the retry delay was 4ms, now {}ms. The retry delay for shipping is 3ms",
            "1",
            "2",
        ),
        (
            "At station 1 for billing, the retry delay changed from 4ms to {}ms. At station 1 for shipping, the retry delay is 3ms",
            "1",
            "2",
        ),
        (
            "The retry delay in production for billing is {}ms. The retry delay in staging for billing is 3ms",
            "1",
            "2",
        ),
        (
            "The retry delay in production for billing changed from 4ms to {}ms. The retry delay in staging for billing is 3ms",
            "1",
            "2",
        ),
        (
            "For billing in production, the retry delay is {}ms. For billing in staging, the retry delay is 3ms",
            "1",
            "2",
        ),
        (
            "In production for billing, the retry delay is {}ms. In staging for billing, the retry delay is 3ms",
            "1",
            "2",
        ),
        (
            "The retry delay on node 3 for the service is {}ms. The retry delay on node 4 for the service is 3ms",
            "1",
            "2",
        ),
        (
            "The retry delay in prod.east for billing:api was 4ms, now {}ms. The retry delay in prod.west for billing:api is 3ms",
            "1",
            "2",
        ),
        (
            "For billing, the retry delay in production is {}ms. For billing, the retry delay in staging is 3ms",
            "1",
            "2",
        ),
        (
            "The retry delay for billing in production changed from 4ms to {}ms. The retry delay in staging for billing is 3ms",
            "1",
            "2",
        ),
        (
            "The retry delay is 1ms at station 1 for billing. The retry policy is {} in production for shipping",
            "on",
            "off",
        ),
    ],
)
def test_a_change_to_one_of_two_services_cannot_retire_the_whole_record(
    reverse: bool, stored: bool, period: str, template: str, first: str, second: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    a, b = (template.format(x) + period for x in (first, second))
    if stored:
        a, b = f'"{a}"', f'"{b}"'
    if reverse:
        a, b = b, a
    assert not intra_batch_supersessions([a, b], ["first", "next"])
    peer = _peer("one", "first", a, "2023-05-23") | {"cos": 0.9}
    assert not vu.decide_links("two", "next", b, "2023-05-24", [peer])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("The billing gate is on.", "The shipping gate is off."),
        ("The gate is on in production.", "The gate is off in staging."),
        ("Check the billing gate.", "Check the shipping gate."),
    ],
)
def test_different_old_amounts_cannot_retire_a_second_fact(
    reverse: bool, first: str, second: str
) -> None:
    a = f"The retry delay changed from 3ms to 2ms. {first}"
    b = f"The retry delay changed from 4ms to 2ms. {second}"
    if reverse:
        a, b = b, a
    assert not vu.is_value_update(a, b)
    peer = _peer("one", "first", a, "2023-05-23") | {"cos": 0.99}
    assert not vu.decide_links("two", "next", b, "2023-05-24", [peer])


@pytest.mark.parametrize("target", [". This applies to {}", " for {}"])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("limit", [12, 40])
@pytest.mark.parametrize(
    "unit", ["attempts per batch", "on Monday", "requests per client each hour"]
)
def test_distinct_services_do_not_supersede_in_a_batch_or_across_days(
    reverse: bool, limit: int, unit: str, target: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    a = f"The retry limit is 12 {unit}{target.format('billing')}."
    b = f"The retry limit is {limit} {unit}{target.format('shipping')}."
    if reverse:
        a, b = b, a
    assert not intra_batch_supersessions([a, b], ["first", "next"])
    peers = [_peer("p1", "first", a, "2023-05-23")]
    assert not vu.decide_links("n1", "next", b, "2023-05-30", peers)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("same_service", [False, True])
@pytest.mark.parametrize(
    ("a", "b"),
    [
        (
            "The retry delay is 12 ms for billing.",
            "The retry delay for billing changed from 12 ms to 40 seconds.",
        ),
        (
            "The retry delay for billing is 12 ms.",
            "The retry delay changed from 12 ms to 40 seconds for billing.",
        ),
        (
            "The retry delay changed from 12 ms to 50 ms for billing.",
            "The retry delay for billing changed from 12 ms to 40 seconds.",
        ),
        (
            "The retry delay for billing was 12 ms, now 40 seconds.",
            "The retry delay is 12 ms for billing.",
        ),
        (
            "The retry delay for billing is 40 seconds, up from 12 ms.",
            "The retry delay is 12 ms for billing.",
        ),
    ],
)
def test_changing_the_unit_with_a_service_before_the_verb_never_retires_a_claim(
    reverse: bool, same_service: bool, a: str, b: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    if not same_service:
        b = b.replace("billing", "shipping")
    if reverse:
        a, b = b, a
    assert not intra_batch_supersessions([a, b], ["first", "next"])
    assert not vu.is_value_update(a, b)


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("backfill", [True, False])
@pytest.mark.parametrize("qualifier", [". This applies to {}.", " for {}.", " for the {} service."])
def test_matching_values_across_days_keeps_each_services_history(
    stored: bool,
    backfill: bool,
    qualifier: str,
) -> None:
    earlier = "The retry limit changed from 20 to 12" + qualifier.format("billing")
    same = "The retry limit changed from 16 to 40" + qualifier.format("billing")
    other = "The retry limit changed from 16 to 40" + qualifier.format("shipping")
    if stored:
        earlier, same, other = (f'"{text}"' for text in (earlier, same, other))
    peers = [
        _peer("p1", "first", same, "2023-05-23"),
        _peer("p2", "second", other, "2023-05-23"),
    ]
    date = "2023-05-22" if backfill else "2023-05-30"
    links = vu.decide_links("n1", "next", earlier, date, peers)
    assert [(link.older_id, link.newer_id) for link in links] == [
        ("n1", "p1") if backfill else ("p1", "n1")
    ]


@pytest.mark.parametrize(
    ("first", "second", "update"),
    [
        (
            "The minimum billing service request timeout is 12ms.",
            "The maximum billing service request timeout is 14ms.",
            False,
        ),
        (
            "The maximum retry count for the billing service is 1 attempt.",
            "The maximum retry delay for the billing service is 14ms.",
            False,
        ),
        (
            "The temperature at station 12A is 15 degrees.",
            "The temperature at station 12B is 15 degrees.",
            False,
        ),
        (
            "The temperature at station 12A is 15°C.",
            "The temperature at station 12B is 16°C.",
            False,
        ),
        ("Flight 12A departs from London.", "Flight 12B departs from London.", False),
        ("The flight number is 12A.", "The flight number is 14A.", False),
        (
            "User attended the onboarding workshop on July 1st.",
            "User attended the onboarding workshop on July 2nd.",
            False,
        ),
        (
            "The billing service request timeout is 1 ms.",
            "The billing service request timeout is 1ms.",
            False,
        ),
        (
            "The maximum billing service upload speed is 5MB/s.",
            "The maximum billing service download speed is 5GB/s.",
            False,
        ),
        (
            "The maximum billing service upload speed is 5MB/s.",
            "The maximum billing service download speed is 6MB/s.",
            False,
        ),
        ("The pump rate is 12rpm.", "The pump rate is 14gpm.", False),
        ("The transfer limit is 12MB.", "The transfer limit is 14Mb.", False),
        ("The latency is 1ms per MB.", "The latency is 1.0ms per Mb.", False),
        (
            "The transfer limit is 12 MB. Record daily.",
            "The transfer limit is 14 Mb. Record daily.",
            False,
        ),
        (
            "The latency is 5 ms per 100 MB. Record daily.",
            "The latency is 6 ms per 100 Mb. Record daily.",
            False,
        ),
        ("The transfer rate is -5 MB/s.", "The transfer rate is 5 Mb/s.", False),
        ("The service timeout is 15 seconds.", "The service interval is 30 seconds.", False),
        ("The latency is -5 s/MB.", "The latency is 5 s/Mb.", False),
        ("The latency is 1ms per MB.", "The latency is 1ms per Mb.", False),
        ("The latency is 1ms per 100 MB.", "The latency is 2ms per 100 Mb.", False),
        ("The latency is 1 ms per 100 MB.", "The latency is 2 ms per 100 Mb.", False),
        ("The latency is 1ms per 100 MB per box.", "The latency is 2ms per 100 Mb per box.", False),
        (
            "The timeout is 5ms on Monday.\nThe policy is on.",
            "The timeout is 5.0ms on Monday.\nThe policy is off.",
            False,
        ),
        (
            "The timeout is 5 ms on Monday.\nThe policy is on.",
            "The timeout is 5.0 ms on Monday.\nThe policy is off.",
            False,
        ),
        ("The latency is 1ms per MB.", "The latency is 2ms per Mb.", False),
        ("The latency is 1ms per MB.", "The latency is 2ms per MB.", True),
        ("The latency is 1ms per 100 MB.", "The latency is 2ms per 100 MB.", True),
        (
            "The retry delay for billing changed from 12 to 40 ms.",
            "The retry delay for billing changed from 12 to 60 seconds.",
            False,
        ),
        (
            "The timeout on server 1 changed from 12 to 40 ms.",
            "The timeout on server 1 changed from 12 to 60 seconds.",
            False,
        ),
        (
            "The retry delay went from 12 to 40 ms.",
            "The retry delay went from 12 to 60 seconds.",
            False,
        ),
        (
            "The retry delay for billing rose from 12 to 40 ms.",
            "The retry delay for billing rose from 12 to 60 seconds.",
            False,
        ),
        (
            "The request timeout moved from 12 to 40 ms.",
            "The request timeout moved from 12 to 60 seconds.",
            False,
        ),
        ("The delay for billing is 1 ms.", "The delay for billing is 1.0 ms.", False),
        ("The timeout on server 1 is 1 ms.", "The timeout on server 1 is 1.0 ms.", False),
        ("The timeout on server 1 is 12 ms.", "The timeout on server 2 is 60 ms.", False),
        ("The request timeout is 1 ms.", "The request timeout is 1.0ms.", False),
        ("The request timeout is 1 ms.", "The request timeout is 1.0 ms.", False),
        ("The transfer limit is 12 MB.", "The transfer limit is 14 Mb.", False),
        ("The pump rate is 12 rpm.", "The pump rate is 14 gpm.", False),
        ("The request timeout is 12 ms.", "The request timeout is 12 s.", False),
        ("The service fee is 12%.", "The service fee is 12.", False),
        ("The power limit is 12 MW.", "The power limit is 14 mW.", False),
        ("The timeout is 01ms.", "The timeout is 1ms.", False),
        ("The pump rate is 12rpm.", "The pump rate is 14rpm.", True),
        ("The billing cutover is 8am.", "The billing cutover is 8pm.", True),
        ("The timeout is 12ms.", "The timeout is 14ms.", True),
        (
            "The retry delay changed from 12 ms to 40 ms.",
            "The retry delay changed from 12 ms to 41 seconds.",
            False,
        ),
        (
            "The retry delay is 40 ms.",
            "The retry delay changed from 12 ms to 41 seconds.",
            False,
        ),
        (
            "The retry delay changed from 12 ms to 40 ms for billing.",
            "The retry delay is 41 seconds for billing.",
            False,
        ),
        (
            "Policy. The retry delay was 12 ms, now 40 ms.",
            "Policy. The retry delay is 41 seconds.",
            False,
        ),
        (
            "The billing service request timeout is 12 ms.",
            "The billing service request timeout is 14ms.",
            True,
        ),
        (
            "The maximum billing service upload speed is 5MB/s.",
            "The maximum billing service upload speed is 6MB/s.",
            True,
        ),
        (
            "The temperature is 3 degrees at station 1, global retry limit 2.",
            "The temperature is 3 degrees at station 2, global retry limit 4.",
            False,
        ),
        (
            "The current temperature is 4 at station 1 with 2 retries.",
            "The current temperature is 4 at station 2 with 4 retries.",
            False,
        ),
        (
            "The global retry limit is 12 and the temperature is 5 degrees at station 1.",
            "The global retry limit is 40 and the temperature is 5 degrees at station 2.",
            False,
        ),
        (
            "The temperature at station 1 is 5 degrees but the global retry limit is 12.",
            "The temperature at station 2 is 5 degrees but the global retry limit is 40.",
            False,
        ),
        (
            "The gate is off but the temperature is 5 degrees at station 1.",
            "The gate is on but the temperature is 5 degrees at station 2.",
            False,
        ),
        (
            "The retry delay is 1 ms for MB records.",
            "The retry delay changed from 2 ms to 1 ms for Mb records.",
            False,
        ),
        (
            "The retry delay was 2ms, now 1ms for MB records.",
            "The retry delay was 3ms, now 4ms for Mb records.",
            False,
        ),
        (
            "The retry delay was 2 ms, now 1 ms. This applies to MB records.",
            "The retry delay was 3 ms, now 4 ms. This applies to Mb records.",
            False,
        ),
        (
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in MB.",
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in Mb.",
            False,
        ),
        (
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in MB.",
            "The timeout is 1.0 ms. The delay is 5 ms. Measure transfer sizes in Mb.",
            False,
        ),
        (
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in MB.",
            "The timeout is 1.0 ms. The delay is 5.0 ms. Measure transfer sizes in Mb.",
            False,
        ),
        (
            "The retry delay is 14 ms for version 2 in MB mode.",
            "The retry delay is 12 ms for version 2 in Mb mode.",
            False,
        ),
        (
            "The timeout is 1 ms. Measure transfer sizes in MB.",
            "The timeout is 1.0 ms. Measure transfer sizes in Mb.",
            False,
        ),
        (
            "The timeout is 1 ms. Measure transfer sizes in MB.",
            "The timeout is 1 ms. Measure transfer sizes in Mb.",
            False,
        ),
        (
            "The retry delay is 12ms. Measure transfer sizes in MB.",
            "The retry delay is 14ms. Measure transfer sizes in Mb.",
            False,
        ),
        (
            "The retry delay is 12 ms for MB records.",
            "The retry delay is 14 ms for Mb records.",
            False,
        ),
        ("The storage temperature is -5°C.", "The storage temperature is 5°C.", True),
    ],
)
@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_a_compact_reading_needs_the_same_subject_and_unit(
    first: str, second: str, update: bool, stored: bool, reverse: bool
) -> None:
    before, after = (second, first) if reverse else (first, second)
    if stored:
        before, after = f'"{before}"', f'"{after}"'
    peer = _peer("one", "before", before, "2023-05-23") | {"cos": 0.99}
    links = vu.decide_links("two", "after", after, "2023-05-24", [peer])
    assert [(link.older_id, link.newer_id) for link in links] == (
        [("one", "two")] if update else []
    )


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_the_retry_count_and_delay_can_both_apply(stored: bool, reverse: bool) -> None:
    count = "The maximum retry count for the sync service is 12 attempts."
    delay = "The maximum retry delay for the sync service is 30 seconds."
    older, newer = (delay, count) if reverse else (count, delay)
    if stored:
        older, newer = f'"{older}"', f'"{newer}"'
    assert not vu.is_value_update(older, newer)
    assert not vu.decide_links(
        "n1", "next", newer, "2023-05-30", [_peer("p1", "first", older, "2023-05-23")]
    )
    assert vu.is_value_update(older, older.replace("12", "15").replace("30", "60"))


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("minus", ["-", "−"])
def test_a_temperature_change_has_to_name_the_same_bound(
    stored: bool, reverse: bool, minus: str
) -> None:
    low = f"The minimum storage temperature is {minus}5 degrees."
    upper = "The maximum storage temperature is 5 degrees."
    same = "The minimum storage temperature is 5 degrees."
    if stored:
        low, upper, same = (f'"{t}"' for t in (low, upper, same))
    for other, links in [(upper, False), (same, True)]:
        before, after = (other, low) if reverse else (low, other)
        peer = _peer("one", "before", before, "2023-05-23") | {"cos": 0.97}
        assert vu.is_value_update(before, after) is links
        assert bool(vu.decide_links("two", "after", after, "2023-05-24", [peer])) is links


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("minus", ["-", "−"])
@pytest.mark.parametrize(
    ("text", "links"),
    [
        ("The station ID is {}5, and the temperature is 14 degrees.", False),
        ("Temperature: 14, station number: {}5", False),
        ("The sensor identifier is {}5 and the pressure reads 1010.", False),
        ("The record ID is {}5, and the temperature is 14 degrees.", False),
        ("The station ID is {}5.", False),
        ("The temperature is {}14 degrees at station ID 5.", True),
        ("The temperature at latitude {}45 is 15 degrees.", False),
        ("Latitude: {}45, Temperature: 15", False),
        ("Latitude is {}45, temperature is 15.", False),
        ("The temperature is 15 degrees where latitude is {}45.", False),
        ("Longitude was {}45 and the temperature was -15 degrees.", False),
        ("The pressure reads 1010 where the latitude is now {}45.", False),
        ("Temperature = -15, Longitude = {}45", False),
        ("Latitude: -45, Temperature: {}15", True),
        ("Temperature = {}15, Longitude = 45", True),
        ("The temperature is 15 degrees at latitude {}45.", False),
        ("The sensor at {}45 degrees is enabled.", False),
        ("The temperature at latitude -45 is {}15 degrees.", True),
        ("The latitude is {}45 degrees.", True),
        ("Latitude is -45, temperature is {}15.", True),
        ("The temperature is {}15 degrees where latitude is -45.", True),
        ("The temperature at station 5 is {}5 degrees.", True),
        ("The temperature is {}0.5 degrees.", True),
        ("The probe reads {}15 degrees and the target is 15 degrees.", True),
        ("The sensor reads {}15 degrees where the latitude is 45.", True),
        ("The station reads {}15 and the baseline is 14.", True),
    ],
)
def test_a_sign_changes_a_reading_only_on_the_same_subject(
    reverse: bool, minus: str, text: str, links: bool
) -> None:
    left, right = text.format(minus), text.format("")
    before, after = (right, left) if reverse else (left, right)
    peer = _peer("one", "before", f'"{before}"', "2023-05-23") | {"cos": 0.9}
    assert vu.is_value_update(before, after) is links
    assert bool(vu.decide_links("two", "after", f'"{after}"', "2023-05-24", [peer])) is links


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("left", "right"),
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
            "The minimum storage temperature is now 2 degrees.",
            "The maximum storage temperature is 5 degrees.",
        ),
        ("The minimum retry rate is 8 per day.", "The maximum retry rate is 12 per day."),
        ("The minimum retry count is 4.", "The maximum retry count is 12."),
        ("The minimum error rate is 2%.", "The maximum error rate is 1%."),
        (
            "The minimum retry rate is 40 events per 1000.",
            "The maximum retry rate is 12 events per 1000.",
        ),
        (
            "The minimum retry rate is 40 events per 1000 calls for billing.",
            "The maximum retry rate is 12 events per 1,000 calls for billing.",
        ),
        (
            "The minimum retry rate is 40 events per 1000 for billing.",
            "The maximum retry rate is 12 events per 1000 for billing. It was 40 events per 1000.",
        ),
        (
            "The minimum retry rate is 8 rows per tenant_id.",
            "The maximum retry rate is 12 rows per tenant_id.",
        ),
        (
            "The minimum retry rate is 40 per client per day.",
            "The maximum retry rate is 12 per client per day.",
        ),
        (
            "The minimum retry rate is 8 requests per client each hour.",
            "The maximum retry rate is 12 requests per client each hour.",
        ),
        (
            "The minimum storage temperature is 6 degrees.",
            "The maximum storage temperature is now 5 degrees.",
        ),
        ('{"latitude": -45, "temperature": 15}', '{"latitude": 45, "temperature": 15}'),
        ('{"sensor":{"longitude":-30},"reading":8}', '{"sensor":{"longitude":30},"reading":8}'),
        ('{"site": -45, "height": 15}', '{"site": 45, "height": 15}'),
        (
            "The temperature at latitude -45 changed from 10 to 15 degrees.",
            "The temperature at latitude 45 is 15 degrees.",
        ),
        (
            "The minimum storage temperature changed from 2 to 6 degrees.",
            "The maximum storage temperature is 5 degrees.",
        ),
        (
            "The minimum storage temperature is 2 degrees.",
            "The maximum storage temperature changed from 7 to 5 degrees.",
        ),
    ],
)
def test_a_record_at_a_different_location_or_bound_is_not_an_update(
    reverse: bool, left: str, right: str
) -> None:
    before, after = (right, left) if reverse else (left, right)
    peer = _peer("one", "before", before, "2023-05-23") | {"cos": 0.93}
    assert not vu.is_value_update(before, after)
    assert not vu.decide_links("two", "after", after, "2023-05-24", [peer])


@pytest.mark.parametrize("high", ["−6", "6"])
def test_a_new_upper_bound_does_not_replace_the_lower_one(high: str) -> None:
    low = "The minimum storage temperature is −5 degrees."
    upper = f"The maximum storage temperature is {high} degrees."
    assert not vu.is_value_update(low, upper)
    assert not vu.is_value_update(upper, low)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize(
    "subject", ["Retry window", "A retry window", "Our retry window", "The new retry window"]
)
@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("for billing", "for shipping"),
        ("on node 1", "on node 2"),
        ("in production", "in staging"),
        ("at station 1", "at station 2"),
        ("for billing at 08:00 east 1", "for billing at 08:00 west 1"),
        ("for billing at 8 a.m. East Station", "for billing at 8 a.m. West Station"),
        ("for billing at 08:00 east", "for billing at 08:00 west"),
        ("for billing at 8 pm CAT 1", "for billing at 8 pm WAT 1"),
        ("for billing at 08:00 east-1", "for billing at 08:00 west-1"),
        ("for billing at 8 a.m. east.edge", "for billing at 8 a.m. west.edge"),
        ("for billing at 08:00 east/db", "for billing at 08:00 west/db"),
        ("for billing at 08:00 test", "for billing at 08:00 cost"),
    ],
)
def test_different_services_block_imports_when_the_subject_changes(
    reverse: bool, before: bool, subject: str, one: str, two: str
) -> None:
    if before:
        a = f"The retry window {one} is 12 seconds."
        b = f"{subject} {two} is 40 seconds."
    else:
        a = f"The retry window is 12 seconds {one}."
        b = f"{subject} is 40 seconds {two}."
    previous, current = (a, b) if reverse else (b, a)
    assert not vu.is_value_update(previous, current)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("clock", ["8 a.m.", "8 A.M.", "8 a. m.", "8:30 a. m.", "8 p.m.", "08:00"])
def test_an_import_keeps_the_service_after_a_leading_time(clock: str, reverse: bool) -> None:
    a = f"For billing at {clock} east 1, the retry window is 12 seconds."
    b = f"For billing at {clock} west 1, our retry window is 40 seconds."
    previous, current = (a, b) if reverse else (b, a)
    assert not vu.is_value_update(previous, current)


@pytest.mark.parametrize("parsed", [True, False])
@pytest.mark.parametrize(
    "stamp", ["2023-05-30T00:00:00.123Z", "2023-05-30T05:30:00+05:30", "2023-05-29T20:00:00-04:00"]
)
def test_an_import_uses_the_day_and_second_the_store_keeps(stamp: str, parsed: bool) -> None:
    earlier = _peer("p", "previous", OLD, "2023-05-29")
    reported = datetime.fromisoformat(stamp) if parsed else stamp
    (link,) = vu.decide_links("n", "next", NEW, reported, [earlier])
    assert link.newer_at == datetime(2023, 5, 30)
    assert not vu.decide_links("n", "next", NEW, "2023-05-30T00:30:00+01:00", [earlier])


def test_decide_links_marks_the_older_side() -> None:
    peers = [_peer("p1", "user_running_personal_best", OLD, "2023-05-23")]
    links = vu.decide_links("n1", "user_5k_personal_best_time", NEW, "2023-05-30", peers)
    assert len(links) == 1 and links[0].older_id == "p1" and links[0].newer_id == "n1"
    # The new row can be the OLDER one (backfilled): then it is superseded.
    links = vu.decide_links("n1", "k", OLD, "2023-05-23", [_peer("p2", "k2", NEW, "2023-05-30")])
    assert links[0].older_id == "n1" and links[0].newer_id == "p2"


def test_decide_links_retires_no_row_behind_an_undecided_peer() -> None:
    # A backdated decided row is the older side of a later-dated idea: it is not retired.
    idea = {**_peer("p2", "k2", NEW, "2023-05-30"), "undecided": True}
    assert vu.decide_links("n1", "k", OLD, "2023-05-23", [idea]) == []
    # An older idea still retires behind the decided row.
    idea = {**_peer("p1", "k1", OLD, "2023-05-23"), "undecided": True}
    links = vu.decide_links("n1", "k", NEW, "2023-05-30", [idea])
    assert [(ln.older_id, ln.newer_id) for ln in links] == [("p1", "n1")]


def test_decide_links_links_every_older_peer() -> None:
    peers = [
        _peer("p1", "k1", "User's personal best for 5k is 25 minutes", "2023-05-23"),
        _peer("p2", "k2", "User's personal best for 5k is 27 minutes", "2023-05-10"),
    ]
    new = "User's personal best for 5k is 22 minutes"
    links = vu.decide_links("n1", "k", new, "2023-05-30", peers)
    assert [(ln.older_id, ln.newer_id) for ln in links] == [("p1", "n1"), ("p2", "n1")]


def test_decide_links_needs_a_strictly_later_day() -> None:
    # Undated on either side: no link (an update happens across time).
    assert vu.decide_links("n1", "k", NEW, "2023-05-30", [_peer("p1", "k1", OLD, None)]) == []
    assert vu.decide_links("n1", "k", NEW, None, [_peer("p1", "k1", OLD, "2023-05-23")]) == []
    # Same day: an enumeration ("Article 12 …" / "Article 13 …"), not an update.
    assert (
        vu.decide_links("n1", "k", NEW, "2023-05-30", [_peer("p1", "k1", OLD, "2023-05-30")]) == []
    )
    # Same memory_key is a rewrite, never a link.
    assert (
        vu.decide_links("n1", "k", NEW, "2023-05-30", [_peer("p1", "k", OLD, "2023-05-23")]) == []
    )


def test_is_value_update_rejects_same_template_enumerations_by_overlap_floor() -> None:
    # Template-heavy pairs pass the overlap floor; the date rule above is what
    # keeps them apart. Record the shape so the floor is not lowered blindly.
    a = "Assistant provided prices for Seventh Generation refill packs, ranging from $8 to $42 depending on the size"
    b = "Assistant provided prices for Method refill packs, ranging from $5 to $32 depending on the size and type"
    assert vu.is_value_update(a, b)  # same day in the corpus → decide_links drops it


class _FakeCH:
    """Answers the codes-first peer read from `rows`, each with its `cos`: stage A the
    rows' vectors, stage B the rows."""

    def __init__(self, rows: list[dict[str, Any]] | Exception) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append(params or {})
        if isinstance(self.rows, Exception):
            raise self.rows
        if "IN {ids:" in sql:
            return [{"scope_tags": [], **r} for r in self.rows]
        return [{"memory_key": r["memory_key"], "dist": 1 - r["cos"]} for r in self.rows]


@pytest.mark.parametrize(
    "change", ["none", "allowed", "key", "edited", "moved", "redated", "hidden", "gone"]
)
async def test_the_import_checks_both_values_and_the_review_under_lock(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from server.core.hashing import sha256_value_json
    from server.memory.app import conflict_resolver
    from server.memory.store import conflicts, reads

    (link,) = vu.decide_links(
        "new", "later", NEW, "2023-05-30", [_peer("old", "earlier", OLD, "2023-05-23")]
    )

    def row(key: str, content: str, day: int):
        return SimpleNamespace(
            memory_key=key,
            value_text=content,
            valid_at=datetime(2023, 5, day),
            version=day,
            memory_type="semantic",
            source_class="extracted",
            tags=[],
            session_id="-",
            content_sha256=sha256_value_json(content),
            status="active",
            tombstoned_at=None,
            expires_at=None,
            valid_to=None,
            sensitivity="low",
        )

    first, second = row("earlier", OLD, 23), row("later", NEW, 30)
    heads = {"old": first, "new": second}
    if change == "gone":
        del heads["new"]
    if change == "moved":
        second.value_text = TRAIN
    if change == "redated":
        first.valid_at = second.valid_at
    if change == "hidden":
        second.sensitivity = "high"
    locked = False

    async def read(org, namespace, ids, *, ch, strong):
        assert (org, namespace, ids, strong) == ("o", "ns", ["old", "new"], True)
        return heads

    @asynccontextmanager
    async def hold(org, namespace, a, b):
        nonlocal locked
        assert (org, namespace, a, b) == ("o", "ns", first, second)
        locked = True
        try:
            yield
        finally:
            locked = False

    async def allowed(org, namespace, a, b):
        assert locked and (org, namespace, a, b) == ("o", "ns", "earlier", "later")
        return {
            "allowed": (first.content_sha256, second.content_sha256),
            "key": ("", ""),
            "edited": (first.content_sha256, sha256_value_json(TRAIN)),
            "none": None,
        }[change]

    monkeypatch.setattr(reads, "heads_by_ids_for_write", read)
    monkeypatch.setattr(conflict_resolver, "_pair_locks", hold)
    monkeypatch.setattr(conflicts, "allowed_pair", allowed)
    async with vu._review_update("o", "ns", link, object()) as guard:
        if change in {"none", "edited"}:
            assert locked and guard == ({"old": first.version, "new": second.version}, 0.0)
        else:
            assert guard is None
    assert not locked


async def test_link_value_updates_writes_supersession_on_the_older_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory import store as memory_repo

    writes: list[tuple[list[str], dict[str, Any]]] = []

    async def fake_write(
        org: str, ids: list[str], update: Any, *, ch: Any = None, **_kw: Any
    ) -> int:
        from types import SimpleNamespace

        row = SimpleNamespace(
            memory_id=ids[0],
            value_text=OLD,
            tags=[],
            session_id="-",
            conflict_with=[],
            status="active",
            pinned=False,
        )
        assert not _kw["skip"](row)
        writes.append((ids, update(row)))
        # The writer hears the version rows it built: dicts, the update applied.
        _kw["on_written"]([{**vars(row), **update(row)}])
        return len(ids)

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", fake_write)
    monkeypatch.setattr(
        vu, "_review_update", lambda org, ns, link, ch: nullcontext(({link.newer_id: 1}, 0.0))
    )
    ch = _FakeCH([_peer("p1", "user_running_personal_best", OLD, "2023-05-23")])
    rows = [
        {
            "memory_id": "n1",
            "memory_key": "user_5k_personal_best_time",
            "memory_type": "semantic",
            "value": NEW,
            "valid_at": datetime(2023, 5, 30),
            "created_at": datetime(2026, 1, 2),
        }
    ]
    rep = await vu.link_value_updates(
        org="o",
        namespace="ns",
        rows=rows,
        embeddings_by_key={"user_5k_personal_best_time": [0.1, 0.2]},
        agent="a",
        ch=ch,
    )
    assert rep.checked == 1 and len(rep.links) == 1 and rep.errors == 0
    assert ch.calls[0]["max_dist"] == pytest.approx(0.25) and ch.calls[0]["dim"] == 2
    ids, overrides = writes[0]
    assert ids == ["p1"]
    assert overrides["status"] == "superseded" and overrides["superseded_by"] == "n1"
    assert overrides["invalid_at"] == datetime(2023, 5, 30)


async def test_link_value_updates_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory import store as memory_repo

    async def boom(*a: Any, **k: Any) -> int:
        raise AssertionError("must not write")

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", boom)
    rep = await vu.link_value_updates(
        org="o",
        namespace="ns",
        rows=[{"memory_id": "n1", "memory_key": "k", "value": NEW}],
        embeddings_by_key={"k": [0.1]},
        agent="a",
        ch=_FakeCH(RuntimeError("ch down")),
    )
    assert rep.links == [] and rep.errors == 1
    # No embedding for the key → nothing to look up, no error.
    rep = await vu.link_value_updates(
        org="o",
        namespace="ns",
        rows=[{"memory_id": "n1", "memory_key": "k", "value": NEW}],
        embeddings_by_key={},
        agent="a",
        ch=_FakeCH([]),
    )
    assert rep.checked == 1 and rep.links == [] and rep.errors == 0


def test_enabled_precedence_request_over_contextvar_over_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server.memory.app import bulk_set as bulk_set
    from server.memory.app.extract import handler as hm

    monkeypatch.setattr(
        hm, "get_client", lambda: SimpleNamespace(query_all=AsyncMock(return_value=[]))
    )
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_extract_value_updates", False)
    assert bulk_set.value_updates_enabled(None) is False
    tok = hm.detect_updates_override.set(True)
    try:
        assert bulk_set.value_updates_enabled(None) is True
        assert bulk_set.value_updates_enabled(False) is False
    finally:
        hm.detect_updates_override.reset(tok)
    monkeypatch.setattr(settings, "memory_extract_value_updates", True)
    assert bulk_set.value_updates_enabled(None) is True


async def test_duplicate_rows_do_not_link(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _FakeCH([_peer("p1", "k1", OLD, "2023-05-23")])
    rows = [
        {
            "memory_id": "n1",
            "memory_key": "k",
            "memory_type": "semantic",
            "status": "duplicate",
            "value": NEW,
            "valid_at": datetime(2023, 5, 30),
            "created_at": datetime(2026, 1, 2),
        }
    ]
    rep = await vu.link_value_updates(
        org="o", namespace="ns", rows=rows, embeddings_by_key={"k": [0.1]}, agent="a", ch=ch
    )
    assert rep.links == [] and ch.calls == []


async def test_a_value_update_leaves_an_older_row_rewritten_as_a_definition(monkeypatch) -> None:
    from types import SimpleNamespace

    from server.memory import store as memory_repo

    skips: list[Any] = []

    async def fake_write(org: str, ids: list[str], update: Any, **kw: Any) -> int:
        skips.append(kw["skip"])
        return 0

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", fake_write)
    monkeypatch.setattr(
        vu, "_review_update", lambda org, ns, link, ch: nullcontext(({link.newer_id: 1}, 0.0))
    )
    old = "User's personal best for 5k is 25 minutes"
    ch = _FakeCH([_peer("p1", "user_running_personal_best", old, "2023-05-23")])
    row = {
        "memory_id": "n1",
        "memory_key": "user_5k_personal_best_time",
        "memory_type": "semantic",
        "value": "User's personal best for 5k is 22 minutes",
        "valid_at": datetime(2023, 5, 30),
        "created_at": datetime(2026, 1, 2),
    }
    await vu.link_value_updates(
        org="o",
        namespace="ns",
        rows=[row],
        embeddings_by_key={"user_5k_personal_best_time": [0.3, 0.4]},
        agent="a",
        ch=ch,
    )
    # The older row's current version, re-read before the write, is now a session's definition.
    reread = SimpleNamespace(
        memory_id="p1",
        value_text=old,
        tags=[],
        status="active",
        pinned=False,
        lock_mode="",
        memory_type="definition",
        agent="a",
        user_id="u",
        session_id="s1",
    )
    assert skips and skips[0](reread)


async def test_link_value_updates_reads_no_peer_for_a_definition() -> None:
    ch = _FakeCH([])
    row = {
        "memory_id": "n1",
        "memory_key": "definition/arr",
        "memory_type": "definition",
        "value": "ARR is annual recurring revenue",
        "valid_at": datetime(2026, 1, 2),
        "created_at": datetime(2026, 1, 2),
    }
    rep = await vu.link_value_updates(
        org="o",
        namespace="ns",
        rows=[row],
        embeddings_by_key={"definition/arr": [0.1, 0.2]},
        agent="a",
        ch=ch,
    )
    assert ch.calls == [] and rep.links == []


async def test_set_from_messages_starts_its_link_count_at_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker replays queued requests one after another in one task: a request that writes
    nothing must not report the previous request's value-update links."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server.memory.api.models_bulk import (
        MemorySetFromMessagesInput,
        MemorySetFromMessagesOutput,
    )
    from server.memory.app import bulk_set as bulk_set
    from server.memory.app.extract import handler as hm

    monkeypatch.setattr(
        hm, "get_client", lambda: SimpleNamespace(query_all=AsyncMock(return_value=[]))
    )

    async def _enqueued(_inp: object, _rule_agent: str) -> MemorySetFromMessagesOutput:
        return MemorySetFromMessagesOutput(written=[])

    monkeypatch.setattr(hm, "_enqueue_deferred", _enqueued)
    hm.last_value_updates_linked.set(7)
    await hm.handle_memory_set_from_messages(
        MemorySetFromMessagesInput(
            org="o",
            namespace="ns",
            agent="a",
            messages=[{"role": "user", "content": "hi"}],
            defer=True,
            detect_updates=True,
        )
    )
    assert hm.last_value_updates_linked.get() == 0
    assert hm.detect_updates_override.get() is True


class _OneFact:
    """The extraction model: one fact, cited to the user's turn."""

    provider = "fake"
    model = "fake-extractor"

    async def complete(self, system: str, user: str, *args: Any, **kw: Any) -> Any:
        from server.llm.client import LLMResult

        text = (
            '{"facts": [{"key": "run_best_time", "value": "The 5K personal best is 25:50.", '
            '"source_message_indices": [0]}]}'
        )
        return LLMResult(text=text, tokens_in=1, tokens_out=1, provider="fake", model="m")


@pytest.mark.usefixtures("no_key_versions")
async def test_set_from_messages_answers_the_value_updates_its_write_links(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """Through the handler and memory.bulk_set: the links the write's follow-ups count are
    the count the request answers, since the follow-ups run in the request's own task."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import server.identity.app.namespace_ontology as ont
    import server.knowledge.app.conversations as conversations
    import server.memory.app.extract.handler as mx
    import server.memory.app.pipeline as pipe
    from server.memory.api.models_bulk import MemorySetFromMessagesInput
    from server.memory.app.extract import client as extract_client
    from server.memory.app.extract import extract as extract_mod
    from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs
    from tests.unit.switch_state import policies_read_now

    async def nothing(*a: Any, **k: Any) -> Any:
        return 0

    async def no_evidence(*a: Any, **k: Any) -> list[str]:
        return []

    async def cold(org: str, ns: str, **_: Any) -> None:
        return None

    async def no_conflict_policy(state: Any) -> bool:
        return False

    async def no_backfill(facts: Any, *, client: Any) -> Any:
        return facts, None, 0

    linked: list[list[str]] = []

    async def link(*, rows: list[dict[str, Any]], **_: Any) -> Any:
        linked.append([r["memory_key"] for r in rows])
        return SimpleNamespace(links=["older run_best_time"], follow_links=[])

    wire_stubs(monkeypatch, StubCH(), BatchEmbedder(), [])
    no_delete_in_flight(monkeypatch)
    monkeypatch.setattr(conversations, "namespace_recording_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr("server.memory.store.refusals.check_intake", AsyncMock())
    monkeypatch.setattr(extract_client, "get_llm_client", _OneFact)
    monkeypatch.setattr(extract_mod, "_backfill_relations", no_backfill)
    monkeypatch.setattr(pipe, "_newest_wins", no_conflict_policy)
    monkeypatch.setattr(mx, "_write_source_evidence", no_evidence)
    monkeypatch.setattr(mx, "_link_written_memories_to_evidence", nothing)
    monkeypatch.setattr(mx, "write_memory_chunks", nothing)
    monkeypatch.setattr(mx, "_write_session_summary", nothing)
    monkeypatch.setattr(ont, "snapshot_or_none", cold)
    monkeypatch.setattr(vu, "link_value_updates", link)
    settings_override(
        memory_extract_coverage_sweep_auto_min_statements=0,
        memory_extract_coverage_sweep_auto_min_uncovered=0,
    )
    policies_read_now({})
    out = await mx.handle_memory_set_from_messages(
        MemorySetFromMessagesInput(
            org="o",
            namespace="n",
            agent="a",
            session_id="s",
            messages=[{"role": "user", "content": "My 5K personal best is now 25:50."}],
            pipeline_steps=[{"step_id": "loom.llm_extract"}, {"step_id": "loom.bulk_write"}],
            detect_updates=True,
        )
    )
    assert linked == [["run_best_time"]]
    assert out.value_updates_linked == 1


async def test_undecided_row_supersedes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # An undecided row disputes nothing: value-update linking never retires an older
    # neighbour behind it, while a decided row of the same batch is still linked.
    from types import SimpleNamespace

    from server.memory.app import bulk_set, key_supersession
    from server.memory.app.bulk_rows import _BulkWriteState

    linked: list[list[str]] = []

    async def link(*, rows: list[dict[str, Any]], **_: Any) -> Any:
        linked.append([r["memory_key"] for r in rows])
        return SimpleNamespace(links=[], follow_links=[])

    async def supersede(**_: Any) -> int:
        return 0

    monkeypatch.setattr(vu, "link_value_updates", link)
    monkeypatch.setattr(key_supersession, "supersede_same_key_rows", supersede)
    state = _BulkWriteState()
    coding = "source:claude-code"
    state.memory_rows = [
        {
            "memory_key": "ci_cache",
            "memory_type": "preference",
            "tags": [coding, "source_role:assistant"],
            "version": 1,
        },
        {
            "memory_key": "package_manager",
            "memory_type": "preference",
            "tags": [coding, "source_role:user"],
            "version": 1,
        },
    ]
    write = SimpleNamespace(org="o", namespace="ns", agent="a", detect_updates=True)
    await bulk_set._bulk_post_insert_links(None, write, state, [])  # type: ignore[arg-type]
    assert linked == [["package_manager"]]
