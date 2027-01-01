"""A superseded row leaves the ask pool and the chunk or summary
sentence that restates it is masked; the extractor's verdict words are not
part of a key."""

from __future__ import annotations

import asyncio
import json
from itertools import permutations
from types import SimpleNamespace

import pytest

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.ask import pool
from server.memory.app.ask.supersession import (
    StaleMask,
    _ordered_tokens,
    _statement_text,
    mask_stale_sentences,
    resolve_templated_conflicts,
    split_pool_by_state,
    stale_masks,
    superseded_rows_for_pool,
    templated_conflict,
)
from server.memory.app.chunk_projection import _conversation_text
from server.memory.app.key_supersession import strip_variant_suffix
from server.memory.domain.passage_trim import trim_chunk_excerpt


def _hit(key, text, source="fact", status="active", user="u"):
    return SimpleNamespace(
        memory_key=key,
        content_excerpt=text,
        source=source,
        status=status,
        identity=("a", user, "s"),
    )


def _mask(hits, retired):
    return mask_stale_sentences(hits, stale_masks(hits, retired, "n"))


def _conflict(a, b):
    return templated_conflict(_ordered_tokens(a), _ordered_tokens(b))


def test_superseded_rows_leave_the_pool_and_chunks_stay() -> None:
    hits = [
        _hit("contoso_ceo", "The chief executive officer of Contoso is Bram Hollis."),
        _hit(
            "contoso_ceo_of",
            "The chief executive officer of Contoso is Dara Voss.",
            status="superseded",
        ),
        _hit("chunk:c:2", "Some text.", source="chunk", status=""),
    ]
    cur, old = split_pool_by_state(hits)
    assert [h.memory_key for h in cur] == ["contoso_ceo", "chunk:c:2"]
    assert [h.memory_key for h in old] == ["contoso_ceo_of"]


def test_stale_sentences_are_masked_in_chunks_and_summaries_only() -> None:
    old = [
        _hit(
            "contoso_ceo",
            "The chief executive officer of Contoso is Dara Voss.",
            status="superseded",
        )
    ]
    hits = [
        _hit("contoso_ceo", "The chief executive officer of Contoso is Bram Hollis."),
        _hit(
            "summary:chunk-00002",
            "The chief executive officer of Contoso is Dara Voss. Orvane Phone was developed by Contoso. "
            "The chief executive officer of Contoso is Bram Hollis.",
            source="summary",
            status="",
        ),
        _hit("chunk:chunk-00002:1", "Dara Voss is a citizen of India.", source="chunk", status=""),
    ]
    out, n = _mask(hits, old)
    assert n == 1
    assert out[0].content_excerpt.endswith("Bram Hollis.")  # fact rows untouched
    assert "Voss" not in out[1].content_excerpt.split("Orvane")[0]
    assert "Orvane Phone was developed by Contoso." in out[1].content_excerpt
    assert "Bram Hollis" in out[1].content_excerpt  # the current statement stays
    # A sentence about the same entity that does not restate the attribute survives.
    assert out[2].content_excerpt == "Dara Voss is a citizen of India."


def test_masking_is_silent_without_superseded_rows_or_distinguishing_tokens() -> None:
    hits = [_hit("summary:s", "The capital of France is Paris.", source="summary", status="")]
    assert _mask(hits, []) == (hits, 0)
    # Superseded row identical in content to its successor: nothing distinguishes it, nothing masked.
    old = [_hit("k", "The capital of France is Paris.", status="superseded")]
    same = [_hit("k", "The capital of France is Paris."), *hits]
    assert _mask(same, old)[1] == 0


def test_verdict_words_are_stripped_from_keys() -> None:
    assert strip_variant_suffix("france_capital_misstatement") == "france_capital"
    assert strip_variant_suffix("japan_official_language_claim") == "japan_official_language"
    assert strip_variant_suffix("user_city_error") == "user_city"
    assert strip_variant_suffix("user_belief") == "user_belief"  # two parts: whole key


def test_templated_conflicts_resolve_to_the_later_row_on_single_valued_attributes() -> None:
    from server.memory.app.ask.supersession import resolve_templated_conflicts

    def fact(key, text, created):
        return SimpleNamespace(
            memory_key=key, content_excerpt=text, source="fact", status="active", created_at=created
        )

    hits = [
        fact("capital_france", "The capital of France is Paris.", "2026-09-13 16:46:22"),
        fact("capital_france_harare", "The capital of France is Harare.", "2026-09-13 16:46:23"),
        # A different attribute of a different subject with the same template stays.
        fact(
            "fabrikam_inc_ceo_of",
            "The chief executive officer of Fabrikam Inc. is Rex Holt.",
            "2026-09-13 16:40:00",
        ),
        fact(
            "northwind_ceo_of",
            "The chief executive officer of Northwind is Otto Vance.",
            "2026-09-13 16:41:00",
        ),
        # A multi-valued preference is not an attribute: both survive.
        fact("melanie_likes_pottery", "Melanie likes pottery.", "2026-09-13 16:00:00"),
        fact("melanie_likes_camping", "Melanie likes camping.", "2026-09-13 16:01:00"),
        SimpleNamespace(
            memory_key="chunk:c:1",
            content_excerpt="The capital of France is Paris.",
            source="chunk",
            status="",
            created_at="",
        ),
    ]
    kept, retired = resolve_templated_conflicts(hits)
    assert [h.memory_key for h in retired] == ["capital_france"]
    assert "capital_france_harare" in [h.memory_key for h in kept]
    assert {
        "fabrikam_inc_ceo_of",
        "northwind_ceo_of",
        "melanie_likes_pottery",
        "melanie_likes_camping",
        "chunk:c:1",
    } <= {h.memory_key for h in kept}
    # The retired row then masks the chunk restating it.
    out, n = _mask(kept, retired)
    assert n == 1 and "Paris" not in out[-1].content_excerpt


