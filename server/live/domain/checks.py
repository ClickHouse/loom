"""The checks a registration passes before it serves: each item's fixed words, the results
a checklist run gives, and the state they put the registration in.

A ClickHouse registration's items are numbered 1 to 11 in the order they run: the host
(1), TLS (2) and the login (3) before anything is read, the user's read-only posture and
its objects next, and the approved operations' golden parameters (11) last. A refusal
names each failing item in a fixed sentence, never the target's own text, and gives the
statement the owner runs to fix it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.live.domain.model import COLUMN_PATTERN, OBJECT_PATTERN, CheckState

CheckCode = Literal[
    "host",
    "tls",
    "login",
    "readonly",
    "ddl",
    "limits",
    "grants",
    "quota",
    "sent_settings",
    "objects",
    "golden",
]

# The login's three refusals, by what the connection answered.
LOGIN_REFUSED: Final = "The target refused the login."
LOGIN_UNREACHABLE: Final = "The target could not be reached."
LOGIN_FAILED: Final = "The login failed."

# A fix statement's placeholders, filled from the login and the item's subject.
_LOGIN = "<login>"
_OBJECT = "<db>.<table>"
_DETAIL = "{detail}"


@dataclass(frozen=True, slots=True)
class CheckItem:
    code: CheckCode
    # The item's number in the checklist, 1 to 11.
    number: int
    # What a passing item says.
    title: str
    # What a failing item says: one capitalised sentence with no number, where `{detail}`
    # stands for the host's refusal or the login's fixed sentence.
    refusal: str
    # The statement or setting the owner runs to fix it; "" when none.
    fix: str = ""


CHECK_ITEMS: Final[Mapping[str, CheckItem]] = {
    i.code: i
    for i in (
        CheckItem(
            "host",
            1,
            "The host resolves to an address Loom may reach",
            "The host is refused: {detail}.",
        ),
        CheckItem(
            "tls",
            2,
            "The connection uses TLS",
            "The connection must use TLS (secure: true); plain HTTP is allowed only to a "
            "loopback address.",
        ),
        CheckItem("login", 3, "The target accepts the login", _DETAIL),
        CheckItem(
            "golden",
            11,
            "Every approved operation returns its declared columns",
            "An approved operation does not return its declared columns.",
        ),
    )
}


@dataclass(frozen=True, slots=True)
class CheckResult:
    # A `CheckCode`; check 11 is "golden".
    code: str
    ok: bool
    # Fixed words only, never the target's text.
    detail: str = ""
    # Check 11: the operation that failed.
    operation: str = ""
    # What failed, at most 512 characters; never a secret or the target's text.
    subject: str = ""
    # The item's number in the checklist.
    item: int = 0


def result(code: CheckCode, ok: bool, **kw: Any) -> CheckResult:
    """A result of `code`, numbered as its item."""
    return CheckResult(code, ok, item=CHECK_ITEMS[code].number, **kw)


def results_of(check_items: str) -> list[CheckResult]:
    """The results a stored `check_items` value holds."""
    return [
        CheckResult(
            str(d["code"]),
            bool(d["ok"]),
            operation=str(d.get("operation", "")),
            subject=str(d.get("subject", "")),
            item=int(d.get("item", 0)),
        )
        for d in json.loads(check_items or "[]")
    ]


def merge(old: Sequence[CheckResult], new: Sequence[CheckResult]) -> list[CheckResult]:
    """`old` with each result of a code `new` holds replaced by the new one, in item
    order."""
    fresh = {r.code for r in new}
    return sorted([*(r for r in old if r.code not in fresh), *new], key=lambda r: r.item)


def registration_state(results: Sequence[CheckResult], *, spec_ready: bool) -> CheckState:
    """`refused` when any result fails; `ready` when every one passes, an approved spec
    holds (`spec_ready`) and its golden check passed; `pending` otherwise."""
    if any(not r.ok for r in results):
        return "refused"
    if spec_ready and any(r.code == "golden" for r in results):
        return "ready"
    return "pending"


def _sentence(r: CheckResult) -> str:
    item = CHECK_ITEMS[r.code]
    return item.title if r.ok else item.refusal.replace(_DETAIL, r.detail)


def refusal_text(results: Sequence[CheckResult]) -> str:
    """One fixed sentence per failing result, in their order."""
    return " ".join(_sentence(r) for r in results if not r.ok)


def _statement(r: CheckResult, login: str) -> str:
    """A failing item's fix, its login and object filled only with a plain identifier, so
    a copied statement never holds a value that needs quoting."""
    fix = CHECK_ITEMS[r.code].fix
    if r.ok or not fix:
        return ""
    if re.fullmatch(COLUMN_PATTERN, login):
        fix = fix.replace(_LOGIN, login)
    if re.fullmatch(OBJECT_PATTERN, r.subject):
        fix = fix.replace(_OBJECT, r.subject)
    return fix


def items_of(results: Sequence[CheckResult], *, login: str = "") -> list[dict[str, Any]]:
    """Each result as a reply and the stored `check_items` carry it: its number, code,
    verdict, sentence and fix."""
    return [
        {
            "item": r.item,
            "code": r.code,
            "ok": r.ok,
            "sentence": _sentence(r),
            "statement": _statement(r, login),
            "operation": r.operation,
            "subject": r.subject,
        }
        for r in results
    ]
