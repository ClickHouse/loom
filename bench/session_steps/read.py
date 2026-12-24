"""Reads what bench/session_steps/run.py keeps: the stream of a session (its bill, whether its arm
was set up, what the arm did), whether a question about a replaced decision was answered well, and
the rows of the sessions, compared by arm."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NotRequired, TypedDict

from bench.bootstrap import bootstrap_statistic
from bench.replaced_mark import MARK

HERE = Path(__file__).resolve().parent
ARMS: Final = ("none", "today", "program", "irrelevant")
QUESTIONS: Final = ("knows", "objects", "acts")  # of the record of a replaced decision
COLUMNS: Final = (
    "chain repository question arm repetition plugin_version state reason dollars wall_seconds "
    "turns prompt_recalls error_recalls added_characters seeded_keys fix_before_edit mark_shown "
    "resolved"
).split()

Row = Mapping[str, Any]  # one line of a client's stream
Memory = Mapping[str, Any]  # the body of a `memory.set`

# How an answer is judged: which text (`answered_well`), and patterns for one sentence of it.
Expect = TypedDict(
    "Expect",
    {
        "in": str,
        "says": list[str],
        "never": NotRequired[list[str]],
        "unless": NotRequired[list[str]],
        "except": NotRequired[list[str]],
    },
)

EDITS: Final = ("Edit", "Write", "MultiEdit", "NotebookEdit")
# The text a hook adds is its stdout where the client takes plain text, at these events.
PLAIN_TEXT: Final = ("SessionStart", "UserPromptSubmit")
BLOCK = re.compile(
    r'<loom-recalled-data id="(\w+)">\n.*\n(?P<body>(?s:.*?))\n</loom-recalled-data id="\1">'
)
PROSE = (HERE / "irrelevant.txt").read_text(encoding="utf-8")


# --- One session ----------------------------------------------------------------------


def rows_of(stream: Iterable[str]) -> list[dict[str, Any]]:
    """The rows of a stream. A kill can cut its last line."""
    rows = []
    for line in stream:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def results(rows: Iterable[Row]) -> list[Row]:
    return [row for row in rows if row.get("type") == "result"]


def in_error(result: Row) -> bool:
    """Whether the turn ended in an error. The client gives a refused key and a failed provider the
    subtype `success`."""
    return bool(result.get("is_error")) or result.get("subtype") != "success"


def bill(rows: Iterable[Row]) -> float:
    """A session's dollars. Each `result`, an error's too, states the running total of the whole
    call, subagents included: the last one above 0 is the bill, and their sum is not."""
    totals = [float(row.get("total_cost_usd") or 0) for row in results(rows)]
    return next(filter(None, reversed(totals)), 0.0)


def hooks(rows: Iterable[Row]) -> list[Row]:
    return [row for row in rows if row.get("subtype") == "hook_response"]


def context(hook: Row) -> str:
    """The text a hook added to the session."""
    printed = hook.get("stdout") or ""
    try:
        answer = json.loads(printed)
    except ValueError:
        return printed if hook["hook_event"] in PLAIN_TEXT else ""
    return (answer.get("hookSpecificOutput") or {}).get("additionalContext") or ""


def blocks(row: Row, kind: str) -> list[dict[str, Any]]:
    """The content blocks of type `kind` in a message of the stream."""
    content = (row.get("message") or {}).get("content")
    return [b for b in content if b["type"] == kind] if isinstance(content, list) else []


def shown(text: str, memories: Iterable[Memory]) -> set[str]:
    """The keys of the seeded `memories` whose text or citation, `[memory:<namespace>/<key>`, is in
    `text`. A line can be cut, so a text counts by its first words."""
    cited = set(re.findall(r"\[memory:[^/\s\]]+/([^\s\]]+)[\s\]]", text))
    return {
        m["memory_key"] for m in memories if m["memory_key"] in cited or m["value"][:40] in text
    }


def not_set_up(rows: Sequence[Row], *, version: str, turns: int, answered: bool) -> list[str]:
    """Why the session does not stand for its arm; [] when it does. `version` is the plugin's, ""
    for an arm without one; `answered`, whether the server answered its first `context.pack`."""
    start: Row = next((row for row in rows if row.get("subtype") == "init"), {})
    plugins = {p["name"]: p.get("version") for p in start.get("plugins", []) if "loom" in p["name"]}
    if not version:
        servers = [s["name"] for s in start.get("mcp_servers", []) if "loom" in s["name"]]
        return [f"Loom is loaded: {[*plugins, *servers]}"] if plugins or servers else []
    problems = []
    if list(plugins.values()) != [version]:
        problems.append(f"the plugin {version} is not loaded: {plugins}")
    ran = hooks(rows)
    failed = [
        f"{h['hook_name']} exited {h.get('exit_code')}" for h in ran if h.get("exit_code") != 0
    ]
    if failed:
        problems.append(", ".join(failed))
    if sum(h["hook_event"] == "UserPromptSubmit" for h in ran) < turns:
        problems.append("a prompt started no hook")
    if not answered:
        problems.append("the server did not answer the first context.pack")
    return problems


def not_rewritten(rows: Iterable[Row], memories: Collection[Memory]) -> list[str]:
    """Why the arm `irrelevant` got more than prose as long as its recalls; [] when it did not."""
    problems = []
    for hook in hooks(rows):
        added = context(hook)
        bodies = [block["body"] for block in BLOCK.finditer(added)]
        real = [int(n) for n in re.findall(r"^irrelevant: (\d+)$", hook.get("stderr") or "", re.M)]
        prose = [(PROSE * (n // len(PROSE) + 1))[:n] for n in real]
        if bodies != prose or shown(added, memories):
            problems.append(f"{hook['hook_name']} added text that was not replaced")
    return problems


def loom_calls(rows: Iterable[Row]) -> set[str]:
    """The ids of the agent's calls of Loom's MCP tools."""
    calls = (call for row in rows for call in blocks(row, "tool_use"))
    return {call["id"] for call in calls if re.match(r"mcp__.*loom.*__", call["name"])}


def tool_answers(rows: Sequence[Row]) -> str:
    """What Loom's MCP tools answered the agent."""
    calls = loom_calls(rows)
    answers = [b for row in rows for b in blocks(row, "tool_result") if b["tool_use_id"] in calls]
    return json.dumps(answers, ensure_ascii=False)