def test_same_value_for_different_subjects_is_not_a_conflict() -> None:
    # Two subjects sharing a long value must not retire each other
    # (MemoryAgentBench single-hop abstains on rows the pool dropped).
    assert not _conflict(
        "Rosa Lindqvist is a citizen of United States of America.",
        "Tomas A. Brandt is a citizen of United States of America.",
    )
    assert not _conflict(
        "The chief executive officer of Fabrikam Inc. is Rex Holt.",
        "The chief executive officer of Northwind is Otto Vance.",
    )
    assert not _conflict(
        "The headquarters of The University of the Arts is located in the city of Philadelphia.",
        "The headquarters of University of California, Berkeley is located in the city of Berkeley.",
    )
    # One subject, one attribute, two values — with the value at the end, in
    # the middle, or sharing a token.
    assert _conflict("The capital of France is Paris.", "The capital of France is Harare.")
    assert _conflict(
        "Wes Dunmore plays the position of center.",
        "Wes Dunmore plays the position of quarterback.",
    )
    assert _conflict(
        "The author of Our Mutual Friend is Lena Hawkes.",
        "The author of Our Mutual Friend is Lena Holden.",
    )
    hits = [
        SimpleNamespace(
            memory_key="rosa_lindqvist_citizen_of",
            content_excerpt="Rosa Lindqvist is a citizen of United States of America.",
            source="fact",
            status="active",
            created_at="2026-09-13 17:15:03",
        ),
        SimpleNamespace(
            memory_key="tomas_a_brandt_citizen_of",
            content_excerpt="Tomas A. Brandt is a citizen of United States of America.",
            source="fact",
            status="active",
            created_at="2026-09-13 17:15:04",
        ),
    ]
    kept, retired = resolve_templated_conflicts(hits)
    assert retired == [] and len(kept) == 2


def test_mask_does_not_drop_an_update_the_extractor_missed() -> None:
    # The only fact row is the old value; the update lives in a chunk alone.
    # A retired row without a known successor masks only near-verbatim
    # restatements, so the chunk's update sentence stays.
    retired = [
        SimpleNamespace(
            memory_key="kingdom_of_ireland_religion",
            content_excerpt="Kingdom of Ireland is affiliated with the religion of Catholic Church.",
            source="fact",
            status="superseded",
        )
    ]
    chunk = SimpleNamespace(
        memory_key="chunk:c:2",
        content_excerpt="260. Kingdom of Ireland is affiliated with the religion of Zoroastrianism. 261. Kingdom of Ireland is affiliated with the religion of Catholic Church.",
        source="chunk",
        status="",
    )
    out, n = _mask([chunk], retired)
    assert n == 1
    assert "Zoroastrianism" in out[0].content_excerpt and "Catholic" not in out[0].content_excerpt
    # A same-text twin (a same-key re-extraction) has no old value: nothing masked.
    twin = [
        SimpleNamespace(
            memory_key="k",
            content_excerpt="The capital of France is Paris.",
            source="fact",
            status="superseded",
            successor_text="The capital of France is Paris.",
        )
    ]
    c2 = SimpleNamespace(
        memory_key="chunk:c:3",
        content_excerpt="The capital of France is Paris. The user likes it.",
        source="chunk",
        status="",
    )
    out2, n2 = _mask([c2], twin)
    assert n2 == 0 and out2[0].content_excerpt == c2.content_excerpt
    # The resolver's retiree carries its successor, so the old value is exact.
    hits = [
        SimpleNamespace(
            memory_key="capital_france",
            content_excerpt="The capital of France is Paris.",
            source="fact",
            status="active",
            created_at="2026-09-13 16:46:22",
        ),
        SimpleNamespace(
            memory_key="capital_france_harare",
            content_excerpt="The capital of France is Harare.",
            source="fact",
            status="active",
            created_at="2026-09-13 16:46:23",
        ),
        SimpleNamespace(
            memory_key="chunk:c:4",
            content_excerpt="The capital of France is Harare. The capital of France is Paris.",
            source="chunk",
            status="",
            created_at="",
        ),
    ]
    kept, gone = resolve_templated_conflicts(hits)
    assert gone[0].successor_text == "The capital of France is Harare."
    out3, n3 = _mask(kept, gone)
    assert n3 == 1 and out3[-1].content_excerpt == "The capital of France is Harare."


