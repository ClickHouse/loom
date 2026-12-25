"""The refusal table (`server.core.refusals`): each row's code and status are those of the
error class that raises its reason, every row is raised and mapped in every SDK, and the
next step it names reaches every coded body that sets none."""

from __future__ import annotations

import ast
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from scripts.codegen.common import reason_classes
from server.core import errors
from server.core.errors import (
    CLASS_BY_CODE,
    LoomServerError,
    ReplyBudgetTooSmallError,
    ValidationError,
    classified,
)
from server.core.refusals import (
    REFUSALS,
    REFUSALS_BY_REASON,
    RETRY_AFTER,
    RETRY_SHORTLY,
    Refusal,
    next_step_for,
)
from server.transport.mcp_refusals import refusal_text

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"
TABLE = SERVER / "core" / "refusals.py"
ERRORS_DOC = ROOT / "docs" / "reference" / "errors.md"
# Each SDK's generated table of the reasons with a class of their own.
GENERATED = {
    "python": ROOT / "sdk" / "python" / "loom" / "ops.py",
    "typescript": ROOT / "sdk" / "typescript" / "src" / "generated" / "ops.ts",
    "ruby": ROOT / "sdk" / "ruby" / "lib" / "clickhouse" / "loom" / "generated" / "errors.rb",
    "rust": ROOT / "sdk" / "rust" / "src" / "wire_models.rs",
    "go": ROOT / "sdk" / "go" / "client.gen.go",
}
# The status family of each code a row may carry with no error class of its own.
_FAMILY = {"AUTH_INVALID": 401, "AUTH_UNAVAILABLE": 503}


def _body(row: Refusal, **extra: Any) -> dict[str, Any]:
    return {"code": row.code, "message": "m", "reason": row.reason, **extra}


def _error_classes() -> dict[str, set[tuple[int, str, str]]]:
    """Each error class name, with the (status, code, class) every class of that name
    answers: the `LoomServerError` subclasses, and the token errors as `server.auth.bearer`
    maps them."""
    import server.main  # noqa: F401 — imports every plane's error classes
    from server.auth.jwt import AuthUnavailable, TokenError

    out: dict[str, set[tuple[int, str, str]]] = {}

    def walk(cls: type[Exception]) -> None:
        for sub in cls.__subclasses__():
            if issubclass(sub, LoomServerError):
                answer = (int(sub.status_code), sub.code, sub.__name__)
            elif issubclass(sub, AuthUnavailable):
                answer = (503, "AUTH_UNAVAILABLE", sub.__name__)
            else:
                answer = (401, "AUTH_INVALID", sub.__name__)
            out.setdefault(sub.__name__, set()).add(answer)
            walk(sub)

    out["LoomServerError"] = {(500, "INTERNAL_ERROR", "LoomServerError")}
    out["TokenError"] = {(401, "AUTH_INVALID", "TokenError")}
    walk(LoomServerError)
    walk(TokenError)
    return out


def _literal(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _keyword(call: ast.Call, name: str) -> str | None:
    return next((_literal(k.value) for k in call.keywords if k.arg == name), None)


def _class_reasons() -> dict[str, str]:
    """Each token error class with a class-level `reason` of its own."""
    from server.auth.jwt import TokenError

    out: dict[str, str] = {}

    def walk(cls: type[TokenError]) -> None:
        for sub in cls.__subclasses__():
            if isinstance(sub.__dict__.get("reason"), str):
                out[sub.__name__] = sub.__dict__["reason"]
            walk(sub)

    walk(TokenError)
    return out


def raise_sites(
    classes: dict[str, set[tuple[int, str, str]]],
) -> dict[str, set[tuple[int, str, str]]]:
    """Each literal reason raised by an error class under `server/` outside the table, with
    the (status, code, class) of each site: a call of the class with `reason="..."`, a
    `super().__init__(..., reason="...")` in the class's body, or a token error's
    class-level reason. A literal `code=` at the site overrides the class's code."""
    sites: dict[str, set[tuple[int, str, str]]] = {}

    def add(reason: str, name: str, code: str | None) -> None:
        for status, own, cls in classes.get(name, ()):
            sites.setdefault(reason, set()).add((status, code or own, cls))

    for reason_holder, reason in _class_reasons().items():
        add(reason, reason_holder, None)
    for path in SERVER.rglob("*.py"):
        if path == TABLE:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            for call in [n for n in ast.walk(cls) if isinstance(n, ast.Call)]:
                func = call.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "__init__"
                    and isinstance(func.value, ast.Call)
                    and isinstance(func.value.func, ast.Name)
                    and func.value.func.id == "super"
                    and (reason := _keyword(call, "reason"))
                ):
                    add(reason, cls.name, _keyword(call, "code"))
        for call in [n for n in ast.walk(tree) if isinstance(n, ast.Call)]:
            func = call.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if name in classes and (reason := _keyword(call, "reason")):
                add(reason, name, _keyword(call, "code"))
    return sites


