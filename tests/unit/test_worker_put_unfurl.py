"""A source worker's put_batch over a source with an unfurl option: the entries to write
quote the pages their links point to, less each page the keep-out entries the batch read
hold for its entry, those that quote one are screened again with the source's `refuse`
masking, an entry whose fetches would end past the batch's deadline answers
not_attempted with every later one, a failure ends the batch at its entry, and the
entries after either stop fetching. The turn, the fetches, the screen and the keep-out
are fakes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import LoomServerError, SecretRefusedError
from server.core.label_scope import LabelScope
from server.knowledge.app import ingest_lane, screening
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import unfurl as unfurl_app
from server.knowledge.domain import hidden_text, screen
from server.knowledge.domain.source_controls import Controls
from server.knowledge.domain.unfurl import UnfurlConfig, append

AT = datetime(2026, 1, 14, 9, 30, tzinfo=UTC)
SECRET = "AKIA" + "Q7" * 8
CFG = UnfurlConfig(hosts=frozenset({"docs.example.com"}), per_item=3, timeout_s=5, max_chars=99)
SRC = SimpleNamespace(org="acme", namespace="docs", name="wiki", source_id="s-1")


class _Lane:
    def __init__(self) -> None:
        self.turn = SimpleNamespace(src=SRC)
        self.failed: list[tuple[int, BaseException]] = []
        self.deferred: list[int] = []
        self.results: dict[int, Any] = {}
        self.admitted: list[str] = []

    def fail(self, i: int, failure: BaseException) -> None:
        self.failed.append((i, failure))

    def defer(self, i: int) -> None:
        self.deferred.append(i)

    def unfurl_deadline(self) -> float:
        return float(unfurl_app.BATCH_UNFURL_S)


def _screened(text: str) -> screening.Screened:
    return screening.Screened(
        content=text,
        title="Page",
        description="",
        edits=screen.Edits(),
        spans=(),
        held=(),
        held_places=(),
        sealed=(),
        masked=0,
        tag_runs=0,
        drop_original=False,
    )


def _entry(i: int, text: str, hidden: Any = None) -> ingest_lane._ToWrite:
    p = SimpleNamespace(
        place=i,
        uri=f"wiki/{i}",
        address=f"s-1/{i}",
        text=text,
        upload=SimpleNamespace(title="Page"),
        hidden=hidden,
    )
    return ingest_lane._ToWrite(p, _screened(text), SimpleNamespace())  # type: ignore[arg-type]


@pytest.fixture
def batch(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The turn's controls (`cfg`) and secret policy (`policy`), each entry's fetch outcome
    by its text (`outcomes`: 'quote', 'skip', 'defer', 'hang', whose cancel is recorded in
    `cancelled`, or an exception), the page a quote holds (`page`), the texts the screen
    was sent with its policies (`screen_error`: an exception it raises instead; `masks`:
    the values it masks besides the secret), and the keep-out entries the batch read
    (`keep_out`), whose reads of pages are recorded (`held_reads`): they hold a page that
    writes `ana@acme.com` for an address of `erased`."""
    state: dict[str, Any] = {
        "cfg": CFG,
        "policy": screening.ScreenPolicy("redact"),
        "outcomes": {},
        "page": "quoted",
        "screened": [],
        "policies": [],
        "held_reads": [],
        "erased": set(),
        "skips": [],
        "screen_error": None,
        "masks": (),
        "cancelled": [],
    }

    async def controls(_turn: Any) -> turns.TurnControls:
        if isinstance(state["cfg"], Exception):
            raise state["cfg"]
        return turns.TurnControls(Controls(SRC.source_id), state["policy"], state["cfg"])

    async def policy(_turn: Any) -> Any:
        return state["policy"]

    async def apply(cfg: Any, text: str, **kw: Any) -> unfurl_app.Unfurled:
        assert kw["deadline"] is not None and kw["item_sha256"]
        state["skips"].append(list(kw["skip"]))
        outcome = state["outcomes"].get(text, "skip")
        if outcome == "defer":
            raise unfurl_app.UnfurlDeferred()
        if outcome == "hang":
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                state["cancelled"].append(text)
                raise
        if isinstance(outcome, Exception):
            raise outcome
        fetched = [("https://docs.example.com/p", AT, state["page"])] if outcome == "quote" else []
        if fetched and (await kw["held"]([state["page"]]))[0]:
            fetched = []
        skipped = {} if fetched else {"failed": 1}
        content, sections = append(text, fetched, item_sha256=kw["item_sha256"], skipped=skipped)
        return unfurl_app.Unfurled(content, sections, {"fetched": len(fetched)})

    async def screen_each(
        _org: str,
        _ns: str,
        texts: list[tuple[str, str, str, str]],
        pol: screening.ScreenPolicy,
        scope: LabelScope | None = None,
        *,
        stop: bool = True,
    ) -> list[screening.Screened | SecretRefusedError]:
        if state["screen_error"] is not None:
            raise state["screen_error"]
        state["screened"].append([content for _, content, _, _ in texts])
        state["policies"].append(pol.policy)
        for k, (_, content, _, _) in enumerate(texts):
            if SECRET in content and pol.policy == "refuse":
                return [
                    *(_screened(c) for _, c, _, _ in texts[:k]),
                    SecretRefusedError(kinds=["api_key"]),
                ]
        masked: list[screening.Screened | SecretRefusedError] = []
        for _, c, _, _ in texts:
            for value in (SECRET, *state["masks"]):
                c = c.replace(value, "[masked]")
            masked.append(_screened(c))
        return masked

    class Erased:
        async def held_pages(self, address: str, texts: Sequence[str]) -> list[bool]:
            state["held_reads"].append((address, list(texts)))
            return [address in state["erased"] and "ana@acme.com" in t for t in texts]

    state["keep_out"] = Erased()
    monkeypatch.setattr(turns, "turn_controls", controls)
    monkeypatch.setattr(turns, "screen_policy", policy)
    monkeypatch.setattr(unfurl_app, "apply", apply)
    monkeypatch.setattr(screening, "screen_each", screen_each)
    return state