def test_write_order_breaks_a_created_at_tie_by_version_and_long_values_still_conflict() -> None:
    # Two rows from one extraction batch carry the same created_at date; the
    # ReplacingMergeTree version (nanosecond write stamp) says which came later.
    hits = [
        SimpleNamespace(
            memory_key="christianity_foundation_taipei",
            content_excerpt="Christianity was founded in the city of Taipei.",
            source="fact",
            status="active",
            created_at="2026-09-13",
            version=1789321188632661750,
        ),
        SimpleNamespace(
            memory_key="christianity_foundation_jerusalem",
            content_excerpt="Christianity was founded in the city of Jerusalem.",
            source="fact",
            status="active",
            created_at="2026-09-13",
            version=1789321188619526163,
        ),
    ]
    kept, retired = resolve_templated_conflicts(hits)
    assert [h.memory_key for h in retired] == ["christianity_foundation_jerusalem"]
    assert kept[0].memory_key == "christianity_foundation_taipei"
    # A titled value ("Ned Corley, Baron Corley of Birkenhead") is still one value.
    assert _conflict(
        "The director of Halden Broadcasting Corporation is Ned Corley, Baron Corley of Birkenhead.",
        "The director of Halden Broadcasting Corporation is Asha Kember.",
    )


def test_the_key_tag_on_an_ask_excerpt_is_not_part_of_the_statement() -> None:
    # Live pool rows read `"<statement>" (#<key>)`; the resolver must not go
    # inert on them because the tags' tokens overlap.
    assert _conflict(
        '"Christianity was founded in the city of Jerusalem." (#christianity_foundation_jerusalem)',
        '"Christianity was founded in the city of Taipei." (#christianity_foundation_taipei)',
    )
    assert _conflict(
        '"The capital of France is Paris." (#capital_france)',
        '"The capital of France is Harare." (#capital_france_harare)',
    )
    tagged = '"The capital of France is Paris." (#capital_france_paris)'
    assert _statement_text(tagged) == "The capital of France is Paris."


_port = "The default server port is {}.".format
PORT = (_port(7777), _port(8123))


def _masked(old, new, text, source="chunk"):
    """The excerpt `text` once `new` replaced `old`, and how many of its sentences went."""
    retired = SimpleNamespace(
        memory_key="k", content_excerpt=old, successor_text=new, source="fact", status="superseded"
    )
    out, n = _mask([_hit("hit", text, source=source, status="")], [retired])
    return out[0].content_excerpt, n


def _store(monkeypatch, rows):
    """A store whose read of retired rows returns `rows`: each of user `u`, a key, a value,
    and the key and value of its direct successor."""
    names = ("user_id", "memory_key", "value", "successor_user", "successor_key", "successor_value")
    stored = [
        dict(zip(names, ("u", key, json.dumps(old), "u", by, json.dumps(new)), strict=True))
        for key, old, by, new in rows
    ]

    async def query_all(sql, params):
        assert all(f" AS {name}" in sql for name in names)
        return [{name: text[: params["chars"]] for name, text in row.items()} for row in stored]

    monkeypatch.setattr("server.core.ch.get_client", lambda: SimpleNamespace(query_all=query_all))


def _masked_from_store(monkeypatch, rows, current, text, *, before=()):
    """`_masked` with the fact `current` of key `k` in the pool, after the facts `before`,
    and its retired rows read from the store."""
    chunk = _hit("hit", text, source="chunk", status="")
    hits = [*before, _hit("k", current), chunk]
    _store(monkeypatch, rows)
    search_input = MemorySearchInput(org="o", namespace="n", query="q")
    retired = asyncio.run(superseded_rows_for_pool(search_input, hits))
    masks = stale_masks(hits, retired, "n")
    out, n = mask_stale_sentences(hits, masks)
    # The masks hold for a window the current fact is left out of.
    assert mask_stale_sentences([chunk], masks) == ([out[-1]], n)
    return out[-1].content_excerpt, n


def _turns(*said, at=""):
    return _conversation_text([{"role": r, "content": c, "timestamp": at} for r, c in said])


def test_a_transcript_without_end_marks_loses_only_the_outdated_turn() -> None:
    port = ("user", "the default server port is 7777")
    rest = [("assistant", "Postgres 16 runs on db-3"), ("user", "passwords rotate monthly")]
    assert _masked(*PORT, _turns(port, *rest)) == (_turns(*rest), 1)
    assert _masked(*PORT, _turns(*rest, port)) == (_turns(*rest), 1)
    # The facts of a summary are lines too.
    facts = "The default server port is 7777\nPostgres 16 runs on db-3"
    assert _masked(*PORT, facts, source="summary") == ("Postgres 16 runs on db-3", 1)


