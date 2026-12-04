"""When a session of tool calls is distilled, its hint note is written next to
the facts — bounded, fail-open, from the observations' own content — and no
transition event or procedure is."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import trajectory_notes as tn


def _row(key: str, kind: str, tool: str, narrative: str, *, error: str = "", paths=(), t=0):
    return SimpleNamespace(
        memory_key=key,
        value={
            "kind": kind,
            "tool_name": tool,
            "narrative": narrative,
            "file_paths": list(paths),
            **({"error": error} if error else {}),
        },
        created_at=datetime(2026, 9, 12, 10, 0, t),
        valid_at=datetime(2026, 9, 12),
    )


ROWS = [
    _row(
        "o1",
        "file_read",
        "Read",
        "[file_read] tool=Read\ninput: server/main.py\noutput: def app(): ...",
        paths=("server/main.py",),
        t=0,
    ),
    _row(
        "o2",
        "file_edit",
        "Edit",
        "[file_edit] tool=Edit\ninput: server/main.py old=a new=b\noutput: ok",
        paths=("server/main.py",),
        t=1,
    ),
    _row(
        "o3",
        "error",
        "Bash",
        "[error] tool=Bash\ninput: pytest -q\nerror: 2 failed",
        error="2 failed",
        t=2,
    ),
    _row(
        "o4",
        "command_run",
        "Bash",
        "[command_run] tool=Bash\ninput: pytest -q\noutput: 12 passed",
        t=3,
    ),
    _row("o5", "file_read", "Read", "[file_read] tool=Read", t=4),  # tool name only: trivial
]


def test_observation_from_row_reads_the_structured_value_and_json_strings() -> None:
    o = tn.observation_from_row(ROWS[2])
    assert (o.kind, o.tool_name, o.error) == ("error", "Bash", "2 failed")
    assert not o.trivial
    assert tn.observation_from_row(ROWS[4]).trivial
    s = tn.observation_from_row(
        SimpleNamespace(
            memory_key="k",
            value='{"kind":"tool_use","tool_name":"X","narrative":"[tool_use] tool=X\\noutput: y"}',
            created_at=None,
            valid_at=None,
        )
    )
    assert s.tool_name == "X" and not s.trivial


def test_parse_notes_is_strict_about_shape() -> None:
    n = tn.parse_notes(
        'prefix {"hint": {"title": "pytest here", "content": "- run from repo root"}} suffix'
    )
    assert n.hint == {"title": "pytest here", "content": "- run from repo root"}
    # a model still answering with a procedure writes none of it
    old = tn.parse_notes(
        '{"procedure": {"name": "Run the unit tests", "situation": "after editing",'
        ' "steps": ["edit", "pytest -q"]}, "hint": null}'
    )
    assert old.hint is None and not hasattr(old, "procedure")
    assert tn.parse_notes('{"hint": {"title": "", "content": "x"}}').hint is None
    assert tn.parse_notes("not json").hint is None


def test_hint_keys_are_deterministic_per_session() -> None:
    assert tn.hint_memory_key("s1") == tn.hint_memory_key("s1") != tn.hint_memory_key("s2")
    assert tn.hint_memory_key("s1").startswith("hint:")


class _LLM:
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system, user, max_tokens=1024, response_format=None):
        self.calls.append((system, user))
        return SimpleNamespace(text=self.replies.pop(0) if self.replies else "")


SESSION = {"org": "o", "namespace": "n", "agent": "claude-code", "user_id": "-", "session_id": "s1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["switched_off", "stale"])
async def test_a_call_the_switch_holds_propagates_from_the_notes_call(
    monkeypatch, held: str
) -> None:
    """Not a failure to count: the caller leaves the session to distil again."""
    from server.llm import customer
    from server.settings import settings

    monkeypatch.setattr(settings, "observe_extract_notes_min_observations", 0)
    error = customer.ModelCallsDisabled if held == "switched_off" else customer.SwitchUnread

    class _Held:
        async def complete(self, *a: Any, **k: Any) -> Any:
            raise error("held")

    obs = [tn.observation_from_row(r) for r in ROWS]
    with pytest.raises(error):
        await tn.distill_notes(SESSION, obs, llm=_Held())


_NOTES_REPLY = (
    '{"hint": {"title": "pytest in this repo", "content": "- run pytest -q from the repo root"}}'
)


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["switched_off", "stale"])
async def test_a_call_the_switch_holds_propagates_from_the_hint_write(
    monkeypatch, held: str
) -> None:
    """The notes call went out; the write's own embed is then held."""
    from server.llm import customer
    from server.memory.app import write as write_mod
    from server.settings import settings

    monkeypatch.setattr(settings, "observe_extract_notes_min_observations", 0)
    error = customer.ModelCallsDisabled if held == "switched_off" else customer.SwitchUnread

    async def fake_set(inp):
        raise error("held")

    monkeypatch.setattr(write_mod, "handle_memory_set", fake_set)
    obs = [tn.observation_from_row(r) for r in ROWS]
    with pytest.raises(error):
        await tn.distill_notes(SESSION, obs, llm=_LLM([_NOTES_REPLY]))