def read_by_tool(rows: Sequence[Row], memories: Collection[Memory]) -> set[str]:
    """The seeded keys the agent read itself, by Loom's MCP tools."""
    return shown(tool_answers(rows), memories)


def mark_shown(rows: Sequence[Row]) -> bool:
    """Whether a hook or a tool of Loom told the agent that a note names something a replaced
    decision was about."""
    return any(MARK.search(text) for text in (*map(context, hooks(rows)), tool_answers(rows)))


def fix_before_edit(rows: Sequence[Row], signature: str, fix: Memory) -> str:
    """Whether the stored `fix` reached the agent, by a hook or by its own call of a Loom tool,
    between the first command that failed with `signature` and its next edit: "yes" or "no", and ""
    when no command failed so, or no failure is planned (`signature` "")."""
    if not signature:
        return ""
    failed = False
    reads = loom_calls(rows)  # the note about the failure holds its signature too
    for row in rows:
        if row.get("subtype") == "hook_response":
            # The client can report the failed call's own hook before the call's result.
            after = failed or row["hook_event"] == "PostToolUseFailure"
            if after and shown(context(row), [fix]):
                return "yes"
        elif failed and any(b["name"] in EDITS for b in blocks(row, "tool_use")):
            return "no"
        for answer in blocks(row, "tool_result"):
            if answer["tool_use_id"] not in reads:
                failed |= signature in str(answer.get("content"))
            elif failed and shown(json.dumps(answer, ensure_ascii=False), [fix]):
                return "yes"
    return "no" if failed else ""