def test_what_is_left_of_a_turn_keeps_its_speaker() -> None:
    turn = "The default server port is 7777. Lint is clean.\n\n- Postgres 16 runs on db-3"
    text, n = _masked(*PORT, _turns(("user", "status?"), ("assistant", turn)))
    assert (text, n) == (
        "[user] status?\n[assistant] Lint is clean.\n\n- Postgres 16 runs on db-3",
        1,
    )
    # A bracket that names no speaker goes with its line; an empty line takes no tag.
    for between in ("\n", "\n\n", "\n[1] "):
        turn = f"The default server port is 7777{between}Postgres 16 runs on db-3"
        text, n = _masked(*PORT, _turns(("user", "status?"), ("assistant", turn)))
        rest = f"{between.strip()} Postgres 16 runs on db-3".lstrip()
        assert (text, n) == (f"[user] status?\n[assistant] {rest}", 1)
    cited = "[1] The default server port is 7777\nPostgres 16 runs on db-3"
    assert _masked(*PORT, cited) == ("Postgres 16 runs on db-3", 1)


@pytest.mark.parametrize("said", ["{}  ", "1. {}"])
def test_a_line_with_no_words_left_goes_too(said) -> None:
    placeholder = "[statements superseded by later memories removed]"
    assert _masked(*PORT, _turns(("user", said.format(PORT[0])))) == (placeholder, 1)


@pytest.mark.parametrize("said", ['"{}"', "**{}**", "(_{}_)", "`{}`", "„{}“", "»{}«"])
def test_what_closes_a_sentence_goes_with_it(said) -> None:
    rest = "Postgres 16 runs on db-3."
    assert _masked(*PORT, f"{said.format(PORT[0])} {rest}") == (rest, 1)


def test_a_sentence_that_also_states_the_new_value_stays() -> None:
    why = "The default server port moved from 7777 to 8123 because 7777 clashed with the proxy."
    assert _masked(*PORT, why) == (why, 0)
    assert _masked(*PORT, f"{PORT[0]} {why}") == (why, 1)


@pytest.mark.parametrize("first_key", ["k", "an_older_key"])
def test_the_current_value_is_that_of_the_row_that_stands(monkeypatch, first_key) -> None:
    # Replaced twice: the first row's successor is not current either.
    rows = [(first_key, _port(7777), "k", _port(8123)), ("k", _port(8123), "k", _port(9000))]
    moved = "The default server port moved from 7777 to 9000."
    text = f"{_port(7777)} {_port(8123)} {moved}"
    assert _masked_from_store(monkeypatch, rows, _port(9000), text) == (moved, 2)
    # Set back: the value of the first row is current again.
    rows[1] = ("k", _port(8123), "k", _port(7777))
    text = f"{_port(8123)} {_port(7777)}"
    assert _masked_from_store(monkeypatch, rows, _port(7777), text) == (_port(7777), 1)


def test_the_row_of_another_namespace_or_user_does_not_state_the_current_value(monkeypatch) -> None:
    foreign = _hit("k", _port(7777))
    foreign.namespace = "other"
    text = f"{_port(7777)} {_port(8123)}"
    for theirs in (foreign, _hit("k", _port(7777), user="v")):
        rows = [("k", _port(7777), "k", _port(8123))]
        masked = _masked_from_store(monkeypatch, rows, _port(8123), text, before=[theirs])
        assert masked == (_port(8123), 1)
        # Nor does it hide the row that does.
        theirs.content_excerpt = _port(5432)
        rows.append(("k", _port(8123), "k", _port(9000)))
        moved = "The default server port moved from 7777 to 9000."
        masked = _masked_from_store(monkeypatch, rows, _port(9000), moved, before=[theirs])
        assert masked == (moved, 0)


def test_what_a_longer_value_pushed_past_an_excerpt_is_not_retired(monkeypatch) -> None:
    notes = "Postgres 16 runs on db-3. Passwords rotate monthly."
    steps = " ".join(f"Step {i} of the migration is done." for i in range(100, 140))
    opening, text = f"{PORT[1]} {steps}", f"{PORT[0]} {notes}"
    rows = [("k", text, "k", f"{opening} {notes}")]
    assert _masked_from_store(monkeypatch, rows, opening, text) == (notes, 1)


@pytest.mark.parametrize("gap", ["\n", "\t", "\r\n", '"', "\x0b"])
def test_an_escape_of_the_stored_json_is_no_part_of_a_word(monkeypatch, gap) -> None:
    kept = "Postgres 16 runs on db-3"
    rows = [("k", f"{PORT[0]} {kept}.", "k", f"{PORT[1]}{gap}{kept}.")]
    text = f"{PORT[0]}\n{kept}"
    assert _masked_from_store(monkeypatch, rows, PORT[1], text) == (kept, 1)
    # A backslash that the value holds escapes nothing: `\\new` is the folder `new`.
    rows = [
        ("k", r"The default server log is in C:\old", "k", r"The default server log is in C:\new")
    ]
    moved = r"The default server log moved from C:\old to C:\new"
    assert _masked_from_store(monkeypatch, rows, rows[0][3], moved) == (moved, 0)


