"""The audit store's statements on clickhouse-local over the production tables: a draw's
key-range arms over `item_links`, the sample ids it hashes, and the samples, labels and
counts of `link_audit_labels`.

A defect these fail on: an arm that reads another asserter, a retracted link or one
drawn already, drawn ids past one form field that fail the draw or are not left out, an
arm that does not stop at its limit, arms answered out of the starts' order, a sample id
that is not the 16-digit hash of the link's key (or loses its leading zeros), a label
that a sample drawn again replaces, a retired sample answered, labelled or counted, or
one a later draw cannot take again, counts read across extractor versions or from
unlabelled samples, a removed source's label counted for a source added again under its
name, a stopped version's label counted for a rule that takes its id and version, the
samples an answer's counts judge read out of sample-id order, from before a page's
start, past its limit or with a retired sample, a page that reads every sample past its
start, and an audit-table read that misses another replica's writes, or a draw that
waits on them."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.core.ch import sequential_reads_active
from server.knowledge.domain.item_links import Authority, Basis, ItemRef, LinkAssertion
from server.knowledge.store import link_audits as store
from server.knowledge.store.item_links import link_row

# The conftest fakes the module's retirements: these are the statements.
from server.knowledge.store.link_audits import retire_sources, retire_versions
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.item_link_rows import AT, ORG, insert, writer

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

NS = "eng"
X = "extractor:tickets/ticket_refs@2"
OWNERS = [f"https://tracker.example.com/OPS/{i}" for i in (1, 2, 3)]


def link(
    owner: str, to: str, *, asserter: str = X, removed: bool = False, version: int = 1
) -> dict[str, Any]:
    a = LinkAssertion("references", owner, to, Basis.STATED, Authority.STRONG, asserter)
    return link_row(
        ItemRef(ORG, NS, owner, 1), a, writer("sync"), asserted_at=AT, version=version,
        removed_at=AT if removed else None,
    )  # fmt: skip


async def test_a_draw_reads_each_arm_on_in_key_order_past_the_drawn(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    t = "https://tracker.example.com/OPS/{}"
    await insert(
        ch,
        "loom.item_links",
        [
            link(OWNERS[0], t.format(70)),
            link(OWNERS[0], t.format(71)),
            link(OWNERS[1], t.format(72)),
            link(OWNERS[1], t.format(73), asserter="field:parent"),
            link(OWNERS[2], t.format(74)),
            link(OWNERS[2], t.format(75), removed=True, version=2),
            link(OWNERS[2], t.format(75)),
        ],
    )
    at = [store.Position(o) for o in OWNERS]

    every = await store.candidates(ORG, NS, X, at[:1], [], per=10, ch=ch)
    # Read without FINAL: the retracted link's live version is answered, and the keyed
    # read of the owners' newest versions tells it apart.
    assert {(r["owner_uri"], r["to_address"]) for r in every} == {
        (OWNERS[0], t.format(70)),
        (OWNERS[0], t.format(71)),
        (OWNERS[1], t.format(72)),
        (OWNERS[2], t.format(74)),
        (OWNERS[2], t.format(75)),
    }
    live = await store.live_samples(ORG, NS, X, OWNERS, ch=ch)
    assert {r["to_address"] for r in every if r["sample_id"] in live} == {
        t.format(n) for n in (70, 71, 72, 74)
    }
    assert [r["owner_uri"] for r in every] == sorted(r["owner_uri"] for r in every)
    assert all(re.fullmatch(r"[0-9a-f]{16}", r["sample_id"]) for r in every)
    assert len({r["sample_id"] for r in every}) == 5

    # One arm a position, each stopping at its limit, answered in the arms' order with
    # its index; a drawn link is skipped.
    first = every[0]["sample_id"]
    third = next(r for r in every if r["owner_uri"] == OWNERS[2])
    for _ in range(5):
        arms = await store.candidates(ORG, NS, X, [at[2], at[0]], [first], per=1, ch=ch)
        assert [(r["arm"], r["owner_uri"]) for r in arms] == [(0, OWNERS[2]), (1, OWNERS[0])]
        assert [r["sample_id"] for r in arms] == [third["sample_id"], every[1]["sample_id"]]
    again = await store.candidates(ORG, NS, X, at[:1], [], per=10, ch=ch)
    assert [r["sample_id"] for r in again] == [r["sample_id"] for r in every]

    # An arm reads on past the key of the last link it examined, into the next owner.
    second = every[1]
    past = store.Position(
        second["owner_uri"], second["relation"], second["to_key"], second["from_key"]
    )
    on = await store.candidates(ORG, NS, X, [past], [], per=2, ch=ch)
    assert [r["sample_id"] for r in on] == [r["sample_id"] for r in every[2:4]]

    # Drawn ids past what one form field carries are bound in more than one parameter,
    # and every one of them is still left out.
    many = [*(f"{i:016x}" for i in range(4_000)), first]
    assert not ch_params.fits(many)
    rest = await store.candidates(ORG, NS, X, at[:1], many, per=10, ch=ch)
    assert [r["sample_id"] for r in rest] == [r["sample_id"] for r in every[1:]]


def test_a_sample_id_keeps_its_leading_zeros() -> None:
    """`hex` drops a hash's leading zero bytes; the id is padded back to 16 digits."""
    values = (
        "SELECT 'eng' AS namespace, 'o' AS owner_uri, 'x' AS asserter, 'r' AS relation, "
        "toUInt64(1) AS to_key, toUInt64(2) AS from_key"
    )
    [row] = clickhouse_local.run(
        [],
        f"SELECT {store.SAMPLE_ID_SQL} AS id, "
        "lower(hex(cityHash64(namespace, owner_uri, asserter, relation, to_key, from_key))) AS raw, "
        "leftPad(lower(hex(toUInt64(255))), 16, '0') AS small "
        f"FROM ({values})",
    )
    assert re.fullmatch(r"[0-9a-f]{16}", row["id"]) and row["id"].endswith(row["raw"])
    assert row["small"] == "00000000000000ff"


