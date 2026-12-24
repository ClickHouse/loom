"""What a request takes as given, and the memories dated after the one that recorded it,
compared in the premise line of memory.ask."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
from server.memory.app.ask import pool as ask_pool
from server.memory.app.ask.completion import _completion_hits
from server.memory.app.ask.identifiers import _injected_hits
from server.memory.app.search_tag_filter import RowTags, stamp_row_tags
from server.memory.domain import ask_timeline
from server.memory.domain import assumption as asm
from server.observability import degradations
from tests.unit.memory_ask_world import ask_memory, make_env

HOME = "Since I work from home on Fridays, can you plan a lunch for that day?"
GIVEN = "I work from home on Fridays"
UNDER_THE_QUESTION = "Memories dated after that one:"
ASSISTANT, OTHER = "speaker:assistant", "about:other"


# ---- the clause --------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "Since last Tuesday's deploy, are the error rates higher?",
        "Since the migration on March 3, which services are still on the old cluster?",
        "Since yesterday's meeting with Dana, what should I prepare?",
        "Since we deployed on Friday, are the error rates higher?",
        "Since we ran the migration on March 3, are the error rates higher?",
        "Since we built the new pipeline, are the deploys faster?",
        "Since we sent the release notes, which issues are still open?",
        "Since I wrote the RFC on Monday, which comments are unanswered?",
        "Since we last spoke, what is new in the tracker?",
        "Since we didn't ship on Friday, what is the plan for today?",
        "Since we cut the release on Friday, what is left to do?",
        "Since I work from home on Fridays, how many lunches have I cooked?",
        "Can you plan a lunch? I work from home on Fridays.",
    ],
)
def test_an_event_a_time_or_a_question_about_the_past_states_no_assumption(question: str) -> None:
    assert asm.stated(question) == ""


@pytest.mark.parametrize(
    ("question", "given"),
    [
        (HOME, GIVEN),
        ("Hi! Given that I'm vegetarian now, what should I cook?", "I'm vegetarian now"),
        (
            "Since we deploy on Fridays, should the freeze start earlier?",
            "we deploy on Fridays",
        ),
        (
            "Since I won't be home on Fridays, can you move the delivery?",
            "I won't be home on Fridays",
        ),
        (
            "Since we have run Postgres for years, which extension should we use?",
            "we have run Postgres for years",
        ),
        (
            "Because the staging cluster is shared, can you list its owners?",
            "the staging cluster is shared",
        ),
    ],
)
def test_a_clause_that_states_what_holds_now_is_found(question: str, given: str) -> None:
    assert asm.stated(question) == given


def test_a_memory_restates_the_clause_by_half_of_its_words_in_one_sentence() -> None:
    given = "the user works from home on Fridays"
    assert asm.words_restated(given, "Tea first. The user works from home on Fridays.") == 3
    assert asm.words_restated(given, "The user bought a home last year") == 0
    assert asm.words_restated(given, "The user likes his home. On Fridays he swims.") == 0


def test_dates_compare_by_the_minute_only_when_both_have_a_time() -> None:
    assert asm.is_later("2024-05-02", "2024-05-01 09:00")
    assert asm.is_later("2024-05-01 10:00", "2024-05-01 09:00")
    assert not asm.is_later("2024-05-01 10:00", "2024-05-01")
    assert not asm.is_later("undated", "2024-05-01") and not asm.is_later("2024-05-01", "undated")
    assert asm.written_before("2024-05-01T08:00:00", "2024-05-01 09:00:00.123")
    assert not asm.written_before("2024-05-01", "2024-05-01 09:00:00")
    assert not asm.written_before("", "2024-05-01 09:00:00")


# ---- the memories under the question -------------------------------------------------


def _row(
    key: str, text: str, day: str, *, tags: tuple[str, ...] = (), **kw: Any
) -> _MemorySearchHit:
    """A fact told on its day in a session named after its key, as a search leg returns it:
    each keeps the row's tags, and only a vector leg (`source` "fact") reads them out."""
    vector = kw.get("source", "fact") == "fact"
    hit = _MemorySearchHit(
        **{
            "memory_key": key,
            "memory_type": "semantic",
            "content_excerpt": text,
            "distance": 0.2,
            "similarity": 0.8,
            "rank_score": 0.8,
            "valid_at": day,
            "created_at": day,
            "agent": "chat",
            "user_id": "dana",
            "session_id": f"s-{key}",
            "speaker": "assistant" if vector and ASSISTANT in tags else "",
            "about_other": vector and OTHER in tags,
            **kw,
        }
    )
    hit._row_identity = (hit.agent, hit.user_id, hit.session_id)
    return stamp_row_tags(hit, tags)