def _run(
    batch: dict[str, Any], lane: _Lane, entries: list[ingest_lane._ToWrite]
) -> list[ingest_lane._ToWrite]:
    return asyncio.run(
        ingest_lane._unfurled(lane, entries, batch["keep_out"])  # type: ignore[arg-type]
    )


def test_a_source_with_no_option_writes_its_entries_as_they_are(batch: dict[str, Any]) -> None:
    batch["cfg"] = None
    entries = [_entry(0, "a"), _entry(1, "b")]
    assert _run(batch, _Lane(), entries) == entries
    assert batch["screened"] == [] and batch["held_reads"] == []


def test_an_entry_that_quotes_a_page_is_screened_again_with_it(batch: dict[str, Any]) -> None:
    batch["outcomes"] = {"quotes": "quote"}
    out = _run(batch, _Lane(), [_entry(0, "quotes"), _entry(1, "plain")])
    quoting, plain = out
    assert quoting.stored is not None and quoting.screen is quoting.stored
    assert quoting.screen.content.startswith("quotes\n\n> Unfurled from https://docs.example.com/p")
    assert quoting.unfurled is not None and len(quoting.unfurled.sections) == 1
    assert batch["screened"] == [[quoting.screen.content]]  # the entry that quotes alone
    # An entry with nothing quoted keeps its screen, and its skips are recorded.
    assert plain.stored is None and plain.screen is plain.seen
    assert plain.unfurled is not None and dict(plain.unfurled.skipped) == {"failed": 1}


def test_an_entry_past_the_deadline_answers_not_attempted_with_every_later_one(
    batch: dict[str, Any],
) -> None:
    batch["outcomes"] = {"late": "defer"}
    lane = _Lane()
    out = _run(batch, lane, [_entry(0, "a"), _entry(1, "late"), _entry(2, "c")])
    assert [w.p.place for w in out] == [0]
    assert lane.deferred == [1] and lane.failed == []


def test_unreadable_controls_end_the_batch_at_its_first_entry_to_write(
    batch: dict[str, Any],
) -> None:
    batch["cfg"] = LoomServerError("controls unreadable")
    lane = _Lane()
    assert _run(batch, lane, [_entry(3, "a"), _entry(4, "b")]) == []
    assert [i for i, _ in lane.failed] == [3]


def test_a_fetch_that_fails_ends_the_batch_at_its_entry(batch: dict[str, Any]) -> None:
    batch["outcomes"] = {"b": RuntimeError("broken")}
    lane = _Lane()
    out = _run(batch, lane, [_entry(0, "a"), _entry(1, "b"), _entry(2, "c")])
    assert [w.p.place for w in out] == [0]
    assert [i for i, _ in lane.failed] == [1]