def row_mismatches(
    rows: tuple[Refusal, ...], sites: dict[str, set[tuple[int, str, str]]]
) -> list[str]:
    """The rows whose raise sites answer another status under the row's code, or that are
    raised only under other codes."""
    out = []
    for row in rows:
        raised = sites.get(row.reason)
        if not raised:
            continue
        same_code = sorted(s for s in raised if s[1] == row.code)
        if not same_code:
            status, code, cls = sorted(raised)[0]
            out.append(
                f"{row.reason}: row {row.status} {row.code}, raised {status} {code} by {cls}"
            )
        out += [
            f"{row.reason}: row {row.status} {row.code}, raised {status} {code} by {cls}"
            for status, code, cls in same_code
            if status != row.status
        ]
    return out


@pytest.fixture(scope="module")
def sites() -> dict[str, set[tuple[int, str, str]]]:
    return raise_sites(_error_classes())


def test_every_row_has_a_known_code() -> None:
    doc = ERRORS_DOC.read_text(encoding="utf-8")
    classes = _error_classes()
    for row in REFUSALS:
        assert row.code in CLASS_BY_CODE or f"`{row.code}`" in doc, row.reason
        statuses = {s for answers in classes.values() for s, c, _ in answers if c == row.code}
        family = statuses or {_FAMILY.get(row.code, row.status)}
        assert row.status in family, f"{row.reason}: {row.status} not in {sorted(family)}"


def test_every_row_has_one_reason_and_a_step_or_none() -> None:
    reasons = [row.reason for row in REFUSALS]
    assert len(reasons) == len(set(reasons))
    for row in REFUSALS:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", row.reason), row.reason
        assert row.next_step == "" or row.next_step.endswith("."), row.reason
        assert not row.sdk_class or row.status < 500, row.reason


def test_every_row_maps_in_every_sdk() -> None:
    mapped = reason_classes()
    assert mapped == {r.reason: r.sdk_class for r in REFUSALS if r.sdk_class}
    for sdk, path in GENERATED.items():
        lines = path.read_text(encoding="utf-8").splitlines()
        for reason, name in mapped.items():
            assert any(f'"{reason}"' in line and f'"{name}"' in line for line in lines), (
                f"{sdk}: {reason} -> {name} is not in {path.name}"
            )
    ruby = GENERATED["ruby"].read_text(encoding="utf-8")
    for row in REFUSALS:
        assert f'"{row.code}" =>' in ruby, f"ruby maps no class to {row.code}"


def test_every_row_is_raised() -> None:
    sources = "\n".join(p.read_text(encoding="utf-8") for p in SERVER.rglob("*.py") if p != TABLE)
    for row in REFUSALS:
        assert f'"{row.reason}"' in sources, f"{row.reason} is raised nowhere under server/"


def test_row_status_is_its_raise_sites(sites: dict[str, set[tuple[int, str, str]]]) -> None:
    assert row_mismatches(REFUSALS, sites) == []
    # The walk sees each kind of site: a call, a class's own `super().__init__`, a token
    # error's class-level reason.
    assert (422, "VALIDATION_FAILED", "ValidationError") in sites["preview_mismatch"]
    assert any(
        cls == "OrderRecentNeedsAWordError" for *_, cls in sites["order_recent_needs_a_word"]
    )
    assert (503, "AUTH_UNAVAILABLE", "BotFlagsPending") in sites["bot_flags_pending"]