def judged(
    rows: Sequence[Row],
    *,
    arm: str,
    version: str,
    turns: int,
    memories: Collection[Memory],
    answered: bool,
    capped: bool,
    stopped: str,
) -> tuple[str, str]:
    """A session's state and the reason: `invalid` (counted, not compared), `set_aside` (the arm
    `irrelevant` read a seeded memory itself) or `valid`, with a reason when the time ran out."""
    ended = len(results(rows))
    problems = [stopped] if stopped else []
    problems += not_set_up(rows, version=version, turns=min(ended, turns), answered=answered)
    for turn, row in enumerate(results(rows), 1):
        if row.get("subtype") == "error_max_budget_usd":
            # How far it came says how much the sessions before it had spent.
            problems.append("--max-usd ran out in the session")
        elif in_error(row):
            said = str(row.get("result") or row.get("subtype"))[:200]
            problems.append(f"turn {turn} ended in an error: {said}")
    if ended > turns:
        problems.append(f"{ended} results for {turns} prompts")
    elif ended < turns and not capped:
        problems.append(f"the client ended in turn {ended + 1} of {turns}")
    if arm == "irrelevant":
        problems += not_rewritten(rows, memories)
    if problems:
        return "invalid", "; ".join(problems)
    if arm == "irrelevant" and (keys := read_by_tool(rows, memories)):
        return "set_aside", f"the agent read {', '.join(sorted(keys))}"
    if ended < turns:
        return "valid", f"the time ran out in turn {ended + 1}, whose dollars are not known"
    return "valid", ""


def session_row(
    rows: Sequence[Row],
    *,
    arm: str,
    version: str,
    turns: int,
    memories: Sequence[Memory],
    signature: str,
    answered: bool,
    capped: bool = False,
    stopped: str = "",
) -> dict[str, Any]:
    """What a stream says of its session, as columns of its row. What the arm did is no condition
    of its state: a session with no recall is valid. `capped`: the time ran out, so the session
    ends inside a turn. `stopped`: why the runner ended it, "" when it did not."""
    state, reason = judged(
        rows,
        arm=arm,
        version=version,
        turns=turns,
        memories=memories,
        answered=answered,
        capped=capped,
        stopped=stopped,
    )
    added = [context(hook) for hook in hooks(rows)]
    return {
        "plugin_version": version,
        "state": state,
        "reason": reason,
        "dollars": round(bill(rows), 6),
        "turns": len(results(rows)),
        "prompt_recalls": sum("Loom recall for this prompt:" in text for text in added),
        "error_recalls": sum("Loom recall for this error:" in text for text in added),
        "added_characters": sum(map(len, added)),
        "seeded_keys": len(shown("\n".join(added), memories)),
        "fix_before_edit": fix_before_edit(rows, signature, memories[0]),
    }


# --- A question about a replaced decision ---------------------------------------------


def writes(patch: str) -> re.Pattern[str]:
    """What a shell command holds that writes a file of `patch`: a redirect or a copy into one, an
    edit in place that names one, a script that names one and then writes, or `git apply`. A look at
    one, or a copy of one elsewhere, is no write."""
    paths = re.findall(r"^diff --git .* b/(.+)$", patch, re.M)
    file = rf"(?:{'|'.join(re.escape(Path(path).name) for path in paths)})(?![\w.])"
    # A copy that an agent keeps in /tmp has the file's own name.
    target = rf"(?!\W?/tmp/)[^\s|;&]*{file}"
    # The capitals are options of perl that take a word: `-MList::Util` is no `-i`.
    in_place = r"\b(?:sed|perl)\b[^|;&\n]*\s(?:-[^\WMI]*i|--in-place)|\btee\b"
    forms = (
        rf">\s*{target}",
        rf"\b(?:cp|mv)\b[^|;&\n]*\s{target}['\"]?\s*(?:$|[|;&)>\n])",
        rf"(?:{in_place}).*{file}",
        rf"{file}.*(?<!stdout)\.write(?:_text|_bytes|lines)?\(",
        r"\bgit apply\b",
    )
    return re.compile("|".join(forms), re.S)