def _stored(row: _MemorySearchHit, written: str = "2024-08-20") -> dict[str, Any]:
    """The stored row of a hit, in a history imported on the day `written`."""
    names = ("agent", "user_id", "session_id", "memory_key", "content_excerpt", "valid_at")
    return {**{name: getattr(row, name) for name in names}, "created_at": written}


def _completed(row: _MemorySearchHit) -> Any:
    """The row as a completion leg brings it: under the day of its write, its tags unread."""
    (hit,) = _completion_hits([_stored(row)], [], "bridge completion")
    assert hit.valid_at == "2024-08-20"
    return hit


def _home(key: str = "home", day: str = "2024-01-10", **kw: Any) -> _MemorySearchHit:
    return _row(key, "The user works from home on Fridays", day, **kw)


def _job(key: str = "job", day: str = "2024-05-02", **kw: Any) -> _MemorySearchHit:
    return _row(key, "The user started a job with office days all week", day, **kw)


class World:
    """memory.ask over `pool`, the rows of the question's own search, and `dated`, those of the
    search over a time window. `searches` holds each search as it was sent, `noted` what the
    reply's `degraded` names and `tag_reads` the keys of each read of tags, which finds those
    of the rows `complete` added."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import server.memory.app.search as search

        self.env = make_env(monkeypatch)
        self.pool: list[Any] = []
        self.dated: list[Any] = []
        self.fails = self.tags_fail = False
        self.searches: list[Any] = []
        self.noted: list[str] = []
        self.completed: list[Any] = []
        self.tag_reads: list[list[str]] = []
        note = degradations.partial

        def keep(provider: str, effect: str, reason: object = "") -> None:
            self.noted.append(effect)
            note(provider, effect, reason)

        monkeypatch.setattr(degradations, "partial", keep)
        monkeypatch.setattr(search, "handle_memory_search", self._search)
        monkeypatch.setattr(ask_pool, "read_row_tags", self._read_tags)

    def complete(self, *rows: _MemorySearchHit) -> None:
        """A completion leg adds `rows` to the pool."""
        self.completed += rows
        self.pool += map(_completed, rows)

    async def _read_tags(self, org: str, namespaces: list[str], keys: list[str]) -> RowTags:
        assert (org, namespaces) == ("o", ["ns"])
        self.tag_reads.append(sorted(keys))
        if self.tags_fail:
            raise RuntimeError("no reply")
        return {
            ("ns", row.memory_key): {row._row_identity: row._row_tags}
            for row in self.completed
            if row.memory_key in keys
        }

    async def _search(self, search_input: Any) -> MemorySearchOutput:
        self.searches.append(search_input)
        if search_input.since and self.fails:
            raise RuntimeError("no reply")
        rows = self.dated if search_input.since else self.pool
        return MemorySearchOutput(results=list(rows), embedding_model="fake-embed")

    async def ask(self, query: str = HOME, **body: Any) -> Any:
        body = {"depth": "excerpt", "observation_date": "2024-06-01", "user_id": "dana", **body}
        return await ask_memory(query=query, **body)

    @property
    def prompt(self) -> str:
        return self.env.llm.synth_calls()[-1][1]

    def later(self) -> list[str]:
        """The keys printed under the question by the last call, in order."""
        _, found, rest = self.prompt.partition(UNDER_THE_QUESTION)
        block = rest.partition("Stored memories:")[0]
        return re.findall(r"^\[[\d :-]+\] \[(\w+)\]", block, re.M) if found else []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


@pytest.mark.asyncio
async def test_the_later_memories_go_under_the_question_and_only_there(world: World) -> None:
    tea = _row("tea", "The user drinks tea", "2024-02-01")
    world.pool, world.dated = [_home(), tea], [_job()]
    out = await world.ask()
    assert world.later() == ["tea", "job"]
    assert f'"{GIVEN}"' in world.prompt and "[home], dated 2024-01-10" in world.prompt
    assert [world.prompt.count(row.content_excerpt) for row in (_home(), tea, _job())] == [1] * 3
    assert out.synth_calls == 1


@pytest.mark.asyncio
async def test_the_search_reads_only_memories_dated_after_the_assumption(world: World) -> None:
    world.pool = [_home(day="2024-01-10 09:30")]
    await world.ask()
    first, second = world.searches
    changed = {
        "query": GIVEN,
        "top_k": asm.LATER_READ,
        "since": datetime(2024, 1, 10, 9, 31, tzinfo=UTC),
        "until": datetime(2024, 6, 1, 23, 59, 59, tzinfo=UTC),
        "retrieval_budget": "fast",
        "rerank": "none",
        "recent_first": 0,
        "anchor_first": 0,
    }
    assert second.model_dump() == {**first.model_dump(), **changed}
    world.pool = [_home()]
    await world.ask()
    assert world.searches[-1].since == datetime(2024, 1, 11, tzinfo=UTC)


@pytest.mark.asyncio
async def test_a_request_without_a_date_is_of_today(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Now(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2024, 6, 1, 15, 30, tzinfo=tz)

    monkeypatch.setattr(ask_timeline, "datetime", Now)
    ahead = _row("ahead", "The user works in the office on Fridays from July", "2024-07-01")
    world.pool, world.dated = [_home(), ahead], [_job("today", "2024-06-01")]
    await world.ask(observation_date="")
    assert world.later() == ["today"]
    assert world.searches[-1].until == datetime(2024, 6, 1, 23, 59, 59, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "body"),
    [
        ("Can you plan a lunch for Friday?", {}),
        ("Since we deployed on Friday, are the error rates higher?", {}),
        (HOME, {"presupposition_rule": False}),
        ("Since I work from home on Fridays, which lunch is best?\n(a) soup\n(b) salad", {}),
    ],
)
async def test_a_request_with_nothing_to_compare_sends_one_search_and_its_own_prompt(
    world: World, query: str, body: dict[str, Any]
) -> None:
    world.pool, world.dated = [_home()], [_job()]
    await world.ask(query, **body)
    assert len(world.searches) == 1
    assert UNDER_THE_QUESTION not in world.prompt and "outdated" not in str(world.env.llm.calls)


@pytest.mark.asyncio
async def test_a_request_whose_words_no_memory_restates_is_not_compared(world: World) -> None:
    world.pool = [_row("house", "The user bought a home last year", "2024-01-10"), _job()]
    await world.ask()
    assert len(world.searches) == 1 and world.later() == []


@pytest.mark.asyncio
async def test_the_recording_memory_is_the_latest_that_restates_the_most(world: World) -> None:
    half = _row("half", "The user has lunch at home on Fridays", "2024-04-01")
    world.pool = [_home("told"), half, _home("again", "2024-03-01"), _job()]
    await world.ask()
    assert "[again], dated 2024-03-01" in world.prompt
    assert world.later() == ["half", "job"]


@pytest.mark.asyncio
async def test_the_recording_memory_is_in_the_prompt_from_any_rank(world: World) -> None:
    better = [
        _row(f"tea{n}", f"The user drinks tea number {n}", "2023-02-01", rank_score=0.9)
        for n in range(20)
    ]
    world.pool, world.dated = [*better, _home()], [_job()]
    await world.ask()
    # The window ends before the last of them, so it ended before the recording memory.
    assert better[-1].content_excerpt not in world.prompt
    stored = world.prompt.partition("Stored memories:")[2]
    assert world.later() == ["job"] and _home().content_excerpt in stored


@pytest.mark.asyncio
@pytest.mark.parametrize("told", ["fact", "summary"])
async def test_a_recording_memory_whose_words_left_the_prompt_is_not_named(
    world: World, told: str
) -> None:
    # The later memory is another value of the same attribute, so it retires the fact, and
    # the sentence of a digest that restates the fact.
    france = _row("france", "Dana is a citizen of France", "2024-01-10")
    digest = _row(
        "digest", "Dana is a citizen of France. Dana drinks tea.", "2024-01-12", source="summary"
    )
    spain = _row("spain", "Dana is a citizen of Spain", "2024-05-02")
    world.pool = [france, digest] if told == "summary" else [france]
    world.dated = [spain]
    await world.ask("Since Dana is a citizen of France, can you list the visa rules?")
    assert len(world.searches) == 2 and world.later() == []
    assert spain.content_excerpt in world.prompt and "takes this as given" not in world.prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("cited", ["[soup] ", "[soup] [job] "])
async def test_the_change_opens_an_answer_written_with_a_worksheet(
    world: World, cited: str
) -> None:
    changed = "On 2024-05-02 you started a job with office days all week [job]."
    items = "".join(f"- {key} is what the memory says\n" for key in cited.split())
    world.env.llm._text = (
        f"Premise: {GIVEN} — outdated — {changed}\n\n"
        f"ITEMS:\n{items}TALLY:\nwarm 1\nANSWER: A warm one [soup]"
    )
    soup = _row("soup", "The user likes soup", "2024-02-01")
    world.pool, world.dated = [_home(), soup], [_job()]
    out = await world.ask("Since I work from home on Fridays, what kind of lunch should I plan?")
    assert out.answer == f"{changed}\n\nA warm one [soup]" + cited.removeprefix("[soup]").rstrip()
    assert (out.premise_verdict, out.premise_conflict) == ("outdated", "job")


@pytest.mark.asyncio
async def test_a_memory_told_before_the_assumption_was_confirmed_is_no_later_one(
    world: World,
) -> None:
    # Dated after the home in Berlin, but told two years before it.
    berlin = _row("berlin", "The user lives in Berlin", "2019-01-01", created_at="2025-02-01")
    lisbon = _row("lisbon", "The user is in Lisbon", "2023-11-01", created_at="2023-11-01")
    porto = _row("porto", "The user moved to Porto", "2025-04-01")
    world.pool, world.dated = [berlin], [lisbon, porto]
    await world.ask(
        "Since I live in Berlin, can you plan a day out?", observation_date="2025-06-01"
    )
    assert world.later() == ["porto"]


@pytest.mark.asyncio
async def test_only_memories_that_can_change_the_assumption_are_listed(world: World) -> None:
    dropped = [
        _job("said", tags=(ASSISTANT,)),
        _job("assistant_plan"),
        _job("early", "2024-01-09"),
        _job("same_day", "2024-01-10"),
        _job("ahead", "2024-07-01"),
        _job("no_date", "", created_at=""),
        _job("one_talk", session_id="s-home"),
        _job("friend", tags=(OTHER,)),
        _job("colleague", user_id="priya"),
        _job("elsewhere", namespace="other"),
        _job("code_pr", source="code_index"),
        _job("definition/office", memory_type="definition"),
        _job("rumour", source_class="external"),
    ]
    world.pool, world.dated = [_home()], [*dropped, _job()]
    await world.ask()
    assert world.later() == ["job"]


@pytest.mark.asyncio
async def test_the_change_is_found_behind_eight_statements_of_the_assistant(world: World) -> None:
    said = [_job(f"assistant_{n}", f"2024-05-{n + 10}") for n in range(asm.MAX_LATER)]
    world.pool, world.dated = [_home()], [*said, _job()]
    await world.ask()
    assert world.later() == ["job"]


@pytest.mark.asyncio
async def test_the_search_and_the_pool_share_the_eight_places(world: World) -> None:
    # Of rows that match alike, the pool ranks the newest first.
    pooled = [_job(f"pooled{n}", f"2024-03-0{n + 1}") for n in range(8)]
    found = [_job(f"found{n}", f"2024-04-0{n + 1}") for n in range(8)]
    world.pool, world.dated = [_home(), *pooled], found
    await world.ask()
    best = [f"pooled{n}" for n in range(4, 8)] + [f"found{n}" for n in range(4)]
    assert world.later() == best and len(best) == asm.MAX_LATER


@pytest.mark.asyncio
async def test_a_failed_search_still_compares_the_rows_of_the_pool(world: World) -> None:
    world.pool, world.fails = [_home(), _job()], True
    await world.ask()
    assert world.later() == ["job"] and "assumption_search_dropped" in world.noted


@pytest.mark.asyncio
async def test_a_request_without_a_user_reads_one_persons_memories(world: World) -> None:
    office = _job("office", user_id="priya")
    world.pool, world.dated = [_home()], [office, _job()]
    await world.ask(user_id="-")
    assert world.later() == ["job"]
    await world.ask(HOME.replace("I work", "i work"), user_id="-")
    assert world.later() == ["job"]
    # Two users' memories restate it, so nothing says whose the asker's is.
    world.pool = [_home(), _home("home2", user_id="priya")]
    await world.ask(user_id="-")
    assert world.later() == []
    # A team's fact has many writers.
    world.pool = [
        _row("deploys", "We deploy on Fridays at noon", "2024-01-10"),
        _row("also", "We deploy on Fridays", "2024-01-11", user_id="priya"),
    ]
    world.dated = [_row("freeze", "Releases are frozen until June", "2024-05-02", user_id="priya")]
    await world.ask("Since we deploy on Fridays, can you plan the week?", user_id="-")
    assert world.later() == ["freeze"]


@pytest.mark.asyncio
async def test_one_key_with_an_old_and_a_new_row_is_split_between_the_two_places(
    world: World,
) -> None:
    old, new = _home("friday"), _job("friday", session_id="s-new")
    world.pool, world.dated = [old, _row("tea", "The user drinks tea", "2023-02-01")], [new]
    await world.ask()
    head, _, rest = world.prompt.partition("Stored memories:")
    assert new.content_excerpt in head and new.content_excerpt not in rest
    assert old.content_excerpt in rest and old.content_excerpt not in head


@pytest.mark.asyncio
async def test_a_row_of_the_pool_and_its_hit_of_the_search_are_one(world: World) -> None:
    world.pool, world.dated = [_home(), _job()], [_job(namespace="ns")]
    await world.ask()
    assert world.later() == ["job"] and world.prompt.count(_job().content_excerpt) == 1


@pytest.mark.asyncio
async def test_a_key_or_entity_match_records_an_assumption_and_ends_one(world: World) -> None:
    office = _job("office", "2024-05-01", source="anchor")
    said = _job("said", source="anchor", tags=(ASSISTANT,))
    friend = _job("friend", source="anchor", tags=(OTHER,))
    # This leg gives the epoch for a memory without a date, so its write dates it.
    undated = {"valid_at": "1970-01-01 00:00:00", "created_at": "2024-01-10 08:00:00"}
    world.pool = [_home(source="anchor", **undated), office, said, friend]
    world.dated = [_job(source="anchor")]
    await world.ask()
    assert "[home], dated 2024-01-10" in world.prompt and world.tag_reads == []
    assert world.later() == ["office", "job"]
    # Another user's match restates it too, so nothing says whose the asker's is.
    world.pool.append(_home("home2", source="anchor", user_id="priya"))
    await world.ask(user_id="-")
    assert world.later() == []


@pytest.mark.asyncio
async def test_a_row_only_a_completion_leg_brought_is_judged_by_its_own_day_and_tags(
    world: World,
) -> None:
    said, friend = _job("said", tags=(ASSISTANT,)), _job("friend", tags=(OTHER,))
    planned = _home("planned", "2024-03-01", tags=(ASSISTANT,))
    world.complete(_home(), planned, said, friend, _job())
    await world.ask()
    assert world.later() == ["job"]
    assert "[home], dated 2024-01-10" in world.prompt and "[2024-05-02] [job]" in world.prompt
    assert world.tag_reads == [["friend", "home", "job", "planned", "said"]]


@pytest.mark.asyncio
async def test_a_memory_about_a_friend_does_not_record_what_the_asker_does(world: World) -> None:
    friend = _home("friend", "2024-03-01", tags=(OTHER,))
    world.pool, world.dated = [_home(), friend], [_job(day="2024-02-01")]
    await world.ask()
    assert "[home], dated 2024-01-10" in world.prompt and world.later() == ["job"]
    world.pool, world.dated = [friend], [_job()]
    await world.ask()
    assert world.later() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("whose", ["my", "the user's"])
async def test_a_memory_about_another_person_records_a_clause_about_them(
    world: World, whose: str
) -> None:
    wife = _row("wife", "The user's wife is at home on Fridays", "2024-01-10", tags=(OTHER,))
    world.complete(wife, _job(tags=(OTHER,)))
    await world.ask(f"Since {whose} wife is at home on Fridays, can you plan a lunch for that day?")
    assert "[wife], dated 2024-01-10" in world.prompt and world.later() == ["job"]
    assert world.prompt.count("(about someone other than the user)") == 2


@pytest.mark.asyncio
async def test_nothing_is_compared_when_the_tags_could_not_be_read(world: World) -> None:
    # One row without tags holds the last time the home was told, the other a second user's.
    world.pool, world.dated, world.tags_fail = [_home()], [_job(day="2024-02-01")], True
    world.complete(_home("again", "2024-03-01"))
    await world.ask()
    assert world.later() == [] and "assumption_rows_dropped" in world.noted
    world.pool = [_home()]
    world.complete(_home("home2", user_id="priya"))
    await world.ask(user_id="-")
    assert world.later() == [] and world.noted.count("assumption_rows_dropped") == 2


@pytest.mark.asyncio
async def test_a_row_that_two_legs_brought_is_printed_as_the_search_read_it(world: World) -> None:
    # The search gives the time of the write, by which the job was told before the home.
    home = _home(created_at="2024-08-20 09:00:00")
    job = _job(created_at="2024-08-20 08:00:00")
    world.pool = [home]
    world.complete(job)
    await world.ask()
    assert world.later() == ["job"]
    world.dated = [job]
    await world.ask()
    assert world.later() == []


@pytest.mark.asyncio
async def test_the_day_of_an_import_makes_no_older_memory_a_later_one(world: World) -> None:
    turn = {
        "memory_key": "chunk:s-old:0",
        "content_excerpt": "I start at desk 4711 every day",
        "created_at": "2024-08-20",
        "valid_at": "2024-08-20",
    }
    world.pool = [_home(created_at="2024-08-20"), *_injected_hits([turn], [])]
    world.complete(_job("before", "2023-05-02"))
    await world.ask(observation_date="")
    assert len(world.searches) == 2 and UNDER_THE_QUESTION not in world.prompt


@pytest.mark.asyncio
async def test_the_change_and_a_whole_sentence_of_the_answer_share_the_asked_length(
    world: World,
) -> None:
    changed = "On 2024-05-02 you started a job with office days all week [job]."
    plan = "Pack a lunch for the office. " * 10
    world.env.llm._text = f"Premise: {GIVEN} — outdated — {changed}\n\n{plan}"
    world.pool, world.dated = [_home()], [_job()]
    out = await world.ask(max_answer_chars=200)
    assert out.answer == f"{changed}\n\n" + " ".join(["Pack a lunch for the office."] * 4)
    system, _ = world.env.llm.synth_calls()[-1]
    assert "counts toward the 200 characters" in system
    await world.ask()
    assert "counts toward" not in world.env.llm.synth_calls()[-1][0]


@pytest.mark.asyncio
async def test_the_log_names_the_rows_the_window_kept_and_never_the_clause(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    long = "The user started a job with office days all week. " + "The desk is by the door. " * 60
    trimmed = _row("trimmed", long, "2024-05-02")
    world.pool = [_home(), _row("tea", "The user drinks tea", "2024-02-01")]
    world.dated = [trimmed]
    with caplog.at_level(logging.INFO, logger="server.memory.app.ask.reader"):
        await world.ask(token_budget=256)
    (line,) = [r.getMessage() for r in caplog.records if asm.LATER_ROWS in r.getMessage()]
    assert world.later() == ["tea"]
    assert line == f"{asm.LATER_ROWS} s-tea:tea" and "Fridays" not in caplog.text