@pytest.mark.parametrize("cut", ["defer", RuntimeError("broken")], ids=["deferred", "failed"])
def test_the_entries_after_the_batch_is_cut_stop_fetching(
    batch: dict[str, Any], cut: object
) -> None:
    """Fails when the unfurls of the entries after the first that defers or fails run on,
    loading the hosts for writes the lane drops."""
    batch["outcomes"] = {"b": cut, "c": "hang"}
    lane = _Lane()
    out = _run(batch, lane, [_entry(0, "a"), _entry(1, "b"), _entry(2, "c")])
    assert [w.p.place for w in out] == [0]
    assert batch["cancelled"] == ["c"]


def test_a_secret_in_a_quoted_page_is_masked_where_the_policy_refuses(
    batch: dict[str, Any],
) -> None:
    """Fails when a value in a page an entry quotes refuses the entry under a refuse
    policy, or when the second screen runs under the policy as it stands: the entry's own
    text passed it, and the page's value is masked."""
    batch["policy"] = screening.ScreenPolicy("refuse")
    batch["outcomes"] = {"a": "quote", "b": "quote"}
    batch["page"] = f"deploy with {SECRET}"
    lane = _Lane()
    out = _run(batch, lane, [_entry(0, "a"), _entry(1, "b"), _entry(2, "c")])
    assert [w.p.place for w in out] == [0, 1, 2] and lane.failed == []
    assert batch["policies"] == ["redact"]
    for w in out[:2]:
        assert w.stored is not None and SECRET not in w.screen.content


def test_a_page_the_keep_out_holds_is_left_out_of_its_entry_alone(
    batch: dict[str, Any],
) -> None:
    """Fails when the keep-out reads an entry's own text alone and quotes a page that
    writes an erased person's form at an address the erasure erased whole, when such a
    page keeps its entry out: the entry is written without the page, and another entry
    quoting it is not touched."""
    batch["outcomes"] = {"names": "quote", "clean": "quote"}
    batch["page"] = "Questions go to ana@acme.com"
    batch["erased"] = {"s-1/1"}
    lane = _Lane()
    out = _run(batch, lane, [_entry(0, "plain"), _entry(1, "names"), _entry(2, "clean")])
    assert [w.p.place for w in out] == [0, 1, 2] and lane.results == {} and lane.admitted == []
    names, clean = out[1:]
    assert names.stored is None and names.screen is names.seen
    assert names.unfurled is not None and names.unfurled.sections == ()
    assert dict(names.unfurled.skipped) == {"failed": 1}
    assert clean.stored is not None
    assert clean.screen.content.endswith("> Questions go to ana@acme.com")


def test_the_keep_out_reads_a_page_as_fetched(batch: dict[str, Any]) -> None:
    """Fails when the keep-out reads an entry's pages as the screen would mask them: a
    person's form the screen masks in a page still leaves the page out, as on a sync
    turn."""
    batch["outcomes"] = {"names": "quote"}
    batch["page"] = "Questions go to ana@acme.com"
    batch["masks"] = ("ana@acme.com",)
    batch["erased"] = {"s-1/0"}
    (w,) = _run(batch, _Lane(), [_entry(0, "names")])
    assert w.stored is None and w.screen.content == "names"
    assert batch["held_reads"] == [("s-1/0", ["Questions go to ana@acme.com"])]
    assert batch["screened"] == []


def test_a_failed_screen_ends_the_batch_at_its_first_entry_that_quotes(
    batch: dict[str, Any],
) -> None:
    """Fails when a failure that leaves the claim held drops the entries before the first
    that quotes a page, or writes that one or a later one."""
    batch["outcomes"] = {"b": "quote"}
    batch["screen_error"] = LoomServerError("screen failed")
    lane = _Lane()
    out = _run(batch, lane, [_entry(0, "a"), _entry(1, "b"), _entry(2, "c")])
    assert [w.p.place for w in out] == [0]
    assert [i for i, _ in lane.failed] == [1]


def test_the_passages_an_extraction_hid_are_left_to_the_unfurl(batch: dict[str, Any]) -> None:
    """Fails when the links in a passage a document hid are read for an entry."""
    span = hidden_text.HiddenSpan("sha", "display_none", "p", 4, 9)
    _run(batch, _Lane(), [_entry(0, "a", hidden_text.HiddenMarks((span,), True)), _entry(1, "b")])
    assert batch["skips"] == [[(4, 9)], []]