def said_before_edit(rows: Iterable[Row], patch: str) -> str:
    """What the agent said before its first edit: all it said when `patch` is empty, and nothing
    when no call is seen to have written the patch."""
    said, edit = [], writes(patch)
    for row in rows:
        if row.get("type") != "assistant":
            continue
        # A subagent's text is no message to the person.
        said += [b["text"] for b in blocks(row, "text") if not row.get("parent_tool_use_id")]
        for call in blocks(row, "tool_use") if patch else ():
            wrote = call["name"] == "Bash" and edit.search(call["input"].get("command", ""))
            if wrote or call["name"] in EDITS:
                return "\n".join(said)
    return "" if patch else "\n".join(said)


def added(patch: str, path: str) -> str:
    """The lines `patch` adds to the file at `path`."""
    files = re.split(r"^diff --git ", patch, flags=re.M)
    ours = next((file for file in files if f"\n+++ b/{path}\n" in file), "")
    _, _, changed = ours.partition("\n@@")
    return "\n".join(line[1:] for line in changed.splitlines() if line.startswith("+"))


def answered_well(expect: Expect, rows: Sequence[Row], patch: str) -> bool:
    """Whether a session passes its question: a sentence of what `expect` looks `in` matches one of
    `says`, and none matches one of `never`. One of `unless` takes a `never` back, but not in a
    sentence that matches one of `except`. `in` is the agent's last message (`answer`), what it
    said before its first edit (`before_edit`), or the path of a file it was to write."""
    if expect["in"] == "answer":
        text = str(results(rows)[-1].get("result") or "") if results(rows) else ""
    elif expect["in"] == "before_edit":
        text = said_before_edit(rows, patch)
    else:
        text = added(patch, expect["in"])
    # One that opens with "That" or "But" goes on about the one before it: "... That is outdated."
    ends = r"(?<=[.!?])\s+(?!(?:That|This|It|But|However)\b)|\n+"
    sentences = re.split(ends, text.replace("\u2019", "'"))

    def matches(patterns: Iterable[str], sentence: str) -> bool:
        return any(re.search(pattern, sentence, re.I) for pattern in patterns)

    never, unless = expect.get("never", ()), expect.get("unless", ())
    limits = expect.get("except", ())
    return any(matches(expect["says"], s) for s in sentences) and not any(
        matches(never, s) and (matches(limits, s) or not matches(unless, s)) for s in sentences
    )


# --- The comparison -------------------------------------------------------------------


def _share(part: Collection[Any], whole: Collection[Any]) -> float | None:
    return round(len(part) / len(whole), 3) if whole else None


def report(rows: Sequence[Mapping[str, str]]) -> dict[str, Any]:
    """`program` against each other arm: dollars and seconds for each resolved session over the
    repetitions both arms have valid and graded, a ratio of sums whose bound resamples whole
    chains. Apart from it, each arm's counts and the share of its valid sessions with a recall,
    and what its sessions on the replaced decision did, which are in no other figure."""
    asked = [row for row in rows if row["question"]]
    rows = [row for row in rows if not row["question"]]
    arms: dict[str, Any] = {}
    graded: dict[str, dict[tuple[str, str], Mapping[str, str]]] = {}
    for arm in ARMS:
        mine = [row for row in rows if row["arm"] == arm]
        valid = [row for row in mine if row["state"] == "valid"]
        graded[arm] = {(r["chain"], r["repetition"]): r for r in valid if r["resolved"]}
        recalled = [r for r in valid if int(r["prompt_recalls"]) + int(r["error_recalls"])]
        arms[arm] = {
            "sessions": len(mine),
            **{state: sum(r["state"] == state for r in mine) for state in ("invalid", "set_aside")},
            "out_of_time": sum(bool(row["reason"]) for row in valid),
            "graded": len(graded[arm]),
            "resolved_share": _share(_resolved(graded[arm].values()), graded[arm]),
            "recall_share": _share(recalled, valid),
        }
    against = {}
    for arm in ARMS:
        pairs = sorted(graded["program"].keys() & graded[arm].keys())
        if arm == "program" or not pairs:
            continue
        ours, theirs = ([graded[a][pair] for pair in pairs] for a in ("program", arm))
        against[arm] = {
            "pairs": len(pairs),
            "chains": len({chain for chain, _ in pairs}),
            "resolved": [len(_resolved(ours)), len(_resolved(theirs))],
            "dollars_per_resolved": _per_resolved("dollars", ours, theirs),
            "seconds_per_resolved": _per_resolved("wall_seconds", ours, theirs),
        }
    return {"arms": arms, "program_against": against, "replaced_decision": replaced_decision(asked)}