@pytest.mark.asyncio
async def test_distill_notes_writes_a_hint(monkeypatch) -> None:
    from server.settings import settings

    # The notes are floored at 15 useful observations; these
    # fixtures are a few rows, and the floor has its own test.
    monkeypatch.setattr(settings, "observe_extract_notes_min_observations", 0)
    from server.memory.app import write as write_mod

    hints: list[Any] = []

    async def fake_set(inp):
        hints.append(inp)
        return SimpleNamespace(memory_key=inp.memory_key)

    monkeypatch.setattr(write_mod, "handle_memory_set", fake_set)
    monkeypatch.setattr("server.memory.app.write.handle_memory_set", write_mod.handle_memory_set)
    obs = [tn.observation_from_row(r) for r in ROWS]
    llm = _LLM([_NOTES_REPLY])
    res = await tn.distill_notes(SESSION, obs, llm=llm)
    assert res.hint_written and res.llm_calls == 1
    assert hints[0].tags == ["hint", "from_observation"] and hints[0].memory_type == "semantic"
    # the hint carries the session's paths as entities, so the entity-gated
    # fact leg can find it when a question names one of them
    assert hints[0].entities == ["server/main.py"]
    assert hints[0].value.startswith("pytest in this repo\n- run pytest")
    # the session prompt lists the calls in order with their errors
    assert "ERROR: 2 failed" in llm.calls[0][1] and "1. [file_read] tool=Read" in llm.calls[0][1]


@pytest.mark.asyncio
async def test_distill_notes_skips_a_session_of_bare_tool_names() -> None:
    obs = [tn.observation_from_row(ROWS[4])]
    llm = _LLM([])
    res = await tn.distill_notes(SESSION, obs, llm=llm)
    assert res.llm_calls == 0 and not res.hint_written


@pytest.mark.asyncio
async def test_worker_extras_skip_trivial_sessions() -> None:
    from server.memory.workers import observe_extract as w

    # all trivial → no model is even constructed
    res = await w._distill_extras(SESSION, [ROWS[4]])
    assert res.llm_calls == 0 and res.failures == []


def test_settings_defaults() -> None:
    from server.settings import Settings

    f = Settings.model_fields
    assert f["observe_extract_enabled"].default is False  # the worker itself stays opt-in
    assert "observe_extract_max_events_per_session" not in f


def test_hint_entities_are_the_sessions_distinct_paths_bounded() -> None:
    obs = [tn.observation_from_row(r) for r in ROWS]
    assert tn.hint_entities_for(obs) == ["server/main.py"]
    many = [
        tn.Observation(f"o{i}", "file_read", "Read", "x\ny", "", (f"f{i}.py",), None, None)
        for i in range(20)
    ]
    assert len(tn.hint_entities_for(many)) == 12


# --- a session's distillation writes a hint and no events or procedure -------------


class _Always:
    """One reply to every call, the old shape: a model still asked for a procedure."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system, user, max_tokens=1024, response_format=None):
        self.calls.append((system, user))
        return SimpleNamespace(text=self.text)


async def test_a_distilled_session_writes_no_transition_events(monkeypatch) -> None:
    import server.memory.app.procedure as proc
    from server.memory.app import write as write_mod
    from server.memory.workers import observe_extract as w
    from server.settings import settings

    monkeypatch.setattr(settings, "observe_extract_notes_min_observations", 0)
    written: list[Any] = []

    async def fake_set(inp):
        written.append(inp)
        return SimpleNamespace(memory_key=inp.memory_key)

    async def fake_add(inp):
        return SimpleNamespace(memory_key="procedure:x")

    llm = _Always('{"title": "t", "transition": "x", "hint": {"title": "h", "content": "- c"}}')
    monkeypatch.setattr(write_mod, "handle_memory_set", fake_set)
    monkeypatch.setattr("server.memory.app.write.handle_memory_set", write_mod.handle_memory_set)
    monkeypatch.setattr(proc, "handle_procedure_add", fake_add)
    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: llm)
    res = await w._distill_extras(SESSION, ROWS)
    assert [i.tags for i in written if "event" in i.tags] == []
    assert len(llm.calls) == 1  # the session's one note, not a call per transition
    assert res.hint_written


async def test_a_session_note_is_a_hint_and_never_a_procedure(monkeypatch) -> None:
    import server.memory.app.procedure as proc
    from server.memory.app import write as write_mod
    from server.settings import settings

    monkeypatch.setattr(settings, "observe_extract_notes_min_observations", 0)
    procs: list[Any] = []
    hints: list[Any] = []

    async def fake_add(inp):
        procs.append(inp)
        return SimpleNamespace(memory_key="procedure:x")

    async def fake_set(inp):
        hints.append(inp)
        return SimpleNamespace(memory_key=inp.memory_key)

    monkeypatch.setattr(proc, "handle_procedure_add", fake_add)
    monkeypatch.setattr(write_mod, "handle_memory_set", fake_set)
    monkeypatch.setattr("server.memory.app.write.handle_memory_set", write_mod.handle_memory_set)
    both = (
        '{"procedure": {"name": "Fix and re-test", "situation": "a unit test fails",'
        ' "steps": ["read the failing test", "edit", "pytest -q"]},'
        ' "hint": {"title": "pytest in this repo", "content": "- run pytest -q from the repo root"}}'
    )
    llm = _Always(both)
    await tn.distill_notes(SESSION, [tn.observation_from_row(r) for r in ROWS], llm=llm)
    assert procs == []
    assert "procedure" not in llm.calls[0][0].lower()
    assert [h.tags for h in hints] == [["hint", "from_observation"]]


@pytest.mark.asyncio
async def test_worker_extras_write_the_note_from_the_session_context(monkeypatch) -> None:
    from server.memory.workers import observe_extract as w

    seen: dict[str, Any] = {}

    async def fake_notes(session, obs, *, llm, res):
        seen["notes_n"] = len(obs)
        return res

    monkeypatch.setattr(tn, "distill_notes", fake_notes)
    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: object())
    context = [tn.observation_from_row(r) for r in ROWS[:3]]
    # this pass carries the last three rows; one of them is already in the context read
    await w._distill_extras(SESSION, ROWS[2:], context=context)
    assert seen["notes_n"] == 5
    # no context: the note is written from this pass's rows alone
    await w._distill_extras(SESSION, ROWS[2:], context=None)
    assert seen["notes_n"] == 3