def test_a_seeded_row_at_another_status_fails(sites: dict[str, set[tuple[int, str, str]]]) -> None:
    seeded = replace(REFUSALS_BY_REASON["preview_mismatch"], status=400)
    assert row_mismatches((seeded,), sites) == [
        "preview_mismatch: row 400 VALIDATION_FAILED, raised 422 VALIDATION_FAILED by ValidationError"
    ]
    seeded = replace(REFUSALS_BY_REASON["bot_flags_pending"], code="SCHEMA_PENDING")
    assert row_mismatches((seeded,), sites) == [
        "bot_flags_pending: row 503 SCHEMA_PENDING, raised 503 AUTH_UNAVAILABLE by BotFlagsPending"
    ]


def test_an_unmapped_row_fails() -> None:
    wrong = Refusal("seeded", 401, "AUTH_INVALID", False, "x.", "LabelRefused")
    with pytest.raises(ValueError, match="seeded: LabelRefused cannot carry code AUTH_INVALID"):
        reason_classes((wrong,))
    doc = ERRORS_DOC.read_text(encoding="utf-8")
    assert "NOPE" not in CLASS_BY_CODE and "`NOPE`" not in doc


def test_classified_fills_next_step() -> None:
    for row in REFUSALS:
        out = classified(_body(row), row.status)
        if row.next_step:
            assert out["next_step"] == next_step_for(out), row.reason
        else:
            assert "next_step" not in out, row.reason
    # A reason under another code is another refusal.
    other = classified({"code": "BAD_CONFIG", "reason": "unknown_source"}, 422)
    assert "next_step" not in other


def test_a_set_next_step_wins() -> None:
    row = REFUSALS_BY_REASON["unknown_field"]
    assert classified(_body(row, next_step="Do this."), 422)["next_step"] == "Do this."


def test_each_derivation_reason_has_its_own_step() -> None:
    steps = {
        r: REFUSALS_BY_REASON[r].next_step
        for r in ("derivation_unknown", "derived_from_mirror", "label_too_wide")
    }
    assert len(set(steps.values())) == 3
    assert "mirror" not in steps["derivation_unknown"] + steps["label_too_wide"]
    assert "run" not in steps["derived_from_mirror"] + steps["label_too_wide"]
    assert "declassify" not in steps["derivation_unknown"] + steps["derived_from_mirror"]


def test_retry_step_reads_the_wait() -> None:
    retried = [r for r in REFUSALS if r.next_step == RETRY_AFTER]
    assert retried
    for row in retried:
        waited = classified(_body(row, retry_after_s=7), row.status)
        assert waited["next_step"] == "Retry after 7 seconds.", row.reason
        assert refusal_text(waited).endswith("Next: Retry after 7 seconds."), row.reason
        bare = classified(_body(row), row.status)
        assert bare["next_step"] == RETRY_SHORTLY, row.reason
        for out in (waited, bare):
            assert "{n}" not in out["next_step"] and "after  seconds" not in out["next_step"]
        # A body that says a resend cannot pass names no retry.
        assert "next_step" not in classified(_body(row, retryable=False), row.status)


@pytest.mark.parametrize("bound_by", ["call", "connection", "transport_ceiling"])
def test_reply_budget_next_step_per_bound_by(bound_by: str) -> None:
    err = ReplyBudgetTooSmallError(
        min_reply_chars=4000, bound_by=bound_by, chars=1000, narrow=["limit", "fields"]
    )
    detail = err.to_detail()
    out = classified(detail, err.status_code)
    assert out["next_step"] == detail["next_step"]
    text = refusal_text(out)
    if bound_by == "call":
        assert "reply_chars of at least 4000" in out["next_step"]
        assert "limit or fields" in out["next_step"]
    else:
        assert "Retry with reply_chars" not in out["next_step"]
        assert "Retry with reply_chars" not in text


def test_page_expired_has_no_row() -> None:
    assert "page_expired" not in REFUSALS_BY_REASON


def test_mcp_text_names_the_reason_and_its_step() -> None:
    row = REFUSALS_BY_REASON["unknown_field"]
    text = refusal_text(classified(_body(row, field="x"), row.status))
    assert text.startswith("VALIDATION_FAILED (unknown_field)")
    assert text.endswith(f"Next: {row.next_step}")
    assert isinstance(errors.ValidationError("m", reason="unknown_field"), ValidationError)