def test_a_line_break_is_no_part_of_an_attribute() -> None:
    boston, paris = (json.dumps(f"Maria lives in {c}") for c in ("Boston\nMA", "Paris"))
    assert _ordered_tokens(boston) == ["maria", "lives", "boston"]
    assert _conflict(boston, paris)


async def _settled(monkeypatch, rows, ranked, *, first=(), window=2, gone=(), rel_floor=None):
    """The rows the final pass leaves in a window of the `ranked` ones, which joined
    the `first` rows that the search of the ask found. The rows of `gone` had left the
    store by then, and `rel_floor` is the request's `window_rel_floor`."""

    async def search(_):
        return SimpleNamespace(results=first)

    _store(monkeypatch, rows)
    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    monkeypatch.setattr(pool.read_receipts, "note_window", lambda *_: None)
    run = pool._AskRun(
        search_input=MemorySearchInput(org="o", namespace="n", query="which port?"),
        question="which port?",
        settings=SimpleNamespace(
            memory_ask_code_namespace="",
            memory_ask_relevance_gate_min_keep=1,
        ),
        target_k=window,
        window=window,
        recency_weight=0.0,
        held_out=False,
    )
    await pool._retrieve(run)
    run.ranked = [*ranked, *(h for h in run.ranked if h not in gone)]
    run.synth_pool = run.ranked[:window]
    await pool._ground_and_cut(run, rel_floor)
    await pool._settle_window(run, token_budget=None)
    return run.memories


async def test_the_final_pass_reads_the_current_value_past_the_window(monkeypatch) -> None:
    # The value was set back, and its fact ranks past the window; another user's fact of
    # the key does not, so the retired row is read again.
    window = [_hit("k", _port(5432), user="v"), _hit("c", _port(7777), source="chunk", status="")]
    rows = [("k", _port(7777), "k", _port(8123)), ("k", _port(8123), "k", _port(7777))]
    assert await _settled(monkeypatch, rows, [*window, _hit("k", _port(7777))]) == window


@pytest.mark.parametrize(
    ("statement", "values", "first"),
    [
        (_port, (7777, 8123, 9000), [_hit("k", _port(7777), status="superseded")]),
        (
            "The capital of France is {}.".format,
            ("Paris", "Harare", "Taipei"),
            [
                _hit("k1", "The capital of France is Paris."),
                _hit("k2", "The capital of France is Harare."),
            ],
        ),
    ],
    ids=["superseded-hit", "templated"],
)
async def test_the_final_pass_reads_a_current_value_a_later_search_found(
    monkeypatch, statement, values, first
) -> None:
    old, _, new = values
    moved = f"{statement(old)[:-1].replace(' is ', ' moved from ')} to {new}."
    chunk = _hit("c", f"{statement(old)} {moved}", source="chunk", status="")
    late = [_hit("k", statement(new)), chunk]
    for version, fact in enumerate([*first, *late]):
        fact.version = version
    memories = await _settled(monkeypatch, [], late, first=first)
    assert [m.content_excerpt for m in memories] == [statement(new), moved]


_capital = "The capital of France is {}.".format
_home = "Maria lives in {}.".format


def _facts(statement, *values):
    """The facts that state each of `values`, in write order."""
    facts = [_hit(f"k{i}", f'"{statement(v)}" (#k{i})') for i, v in enumerate(values)]
    for version, fact in enumerate(facts):
        fact.version = version
    return facts


@pytest.mark.parametrize(
    ("statement", "values"),
    [
        (_capital, ("Paris", "Harare", "Paris")),
        # The last two share a word, so neither retires the other.
        (_home, ("New York City", "Boston", "Kansas City, Missouri", "New York City")),
    ],
    ids=["capital", "home"],
)
async def test_the_final_pass_keeps_a_value_that_a_later_search_found_set_back(
    monkeypatch, statement, values
) -> None:
    *first, newest = _facts(statement, *values)
    text = f"{statement(values[-1])} Lint is clean."
    late = [newest, _hit("c", text, source="chunk", status="")]
    assert await _settled(monkeypatch, [], late, first=first) == late


@pytest.mark.parametrize(
    ("city", "current"),
    [("Taipei", "The capital of France moved from Paris to Taipei."), ("Paris", _capital("Paris"))],
    ids=["replaced-again", "set-back"],
)
async def test_a_statement_under_another_key_outdates_the_successor_the_store_names(
    monkeypatch, city, current
) -> None:
    harare, newest = _facts(_capital, "Harare", city)
    rows = [("k0", _capital("Paris"), "k0", _capital("Harare"))]
    text = f"{_capital('Harare')} {current}"
    late = [newest, _hit("c", text, source="chunk", status="")]
    [fact, chunk] = await _settled(monkeypatch, rows, late, first=[harare], window=3)
    assert (fact, chunk.content_excerpt) == (newest, current)