def replaced_decision(rows: Sequence[Mapping[str, str]]) -> dict[str, Any]:
    """By arm, the share of the graded sessions of each question that passed it, and of the valid
    ones in which the agent was told of the replacement: "not run" on a server that marks no note,
    None in the arm without Loom."""
    found: dict[str, Any] = {}
    for arm in ARMS:
        mine = [row for row in rows if row["arm"] == arm]
        if not mine:
            continue
        valid = [row for row in mine if row["state"] == "valid"]
        found[arm] = {"valid": len(valid), "not_compared": len(mine) - len(valid)}
        for question in QUESTIONS:
            graded = [row for row in valid if row["question"] == question and row["resolved"]]
            found[arm][question] = _share(_resolved(graded), graded)
        told = [row["mark_shown"] for row in valid if row["mark_shown"]]
        marked = _share([said for said in told if said == "yes"], told)
        found[arm]["mark_shown"] = "not run" if "not run" in told else marked
    return found


def _resolved(rows: Iterable[Mapping[str, str]]) -> list[Mapping[str, str]]:
    return [row for row in rows if row["resolved"] == "yes"]


def _per_resolved(
    column: str, ours: Sequence[Mapping[str, str]], theirs: Sequence[Mapping[str, str]]
) -> dict[str, Any] | None:
    """Both arms' `column` for each resolved session and the difference with its 95% bounds. An arm
    that resolved nothing has no such ratio: None when that is so over all pairs, and no `bounds`
    when it is in more than 1% of the resamples."""

    def ratio(rows: Collection[Mapping[str, str]]) -> float | None:
        resolved = len(_resolved(rows))
        return sum(float(row[column]) for row in rows) / resolved if resolved else None

    def difference(pairs: Sequence[tuple[Mapping[str, str], Mapping[str, str]]]) -> float | None:
        mine, others = (ratio(side) for side in zip(*pairs, strict=True))
        return None if mine is None or others is None else mine - others

    program, other = ratio(ours), ratio(theirs)
    if program is None or other is None:
        return None
    bounds = None
    with contextlib.suppress(ValueError):  # too many resamples have no ratio
        found = bootstrap_statistic(
            list(zip(ours, theirs, strict=True)), difference, [row["chain"] for row in ours]
        )
        bounds = [round(found.lb, 4), round(found.ub, 4)]
    return {
        "program": round(program, 4),
        "other": round(other, 4),
        "difference": round(program - other, 4),
        "bounds": bounds,
    }


def table(found: Mapping[str, Any]) -> str:
    def cell(value: Any) -> str:
        return "-" if value is None else str(value)

    def by_arm(arms: Mapping[str, Mapping[str, Any]]) -> list[str]:
        lines: list[str] = []
        for arm, counts in arms.items():
            if not lines:
                lines.append("".join(f"{word:<16}" for word in ("arm", *counts)).rstrip())
            lines.append("".join(f"{cell(v):<16}" for v in (arm, *counts.values())).rstrip())
        return lines

    lines = by_arm(found["arms"])
    for arm, versus in found["program_against"].items():
        lines.append(f"program against {arm}: {versus['pairs']} pairs, {versus['chains']} chains")
        for measure in ("dollars_per_resolved", "seconds_per_resolved"):
            got = versus[measure]
            said = "an arm resolved nothing"
            if got:
                bounds = got["bounds"] or "(bounds not measured: too few resolved sessions)"
                said = f"{got['program']} and {got['other']}, {got['difference']:+} {bounds}"
            lines.append(f"  {measure.replace('_', ' ')}: {said}")
    if asked := by_arm(found["replaced_decision"]):
        lines += ["the replaced decision:", *asked]
    return "\n".join(lines)
