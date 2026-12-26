"""The chat app's failure cases cover every row of the assistant's outcome table.

`chat_app/tests/fixtures/outcomes.json` holds one case per error the assistant answers
with a fixed next step: the code, its status, the reason, the next step and outcome the
server annotates it with, and whether the chat route raises it after the stream started.
The chat app's suite answers each case from its fake Loom and checks the note it posts.
A table change fails here until the file is written again:

    LOOM_UPDATE_SNAPSHOT=1 .venv/bin/python -m pytest tests/unit/test_chat_app_outcomes_fixture.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from server.assistant.domain import outcomes
from server.core import errors

FIXTURE = Path(__file__).resolve().parents[2] / "chat_app/tests/fixtures/outcomes.json"
# A wait the case's error asks for, filled into a next step that names one.
RETRY_AFTER_S = 7
# A limit the case's error names, filled into a next step that names one.
LIMIT = 16
# Codes MCP alone answers with; the chat route answers them as the two codes HTTP uses.
MCP_ONLY = frozenset({"NAMESPACE_NOT_ACCESSIBLE", "ORG_MISMATCH", "UNKNOWN_ARGUMENT"})
# Codes no server error class carries: the credential check and the model switch.
OWN_STATUS = {"AUTH_INVALID": 401, "MODEL_CALLS_DISABLED": 403}
# The one code the chat route raises once its stream started: as an error event.
IN_STREAM = "ASSISTANT_UPSTREAM_FAILED"
# The code a refusal whose reason alone decides its row comes with.
ANY_CODE = "VALIDATION_FAILED"


def _statuses() -> dict[str, int]:
    found: dict[str, int] = dict(OWN_STATUS)
    todo: list[type[errors.LoomServerError]] = [errors.LoomServerError]
    while todo:
        cls = todo.pop()
        todo.extend(cls.__subclasses__())
        code, status = getattr(cls, "code", None), getattr(cls, "status_code", None)
        if isinstance(code, str) and isinstance(status, int):
            found.setdefault(code, status)
    return found


def _rows() -> list[dict[str, Any]]:
    status = _statuses()
    pairs = [*outcomes._BY_REASON, *((c, "") for c in outcomes._BY_CODE)]
    pairs += [(ANY_CODE, r) for r in outcomes._ANY_CODE]
    pairs.append(("INTERNAL_ERROR", ""))
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for code, reason in pairs:
        if code in MCP_ONLY:
            continue
        sent = {"code": code, "reason": reason} if reason else {"code": code}
        template = outcomes.outcome_row(code, reason).next_step
        retry_after_s = RETRY_AFTER_S if "{n}" in template else None
        if retry_after_s is not None:
            sent["retry_after_s"] = retry_after_s
        if "{limit}" in template:
            sent["limit"] = LIMIT
        detail = outcomes.annotated(sent, status[code])
        key = (code, str(detail.get("reason") or ""))
        rows.setdefault(
            key,
            {
                "row": _row_name(code, key[1]),
                "code": code,
                "status": status[code],
                "reason": key[1],
                "next_step": detail["next_step"],
                "outcome": detail["outcome"],
                "retry_after_s": retry_after_s,
                "in_stream": code == IN_STREAM,
            },
        )
    return sorted(rows.values(), key=lambda r: (r["row"], r["code"], r["reason"]))


def _row_name(code: str, reason: str) -> str:
    row = outcomes.outcome_row(code, reason)
    return next(name for name, r in outcomes.ROWS.items() if r is row)


def test_the_fixture_holds_one_case_per_code_and_reason() -> None:
    current = _rows()
    text = json.dumps(current, indent=2, sort_keys=True) + "\n"
    if os.environ.get("LOOM_UPDATE_SNAPSHOT") == "1":
        FIXTURE.write_text(text, encoding="utf-8")
    assert FIXTURE.read_text(encoding="utf-8") == text, (
        "the assistant's outcome table changed: run LOOM_UPDATE_SNAPSHOT=1 "
        ".venv/bin/python -m pytest tests/unit/test_chat_app_outcomes_fixture.py"
    )


def test_every_row_of_the_table_has_a_case() -> None:
    assert {r["row"] for r in _rows()} == set(outcomes.ROWS)