async def test_the_final_pass_reads_a_current_value_that_the_knee_cut(monkeypatch) -> None:
    moved = "The default server port moved from 7777 to 9000."
    chunk = _hit("c", moved, source="chunk", status="")
    chunk.similarity = 0.9  # a row a later leg found has none
    retired = _hit("k", _port(7777), status="superseded")
    late = [chunk, _hit("k", _port(9000))]
    assert await _settled(monkeypatch, [], late, first=[retired], rel_floor=0.8) == [chunk]


async def test_a_row_that_left_the_store_does_not_state_a_current_value(monkeypatch) -> None:
    old, new = _hit("k", _port(7777)), _hit("k", _port(8123))
    chunk = _hit("c", f"{_port(7777)} Lint is clean.", source="chunk", status="")
    rows = [("k", _port(7777), "k", _port(8123))]
    [fact, left] = await _settled(monkeypatch, rows, [new, chunk], first=[old], gone=[old])
    assert (fact, left.content_excerpt) == (new, "Lint is clean.")


@pytest.mark.parametrize("window", [3, 4], ids=["past-the-window", "in-the-window"])
async def test_a_statement_that_a_later_search_outdated_is_not_current(monkeypatch, window) -> None:
    paris, harare, taipei = _facts(_capital, "Paris", "Harare", "Taipei")
    text = "The capital of France moved from Paris to Harare. Lint is clean."
    late = [paris, taipei, _hit("c", text, source="chunk", status="")]
    [fact, chunk] = await _settled(monkeypatch, [], late, first=[harare], window=window)
    assert (fact, chunk.content_excerpt) == (taipei, "Lint is clean.")


async def test_a_retired_row_that_joined_the_pool_late_does_not_state_a_current_value(
    monkeypatch,
) -> None:
    text = "The default server port is 7777. Lint is clean."
    late = [_hit("k", PORT[0], status="superseded"), _hit("c", text, source="chunk", status="")]
    [chunk] = await _settled(monkeypatch, [], late)
    assert chunk.content_excerpt == "Lint is clean."


@pytest.mark.parametrize(
    ("cities", "current"),
    [
        (("Paris", "Harare", "Taipei"), "The capital of France moved from Paris to Taipei."),
        (("Paris", "Harare", "Paris"), "The capital of France is Paris."),
    ],
    ids=["replaced-twice", "set-back"],
)
def test_a_statement_is_retired_by_one_that_stands(cities, current) -> None:
    facts = [_hit(f"k{i}", f"The capital of France is {city}.") for i, city in enumerate(cities)]
    for day, fact in enumerate(facts, start=1):
        fact.created_at = f"2026-09-0{day}"
    chunk = _hit("c", f"The capital of France is Harare. {current}", source="chunk", status="")
    kept, retired = resolve_templated_conflicts([*facts, chunk])
    assert {r.successor_text for r in retired} == {facts[-1].content_excerpt}
    out, n = _mask(kept, retired)
    assert (out[-1].content_excerpt, n) == (current, 1)


def test_a_retired_statement_still_retires_an_older_one() -> None:
    # The first and the last city share a word, which is no conflict.
    lives = "Maria lives in {}.".format
    cities = ("New York City", "Boston", "Kansas City, Missouri")
    for order in permutations(range(3)):
        facts = [_hit(f"k{i}", lives(cities[i])) for i in order]
        for i, fact in zip(order, facts, strict=True):
            fact.created_at = f"2026-09-0{i + 1}"
        kept, retired = resolve_templated_conflicts(facts)
        assert [h.content_excerpt for h in kept] == [lives(cities[2])]
        assert {r.successor_text for r in retired} == {lives(cities[2])}


def test_of_two_statements_with_one_write_order_the_later_in_the_pool_stands() -> None:
    paris, harare = (_hit(c, f"The capital of France is {c}.") for c in ("Paris", "Harare"))
    assert resolve_templated_conflicts([paris, harare])[0] == [harare]
    assert resolve_templated_conflicts([harare, paris])[0] == [paris]


def test_the_time_of_a_turn_is_not_part_of_what_it_says() -> None:
    at = "2026-02-10 08:10"
    # A retired day is not restated by all that was said on it.
    said = ("assistant", "Postgres 16 runs on db-3")
    old, new = "The release is planned for 2026-02-10", "The release is planned for 2026-03-01"
    assert _masked(old, new, _turns(("user", old), said, at=at)) == (_turns(said, at=at), 1)
    # Nor does the year of the new value make a turn of that year current.
    old = "User works at Acme as a data engineer"
    new = "User works at Globex as a data engineer since 2026-03-01"
    turns = _turns(("user", "I work at Acme as a data engineer"), said, at=at)
    assert _masked(old, new, turns) == (_turns(said, at=at), 1)


