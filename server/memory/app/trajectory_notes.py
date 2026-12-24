"""What a session of tool calls teaches: one hint note.

Loom's ambient capture already holds the raw slices: one episodic row per
tool call, session-ordered (`observe.record`). The distiller
(`observe_extract`) replays them through fact extraction. This module adds
one more row at the same moment, when a session is distilled: a **hint**, one
call per session that yields the durable environment facts and pitfalls the
session showed, written as a `semantic` memory tagged `hint`.

Everything is bounded (characters per prompt), every write is fail-open except
for a call the switch holds (`customer.HOLDS`), which propagates so the caller
leaves the session to distil again, and the pure parts (parsing) are
testable without a model or a database.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.llm import customer
from server.memory.domain.extraction_policy import with_policy
from server.memory.domain.transcript_rows import FROM_OBSERVATION_TAG, HINT_KEY_PREFIX
from server.observability.genai import llm_stage
from server.settings.budgets import llm_max_tokens

# A replayed observation is the agent's action, not the
# user's words. The worker replays each observation as a `[user <agent>]`
# turn (a named speaker: the subject is that name, never "User") stamped with
# the observation's time, under these instructions. Without them the distilled
# facts read "User ran …" for actions the agent performed.
TRAJECTORY_EXTRACTION_INSTRUCTIONS = (
    "These turns are not a conversation. Each turn is ONE tool action performed by the "
    "coding agent whose name follows `user` in the turn label, inside a software session: "
    "the tool it called, the input it gave and what the tool returned. Attribute every "
    'action, edit, command and result to that agent BY NAME, never to "User" — the person '
    "operating the session did not run these commands. Tool output is evidence of what "
    "happened (a test failed, a file changed, a command errored, a query returned rows): "
    "extract the OUTCOME as a fact about the work — which file, which command, which "
    "error, what fixed it, what was verified — with the agent as subject. Prefer what an "
    "engineer would want later: what was tried, what failed and why, what worked, where "
    "things live. Do not extract facts about the operator's personal life, schedule or "
    "health from tool inputs; a memory-tool call's payload is not a fact about anyone."
)


def actor_name(agent: str) -> str:
    """The speaker name a replayed observation carries: the agent axis when
    it names one, "" for the wildcard/unspecified agent (then the turn stays
    an unnamed `[user]` turn)."""
    a = (agent or "").strip()
    return "" if a in ("", "*", "-") else a[:80]


HINT_TAG = "hint"
HINT_SOURCE_TRACE = "observe.extract:hint"


_MAX_NARRATIVE_CHARS = 1200
_MAX_SESSION_CHARS = 12000
_TRIVIAL_RE = re.compile(r"^\[[a-z_]+\]\s+tool=\S+\s*$")

_NOTES_SYSTEM = (
    "You convert one agent session — an ordered list of tool calls with their "
    "inputs, outputs and errors — into one reusable hint for a future agent in the "
    "same environment. Reply with exactly one JSON object: "
    '{"hint": {"title": "...", "content": "- ...\\n- ..."}}. '
    "The hint records durable facts about this environment and its pitfalls: paths "
    "and commands that worked, controls or options that exist or do not, errors and "
    "what resolved them, distinctions between easily confused things; use null when "
    "there is nothing durable. Only what the evidence shows; never invent files, "
    "commands, options or outcomes."
)


@dataclass(frozen=True)
class Observation:
    """The part of an episodic row the notes need."""

    memory_key: str
    kind: str
    tool_name: str
    narrative: str
    error: str
    file_paths: tuple[str, ...]
    created_at: datetime | None
    valid_at: datetime | None

    @property
    def trivial(self) -> bool:
        """A narrative that is only the tool name says
        nothing a note could use."""
        n = (self.narrative or "").strip()
        return not n or bool(_TRIVIAL_RE.match(n))


def observation_from_row(row: Any) -> Observation:
    value = getattr(row, "value", None)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = {"narrative": value}
    value = value if isinstance(value, dict) else {}
    return Observation(
        memory_key=str(getattr(row, "memory_key", "") or ""),
        kind=str(value.get("kind") or ""),
        tool_name=str(value.get("tool_name") or ""),
        narrative=str(value.get("narrative") or "")[:_MAX_NARRATIVE_CHARS],
        error=str(value.get("error") or ""),
        file_paths=tuple(str(p) for p in (value.get("file_paths") or []) if p),
        created_at=getattr(row, "created_at", None),
        valid_at=getattr(row, "valid_at", None),
    )


def notes_prompt(observations: list[Observation]) -> str:
    lines: list[str] = []
    total = 0
    for i, o in enumerate(observations, 1):
        line = f"{i}. [{o.kind}] tool={o.tool_name}"
        if o.file_paths:
            line += f" files={', '.join(o.file_paths[:6])}"
        if o.narrative and not o.trivial:
            line += f"\n   {o.narrative}"
        if o.error:
            line += f"\n   ERROR: {o.error}"
        if total + len(line) > _MAX_SESSION_CHARS:
            lines.append(f"... ({len(observations) - i + 1} more calls omitted)")
            break
        lines.append(line)
        total += len(line)
    return "Session tool calls, in order:\n\n" + "\n".join(lines)


def _json_object(text: str) -> dict[str, Any] | None:
    s = text or ""
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(s[start : end + 1])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


@dataclass
class Notes:
    hint: dict[str, str] | None = None


def parse_notes(text: str) -> Notes:
    obj = _json_object(text)
    out = Notes()
    if not obj:
        return out
    hint = obj.get("hint")
    if isinstance(hint, dict):
        title = " ".join(str(hint.get("title") or "").split())[:160]
        content = str(hint.get("content") or "").strip()[:4000]
        if title and content:
            out.hint = {"title": title, "content": content}
    return out


_MAX_HINT_ENTITIES = 12


def hint_entities_for(observations: list[Observation]) -> list[str]:
    """The distinct file paths a session touched, first-seen order, bounded —
    the entities a hint note carries so the entity-gated fact leg can find it
    when a question names one of them."""
    out: list[str] = []
    seen: set[str] = set()
    for o in observations:
        for pth in o.file_paths:
            if pth and pth not in seen:
                seen.add(pth)
                out.append(pth)
                if len(out) >= _MAX_HINT_ENTITIES:
                    return out
    return out


def hint_memory_key(session_id: str) -> str:
    return f"{HINT_KEY_PREFIX}{hashlib.sha1(session_id.encode()).hexdigest()[:16]}"


@dataclass
class ExtrasResult:
    hint_written: bool = False
    llm_calls: int = 0
    failures: list[str] = field(default_factory=list)


async def distill_notes(
    session: dict[str, Any],
    observations: list[Observation],
    *,
    llm: Any,
    res: ExtrasResult | None = None,
) -> ExtrasResult:
    """One model call per session → a hint (`semantic` memory tagged `hint`).
    Fail-open, except for a call the switch holds (`customer.HOLDS`), which
    propagates, as does an extraction policy this process cannot read. The call
    ends with the operator's policy."""
    res = res or ExtrasResult()
    useful = [o for o in observations if not o.trivial]
    # The hint is mined only from a session that did enough work to have one — the
    # WHOLE session so far is passed, so a long session still gets its hint on a
    # later pass. Hints from very short sessions are a test run's trivia.
    from server.settings import settings

    if len(useful) < int(settings.observe_extract_notes_min_observations):
        return res
    from server.memory.app import extraction_policy

    policy = await extraction_policy.effective(session["org"], session["namespace"])
    system = with_policy(_NOTES_SYSTEM, policy)
    try:
        with llm_stage("observe_extract.notes"):
            out = await llm.complete(
                system,
                notes_prompt(observations),
                max_tokens=llm_max_tokens("observe_extract.notes"),
            )
        res.llm_calls += 1
        notes = parse_notes(str(getattr(out, "text", "") or ""))
    except customer.HOLDS:
        raise
    except Exception as e:  # noqa: BLE001 — recorded in failures; nothing to write
        res.failures.append(f"notes: {type(e).__name__}: {e}")
        return res
    sid = str(session.get("session_id") or "-")
    if notes.hint:
        try:
            from server.memory.api.models_crud import MemorySetInput
            from server.memory.app.write import handle_memory_set

            dated: list[datetime] = [
                d for o in observations if (d := (o.valid_at or o.created_at)) is not None
            ]
            # A derived row with no entities gets no entity-ANN boost and no
            # entity-overlap credit when the question names one ("what about
            # server/main.py"): reachable by cosine, but un-boosted. The
            # hint's entities are the session's paths, so a question naming a
            # file boosts it; under an operator policy none is taken from the
            # raw calls.
            hint_entities = [] if policy else hint_entities_for(observations)
            await handle_memory_set(
                MemorySetInput(
                    org=session["org"],
                    namespace=session["namespace"],
                    agent=session.get("agent") or "-",
                    user_id=session.get("user_id") or "-",
                    session_id=sid,
                    memory_key=hint_memory_key(sid),
                    memory_type="semantic",
                    value=f"{notes.hint['title']}\n{notes.hint['content']}",
                    tags=[HINT_TAG, FROM_OBSERVATION_TAG],
                    entities=hint_entities,
                    confidence=0.85,
                    source_trace=HINT_SOURCE_TRACE,
                    valid_at=max(dated) if dated else None,
                )
            )
            res.hint_written = True
        except customer.HOLDS:
            raise
        except Exception as e:  # noqa: BLE001 — recorded in failures
            res.failures.append(f"hint: {type(e).__name__}: {e}")
    return res