def sample(
    sample_id: str, *, version: int = 2, owner: str = OWNERS[0], retired: int = 0
) -> dict[str, Any]:
    return store.sample_row(
        org=ORG,
        namespace=NS,
        source="tickets",
        extractor="ticket_refs",
        version=version,
        owner_namespace=NS,
        owner_revision=4,
        link={
            "sample_id": sample_id,
            "owner_uri": owner,
            "relation": "references",
            "from_address": owner,
            "to_address": "https://tracker.example.com/OPS/70",
        },
        span=(3, 8),
        actor="process:sync",
        retired=retired,
    )


async def version_counts(*audit: Any, ch: Any) -> tuple[int, int, int]:
    """The version's (correct, incorrect, unlabelled) samples as an answer's counts read
    them, a page of two at a time to its last sample."""
    labels: list[str] = []
    after = ""
    while True:
        page = await store.counted_samples(*audit, after=after, limit=2, ch=ch)
        labels += [str(r["label"]) for r in page]
        if len(page) < 2:
            return labels.count("correct"), labels.count("incorrect"), labels.count("unlabelled")
        after = str(page[-1]["sample_id"])


async def test_a_label_outlives_a_sample_drawn_again(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    audit = (ORG, NS, "tickets", "ticket_refs", 2)
    await store.insert_samples([sample("00000000000000a1"), sample("00000000000000a2")], ch=ch)
    await store.insert_samples([sample("00000000000000a9", version=1)], ch=ch)
    row = await store.sample(*audit, "00000000000000a1", ch=ch)
    assert row is not None and row["label"] == "unlabelled" and row["span_end"] == 8
    labelled = store.label_row(
        row,
        "correct",
        agent="-",
        user_id="ops@acme.com",
        session_id="-",
        actor="human:ops@acme.com",
    )
    await store.insert_label(labelled, ch=ch)
    # A concurrent call draws the same link again.
    await store.insert_samples([sample("00000000000000a1")], ch=ch)

    rows = await store.samples(*audit, ch=ch)
    assert [(r["sample_id"], r["label"]) for r in rows] == [
        ("00000000000000a1", "correct"),
        ("00000000000000a2", "unlabelled"),
    ]
    assert rows[0]["user_id"] == "ops@acme.com"
    assert await version_counts(*audit, ch=ch) == (1, 0, 1)
    assert await version_counts(ORG, NS, "tickets", "ticket_refs", 1, ch=ch) == (0, 0, 1)
    assert await store.sample(*audit, "0123456789abcdef", ch=ch) is None

    # An unlabelled sample cut again at its owner's new revision; a label given before
    # the cut was stored stands.
    a2 = await store.sample(*audit, "00000000000000a2", ch=ch)
    assert a2 is not None
    await store.insert_samples([store.recut_row(a2, 5, (10, 15))], ch=ch)
    # a1 as read before its label
    stale_cut = store.recut_row(row, 5, (10, 15))
    await store.insert_samples([stale_cut], ch=ch)
    recut = {r["sample_id"]: r for r in await store.samples(*audit, ch=ch)}
    assert (
        recut["00000000000000a2"]["owner_revision"],
        recut["00000000000000a2"]["span_start"],
    ) == (
        5,
        10,
    )
    assert (recut["00000000000000a1"]["label"], recut["00000000000000a1"]["owner_revision"]) == (
        "correct",
        4,
    )

    # A sample whose match is gone, retired: no longer a sample to answer or label, nor
    # counted, until a draw takes its link again above the retired row.
    await store.insert_samples([store.retired_row(recut["00000000000000a2"])], ch=ch)
    assert await store.sample(*audit, "00000000000000a2", ch=ch) is None
    assert await version_counts(*audit, ch=ch) == (1, 0, 0)
    retired = {r["sample_id"]: r for r in await store.samples(*audit, ch=ch)}
    assert (retired["00000000000000a2"]["removed"], retired["00000000000000a1"]["removed"]) == (
        1,
        0,
    )
    above = int(retired["00000000000000a2"]["version"])
    await store.insert_samples([sample("00000000000000a2", retired=above)], ch=ch)
    again = await store.sample(*audit, "00000000000000a2", ch=ch)
    assert again is not None and again["owner_revision"] == 4
    assert await version_counts(*audit, ch=ch) == (1, 0, 1)

    counts = await store.org_label_counts(ORG, ch=ch)
    assert sorted((r["extractor_version"], r["correct"], r["incorrect"]) for r in counts) == [
        (1, 0, 0),
        (2, 1, 0),
    ]
    assert await store.labelled_orgs(ch=ch) == [ORG]


async def test_the_counts_read_the_live_samples_of_the_version_a_page_at_a_time(
    tmp_path: Path,
) -> None:
    """An answer's counts read the version's samples in pages in sample-id order, each
    page after the last id of the one before and up to its limit, each sample with the
    owner and ends that decide whether a caller may read it and its label as last
    written: a retired sample, or one of another version, is not among them."""
    ch = item_link_rows.kept(tmp_path)
    audit = (ORG, NS, "tickets", "ticket_refs", 2)
    await store.insert_samples(
        [
            sample("00000000000000a3", owner=OWNERS[2]),
            sample("00000000000000a1"),
            sample("00000000000000a2", owner=OWNERS[1]),
            sample("00000000000000a0", version=3),
        ],
        ch=ch,
    )
    row = await store.sample(*audit, "00000000000000a2", ch=ch)
    assert row is not None
    await store.insert_label(
        store.label_row(row, "incorrect", agent="-", user_id="-", session_id="-", actor="-"),
        ch=ch,
    )
    first = await store.sample(*audit, "00000000000000a1", ch=ch)
    assert first is not None
    await store.insert_samples([store.retired_row(first)], ch=ch)

    judged = await store.counted_samples(*audit, after="", limit=10, ch=ch)
    pages = [await store.counted_samples(*audit, after="", limit=1, ch=ch)]
    for _ in range(2):
        after = str(pages[-1][-1]["sample_id"])
        pages.append(await store.counted_samples(*audit, after=after, limit=1, ch=ch))

    assert judged == [
        {
            "sample_id": sid,
            "owner_namespace": NS,
            "owner_uri": owner,
            "from_address": owner,
            "to_address": "https://tracker.example.com/OPS/70",
            "label": label,
        }
        for sid, owner, label in (
            ("00000000000000a2", OWNERS[1], "incorrect"),
            ("00000000000000a3", OWNERS[2], "unlabelled"),
        )
    ]
    assert pages == [judged[:1], judged[1:], []]


class _Sent:
    """A client that keeps each statement it is sent and answers it with no row."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sent.append((sql, params))
        return []


async def test_a_page_of_the_counts_reads_near_its_limit(tmp_path: Path) -> None:
    """Fails when a page's read reads every sample of the version past its start, as a
    `FINAL` read in key order does on several threads and in blocks wider than a granule:
    of 4,096 samples, the page of 256 after the 2,048th reads at most a few granules more
    than the samples it takes."""
    ch = item_link_rows.kept(tmp_path)
    audit = (ORG, NS, "tickets", "ticket_refs", 2)
    await ch.execute(
        "INSERT INTO loom.link_audit_labels (org, namespace, source_name, extractor_id, "
        "extractor_version, sample_id, owner_namespace, owner_uri, from_address, to_address, "
        "label, version) SELECT {org:String}, {ns:String}, 'tickets', 'ticket_refs', 2, "
        "leftPad(lower(hex(number)), 16, '0'), {ns:String}, concat('o', toString(number)), "
        "concat('o', toString(number)), 't', 'unlabelled', 1 FROM numbers(4096)",
        {"org": ORG, "ns": NS},
    )
    after = f"{2047:016x}"
    page = await store.counted_samples(*audit, after=after, limit=256, ch=ch)
    sent = _Sent()
    await store.counted_samples(*audit, after=after, limit=256, ch=sent)  # type: ignore[arg-type]
    [(sql, params)] = sent.sent

    assert [r["sample_id"] for r in page] == [f"{i:016x}" for i in range(2048, 2304)]
    assert ch.rows_read(sql, params) <= 5 * 256


def test_a_page_of_the_counts_merges_in_blocks_of_one_granule_of_the_audit_table() -> None:
    """Fails when the audit table's granule changes and the page's block does not: a wider
    block reads past the page's limit, a narrower one only adds blocks."""
    block = re.search(r"max_block_size = (\d+)", store._COUNTED_IN_ORDER)
    assert block is not None
    granule = re.findall(r"index_granularity = (\d+)", clickhouse_local.ddl("link_audit_labels"))
    assert granule == [block[1]]


async def test_a_retired_source_leaves_no_sample_or_label(tmp_path: Path) -> None:
    """A removed source's samples and labels are retired, its labeller kept for a user
    erasure; another source's stay. A source added again under the name counts none, and
    its draw of the same link writes above the retired row."""
    ch = item_link_rows.kept(tmp_path)
    audit = (ORG, NS, "tickets", "ticket_refs", 2)
    await store.insert_samples([sample("00000000000000a1"), sample("00000000000000a2")], ch=ch)
    row = await store.sample(*audit, "00000000000000a1", ch=ch)
    assert row is not None
    await store.insert_label(
        store.label_row(
            row, "correct", agent="-", user_id="ops@acme.com", session_id="-", actor="human:ops"
        ),
        ch=ch,
    )
    kept = {**sample("00000000000000b1"), "source_name": "wiki"}
    await store.insert_samples([kept], ch=ch)
    ids = ["ticket_refs", "other"]
    assert await store.audited_versions(ORG, NS, "tickets", ids, ch=ch) == {("ticket_refs", 2)}

    await retire_sources(ORG, NS, ["tickets"], ch=ch)

    assert await version_counts(*audit, ch=ch) == (0, 0, 0)
    assert await store.audited_versions(ORG, NS, "tickets", ids, ch=ch) == set()
    assert await version_counts(ORG, NS, "wiki", "ticket_refs", 2, ch=ch) == (0, 0, 1)
    rows = {r["sample_id"]: r for r in await store.samples(*audit, ch=ch)}
    assert {s: r["removed"] for s, r in rows.items()} == {
        "00000000000000a1": 1,
        "00000000000000a2": 1,
    }
    assert rows["00000000000000a1"]["user_id"] == "ops@acme.com"
    above = int(rows["00000000000000a1"]["version"])
    await store.insert_samples([sample("00000000000000a1", retired=above)], ch=ch)
    assert await version_counts(*audit, ch=ch) == (0, 0, 1)


async def test_a_stopped_version_leaves_no_sample_or_label(tmp_path: Path) -> None:
    """The versions a profile stops running are retired, their labeller kept for a user
    erasure; the source's other versions and another source's same version stay."""
    ch = item_link_rows.kept(tmp_path)
    audit = (ORG, NS, "tickets", "ticket_refs", 2)
    await store.insert_samples(
        [
            sample("00000000000000a1"),
            sample("00000000000000a2", version=3),
            {**sample("00000000000000b1"), "source_name": "wiki"},
        ],
        ch=ch,
    )
    row = await store.sample(*audit, "00000000000000a1", ch=ch)
    assert row is not None
    await store.insert_label(
        store.label_row(
            row, "correct", agent="-", user_id="ops@acme.com", session_id="-", actor="human:ops"
        ),
        ch=ch,
    )

    await retire_versions(ORG, NS, "tickets", [("ticket_refs", 2), ("other", 2)], ch=ch)

    assert await version_counts(*audit, ch=ch) == (0, 0, 0)
    assert await version_counts(ORG, NS, "tickets", "ticket_refs", 3, ch=ch) == (0, 0, 1)
    assert await version_counts(ORG, NS, "wiki", "ticket_refs", 2, ch=ch) == (0, 0, 1)
    [retired] = await store.samples(*audit, ch=ch)
    assert (retired["removed"], retired["label"], retired["user_id"]) == (
        1,
        "correct",
        "ops@acme.com",
    )


class Consistency:
    """A client that records, for each statement, whether it reads every replica's writes."""

    def __init__(self) -> None:
        self.sequential: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sequential.append(sequential_reads_active())
        return []


async def test_the_audit_table_is_read_on_every_replica_s_writes() -> None:
    """A call sees the samples and labels an earlier one wrote on another replica, and so
    does the serving index read again after a label; the draw's arms over the links wait
    on no replica."""
    reads = Consistency()
    audit = (ORG, NS, "tickets", "ticket_refs", 2)
    await store.samples(*audit, ch=reads)  # type: ignore[arg-type]
    await store.sample(*audit, "0" * 16, ch=reads)  # type: ignore[arg-type]
    await store.counted_samples(*audit, after="", limit=10, ch=reads)  # type: ignore[arg-type]
    await store.org_label_counts(ORG, ch=reads)  # type: ignore[arg-type]
    await store.labelled_orgs(ch=reads)  # type: ignore[arg-type]
    await store.audited_versions(ORG, NS, "tickets", ["ticket_refs"], ch=reads)  # type: ignore[arg-type]
    await store.candidates(ORG, NS, X, [store.Position(OWNERS[0])], [], per=4, ch=reads)  # type: ignore[arg-type]
    assert reads.sequential == [True] * 6 + [False]