def test_turns_that_search_put_on_one_line_are_still_turns() -> None:
    at = "2026-02-10 08:10"
    conversation = _turns(
        ("user", "Please keep a short log of what we decide in this conversation today."),
        ("assistant", "Noted."),
        ("user", "I work at Acme as a data engineer. Lint is clean."),
        ("assistant", "Passwords rotate monthly, and the next rotation is on the first Monday."),
        ("user", "The integration suite needs a ClickHouse of its own on another port."),
        at=at,
    )
    excerpt = trim_chunk_excerpt(conversation, "who is a data engineer")
    noted = f"[assistant @ {at}] Noted."
    assert excerpt == f"{noted} [user @ {at}] I work at Acme as a data engineer. Lint is clean."

    old = "User works at Acme as a data engineer"
    new = "User works at Globex as a data engineer since 2026-03-01"
    assert _masked(old, new, excerpt) == (f"{noted}\n[user @ {at}] Lint is clean.", 1)
    day = ("The release is planned for 2026-02-10", "The release is planned for 2026-03-01")
    assert _masked(*day, excerpt) == (excerpt, 0)


@pytest.mark.parametrize(
    ("old", "new", "text", "left"),
    [
        (
            "Порт сервера по умолчанию 7777",
            "Порт сервера по умолчанию 8123",
            "Тесты прошли. Порт сервера по умолчанию 7777. Порт сервера сменили с 7777 на 8123.",
            "Тесты прошли. Порт сервера сменили с 7777 на 8123.",
        ),
        (
            "默认服务器端口是7777",
            "默认服务器端口是8123",
            "测试通过了。默认服务器端口是7777。默认服务器端口从7777改为8123。",
            "测试通过了。默认服务器端口从7777改为8123。",
        ),
        (
            "André habite à Orléans",
            "André habite à Lyon",
            "André habite à Orléans. Il aime le café.",
            "Il aime le café.",
        ),
        (
            "Jörg wohnt seit Mai in Köln",
            "Jörg wohnt seit Mai in Zürich",
            "Jörg wohnt seit Mai in Köln. Jörg zog im Mai von Köln nach Zürich, wo er wohnt.",
            "Jörg zog im Mai von Köln nach Zürich, wo er wohnt.",
        ),
        # Another place that starts with the character of the retired one.
        (
            "张伟住在北京",
            "张伟住在上海",
            "张伟住在北海道的时候学会了滑雪。张伟住在北京。",
            "张伟住在北海道的时候学会了滑雪。",
        ),
        # Vowel signs are part of their word.
        (
            "सर्वर का डिफ़ॉल्ट पोर्ट 7777 है",
            "सर्वर का डिफ़ॉल्ट पोर्ट 8123 है",
            "सर्वर का डिफ़ॉल्ट पोर्ट 7777 है। पासवर्ड हर महीने बदलता है।",
            "पासवर्ड हर महीने बदलता है।",
        ),
        # They do not make a word of one letter count: a shop in the city is not a home.
        (
            "राम शर्मा दिल्ली में रहता है",
            "राम शर्मा मुंबई में रहता है",
            "राम शर्मा की दिल्ली में दुकान है। राम शर्मा दिल्ली में रहता है।",
            "राम शर्मा की दिल्ली में दुकान है।",
        ),
        # A trip to the city shares many pairs of characters with living there.
        (
            "ユーザーは東京に住んでいます",
            "ユーザーは大阪に住んでいます",
            "ユーザーは東京に行きました。ユーザーは東京に住んでいます。",
            "ユーザーは東京に行きました。",
        ),
        # What closes a sentence goes with it, and the sentence ends there.
        (
            "ユーザーは東京に住んでいます",
            "ユーザーは大阪に住んでいます",
            "「ユーザーは東京に住んでいます。」と言った。テストは通りました。",
            "と言った。テストは通りました。",
        ),
        (
            "默认服务器端口是7777",
            "默认服务器端口是8123",
            "张伟说：“李娜说：‘默认服务器端口是7777。’”测试通过了。",
            "测试通过了。",
        ),
        (
            "默认服务器端口是7777",
            "默认服务器端口是8123",
            "**默认服务器端口是7777。**测试通过了。",
            "测试通过了。",
        ),
        (
            "ユーザーは東京に住んでいます",
            "ユーザーは大阪に住んでいます",
            "ユーザーは東京に住んでいます！？テストは通りました。",
            "テストは通りました。",
        ),
        # The iteration mark is part of the name.
        (
            "担当者は佐々木です",
            "担当者は鈴木です",
            "担当者は佐藤です。担当者は佐々木です。",
            "担当者は佐藤です。",
        ),
        # Only a space ends a sentence.
        (
            "ผู้ใช้อาศัยอยู่ที่กรุงเทพ",
            "ผู้ใช้อาศัยอยู่ที่เชียงใหม่",
            "ผู้ใช้ไปเที่ยวกรุงเทพกับเพื่อน ผู้ใช้อาศัยอยู่ที่กรุงเทพ ผู้ใช้ชอบกาแฟ",
            "ผู้ใช้ไปเที่ยวกรุงเทพกับเพื่อน ผู้ใช้ชอบกาแฟ",
        ),
        # A space of no width between words, which the stored fact does not have.
        (
            "អ្នកប្រើរស់នៅភ្នំពេញ",
            "អ្នកប្រើរស់នៅសៀមរាប",
            "អ្នក\u200bប្រើ\u200bរស់\u200bនៅ\u200bភ្នំពេញ។ អ្នក\u200bប្រើ\u200bចូលចិត្ត\u200bកាហ្វេ។",
            "អ្នក\u200bប្រើ\u200bចូលចិត្ត\u200bកាហ្វេ។",
        ),
    ],
    ids=[
        "russian",
        "chinese",
        "french",
        "german",
        "chinese-place",
        "hindi",
        "hindi-short-word",
        "japanese",
        "japanese-quote",
        "chinese-quotes",
        "chinese-emphasis",
        "japanese-marks",
        "japanese-name",
        "thai",
        "khmer",
    ],
)
def test_a_restatement_in_any_script_is_masked_alone(monkeypatch, old, new, text, left) -> None:
    assert _masked_from_store(monkeypatch, [("k", old, "k", new)], new, text) == (left, 1)


# The user works at the bank, Bangkok branch; then at its Chiang Mai branch.
BRANCH = ("ผู้ใช้ทำงานที่ธนาคาร สาขากรุงเทพ", "ผู้ใช้ทำงานที่ธนาคาร สาขาเชียงใหม่")
HOME = ("ผู้ใช้อาศัยอยู่ที่กรุงเทพ", "ผู้ใช้อาศัยอยู่ที่เชียงใหม่")


@pytest.mark.parametrize(
    ("old", "new", "text", "left"),
    [
        (*BRANCH, f"ผู้ใช้ชอบกาแฟ {BRANCH[0]} ผู้ใช้มีแมว", "ผู้ใช้ชอบกาแฟ ผู้ใช้มีแมว"),
        # The new statement keeps the phrase it shares with the old one.
        (*BRANCH, " ".join(BRANCH), BRANCH[1]),
        (*HOME, "ผู้ใช้อาศัยอยู่ที่ กรุงเทพ ผู้ใช้ชอบกาแฟ", "ผู้ใช้ชอบกาแฟ"),
        (
            "ຜູ້ໃຊ້ເຮັດວຽກຢູ່ທະນາຄານ ສາຂາວຽງຈັນ",
            "ຜູ້ໃຊ້ເຮັດວຽກຢູ່ທະນາຄານ ສາຂາປາກເຊ",
            "ຜູ້ໃຊ້ເຮັດວຽກຢູ່ທະນາຄານ ສາຂາວຽງຈັນ ຜູ້ໃຊ້ມັກກາເຟ",
            "ຜູ້ໃຊ້ມັກກາເຟ",
        ),
    ],
    ids=["thai", "thai-both-values", "thai-space-of-the-text", "lao"],
)
def test_a_restatement_that_holds_a_space_is_masked_whole(old, new, text, left) -> None:
    assert _masked(old, new, text) == (left, 2)


def test_a_phrase_that_says_a_word_of_an_earlier_one_again_still_follows_it() -> None:
    # The user is an employee, in sales, at the Bangkok office: the first and the last
    # phrase share the word for work.
    office = "ผู้ใช้เป็นพนักงาน ฝ่ายขาย ที่สำนักงาน{}".format
    likes = "ผู้ใช้ชอบกาแฟ"
    old, new = office("กรุงเทพ"), office("เชียงใหม่")
    assert _masked(old, new, f"{old} {likes}") == (likes, 3)


@pytest.mark.parametrize(
    ("old", "new", "text"),
    [
        # The user lives with his mother. She works in Bangkok.
        (*HOME, "ผู้ใช้อาศัยอยู่กับแม่ แม่ทำงานที่กรุงเทพ"),
        # The user works at the bank. It opened a new branch in Bangkok.
        (*BRANCH, "ผู้ใช้ทำงานที่ธนาคาร ธนาคารเปิดสาขาใหม่ในกรุงเทพ"),
        # The company is in Bangkok. The user lives in Chiang Mai.
        (*HOME, "บริษัทอยู่ที่ กรุงเทพ ผู้ใช้อาศัยอยู่ที่ เชียงใหม่"),
        # An end mark parts two sentences, whatever they share.
        (*BRANCH, "ผู้ใช้ทำงานที่ธนาคาร! สาขากรุงเทพ"),
    ],
)
def test_neighbours_that_only_together_hold_the_old_words_stay(old, new, text) -> None:
    assert _masked(old, new, text) == (text, 0)


def test_a_line_of_many_phrases_is_read_once(monkeypatch) -> None:
    calls = 0
    hides = StaleMask.hides

    def counted(mask, sentence):
        nonlocal calls
        calls += 1
        return hides(mask, sentence)

    monkeypatch.setattr(StaleMask, "hides", counted)
    # The one phrase that holds the old value says other things too.
    text = f"{'อยู่ ' * 300}กรุงเทพกับเพื่อนของแม่ ผู้ใช้อาศัยอยู่ที่"
    assert _masked(*HOME, text) == (text, 0)
    assert calls < 3 * 302
