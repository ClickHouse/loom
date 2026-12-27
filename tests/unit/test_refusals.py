"""The refusal table (`server.core.refusals`): each row's code, status and retry flag are
those of the error class that raises its reason, every row is raised and mapped in every
SDK, and the next step it names reaches every coded body that sets none."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Collection, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple, get_args, get_type_hints

import pytest

from scripts.codegen.common import reason_classes
from server.auth.bearer import unavailable_reason
from server.auth.jwt import BotFlagsPending
from server.core.errors import (
    CLASS_BY_CODE,
    DisclosureIncompleteError,
    LoomServerError,
    PerItemLabelOverLimitError,
    ReplyBudgetTooSmallError,
    classified,
    error_class,
)
from server.core.refusals import (
    REFUSALS,
    REFUSALS_BY_REASON,
    RETRY_AFTER,
    RETRY_SHORTLY,
    Refusal,
    next_step_for,
)
from server.memory.api.models_labels import Withheld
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
# What a module's expression names as a string (`_resolver`).
Resolve = Callable[[ast.expr], str | None]
# The status family of each code a row may carry with no error class of its own.
_FAMILY = {"AUTH_INVALID": 401, "AUTH_UNAVAILABLE": 503}


class Site(NamedTuple):
    """What one raise site of a reason answers. `retryable` is the site's own literal
    `retryable=`, else that of its code and status (`errors.error_class`); None for a value
    the site computes."""

    status: int
    code: str
    cls: str
    retryable: bool | None


class Walk(NamedTuple):
    """What the walk of `server/` finds (`walk_server`): each reason an error class raises,
    with what each of its sites answers, and each reason a dict names in a `"reason"`
    entry."""

    sites: dict[str, set[Site]]
    oauth: set[str]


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


def _module(path: Path) -> str:
    """The dotted name `path` is imported by."""
    return ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")


def _strings(tree: ast.Module) -> dict[str, str]:
    """Each name a module binds to a string at its top level, alone or in a tuple
    (`TAKEN, LIMIT = "alias_taken", "limit_reached"`)."""
    out: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        for target in targets:
            pairs = (
                zip(target.elts, value.elts, strict=False)
                if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple)
                else [(target, value)]
            )
            for name, bound in pairs:
                if isinstance(name, ast.Name) and (text := _literal(bound)) is not None:
                    out[name.id] = text
    return out


def _keyword(call: ast.Call, name: str, resolve: Resolve) -> str | None:
    return next((resolve(k.value) for k in call.keywords if k.arg == name), None)


def _computed_reasons() -> dict[tuple[str, str], frozenset[str]]:
    """The reasons each raise site computes, under its module and the source of its
    `reason=`, which names no string: a mailbox the mail guard refuses raises with its
    verdict's reason (`server.knowledge.app.mail_guard.require_none_refused`), each of the
    guard's `REASONS` but the 503 of a person store it could not read, which `require_facts`
    raises before any verdict. The walk gives each reason the class and code of that call;
    a site whose `reason=` no longer reads as its key leaves its rows raised by no error
    class."""
    from server.knowledge.domain import mail_guard

    refused = frozenset(mail_guard.REASONS.values()) - {"person_stores_unread"}
    return {("server.knowledge.app.mail_guard", "verdict.reason"): refused}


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


class _Module(NamedTuple):
    """What the walk keeps of one module under `server/` from its one parse (`_read`):
    parsing them all takes tens of seconds, and a tree is dropped once read."""

    name: str
    # Each name it binds to a string at its top level (`_strings`).
    strings: dict[str, str]
    # Each `(local name, module, name)` it imports; the name is None for `import a.b as c`.
    imports: tuple[tuple[str, str, str | None], ...]
    # Each call with `reason=` of an error class, under the class's name (`_reason_calls`).
    calls: tuple[tuple[str, ast.Call], ...]
    # The value of each `"reason"` entry of a dict, the form of the fields an OAuth error
    # body carries (`OAuthError.extra`).
    entries: tuple[ast.expr, ...]


def _reason_calls(tree: ast.Module, classes: Collection[str]) -> Iterator[tuple[str, ast.Call]]:
    """Each call of an error class with `reason=` in a module, under the class's name: a
    `super().__init__(..., reason=)` in a class's body, or a call of the class."""
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        for call in (n for n in ast.walk(cls) if isinstance(n, ast.Call)):
            func = call.func
            if (
                cls.name in classes
                and isinstance(func, ast.Attribute)
                and func.attr == "__init__"
                and isinstance(func.value, ast.Call)
                and isinstance(func.value.func, ast.Name)
                and func.value.func.id == "super"
                and any(k.arg == "reason" for k in call.keywords)
            ):
                yield cls.name, call
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        func = call.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name in classes and any(k.arg == "reason" for k in call.keywords):
            yield name, call


def _read(path: Path, classes: Collection[str]) -> _Module:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports: list[tuple[str, str, str | None]] = []
    entries: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imports += [(a.asname or a.name, node.module, a.name) for a in node.names]
        elif isinstance(node, ast.Import):
            imports += [(a.asname, a.name, None) for a in node.names if a.asname]
        elif isinstance(node, ast.Dict):
            pairs = zip(node.keys, node.values, strict=True)
            entries += [value for key, value in pairs if _literal(key) == "reason"]
    calls = tuple(_reason_calls(tree, classes))
    return _Module(_module(path), _strings(tree), tuple(imports), calls, tuple(entries))


def _resolver(module: _Module, strings: dict[str, dict[str, str]]) -> Resolve:
    """The string an expression of `module` names: a literal, a name the module binds or
    imports, or a name of a module it imports (`alias_rows.TAKEN`); `strings` holds each
    module's names by its dotted name."""
    names: dict[str, str] = dict(module.strings)
    modules: dict[str, str] = {}
    for local, source, name in module.imports:
        if name is None:
            modules[local] = source
        elif (dotted := f"{source}.{name}") in strings:
            modules[local] = dotted
        elif (text := strings.get(source, {}).get(name)) is not None:
            names[local] = text

    def resolve(node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return names.get(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return strings.get(modules.get(node.value.id, ""), {}).get(node.attr)
        return _literal(node)

    return resolve


def walk_server(classes: dict[str, set[tuple[int, str, str]]]) -> Walk:
    """Each reason raised by an error class under `server/` outside the table, with what
    each site answers: a call or a class's own `super().__init__` (`_reason_calls`), each
    reason such a call computes (`_computed_reasons`), or a token error's class-level
    reason; and each reason a dict names in a `"reason"` entry. A `reason=`, `code=` or
    entry is read when it is a string or a name bound to one (`_resolver`); a `code=` at
    the site overrides the class's code. Each module is parsed once (`_read`), and its
    names resolve once every module's strings are known."""
    sites: dict[str, set[Site]] = {}

    def add(reason: str, name: str, code: str | None, call: ast.Call | None = None) -> None:
        said = (
            next((k.value for k in call.keywords if k.arg == "retryable"), None) if call else None
        )
        for status, own, cls in classes.get(name, ()):
            answered = code or own
            if said is None:
                retryable: bool | None = error_class(answered, status)[1]
            else:
                value = said.value if isinstance(said, ast.Constant) else None
                retryable = value if isinstance(value, bool) else None
            sites.setdefault(reason, set()).add(Site(status, answered, cls, retryable))

    for holder, held in _class_reasons().items():
        add(held, holder, None)
    computed = _computed_reasons()
    modules = [_read(path, classes) for path in sorted(SERVER.rglob("*.py"))]
    strings = {m.name: m.strings for m in modules}
    table = _module(TABLE)
    oauth: set[str] = set()
    for module in modules:
        resolve = _resolver(module, strings)
        oauth |= {text for value in module.entries if (text := resolve(value)) is not None}
        if module.name == table:
            continue
        for name, call in module.calls:
            said = next(k.value for k in call.keywords if k.arg == "reason")
            named = resolve(said)
            key = (module.name, ast.unparse(said))
            for reason in {named} if named else computed.get(key, frozenset()):
                add(reason, name, _keyword(call, "code", resolve), call)
    return Walk(sites, oauth)


def _answer(site: Site) -> tuple[int, str, str]:
    return site.status, site.code, site.cls


def row_mismatches(rows: tuple[Refusal, ...], sites: dict[str, set[Site]]) -> list[str]:
    """The rows no error class raises, unless the token route answers them (`oauth`), and
    the rows whose sites answer another status or retry flag under the row's code, or that
    are raised only under other codes. A retry row needs a site that answers retryable; a
    site may still say a resend cannot pass, and then names its own step."""
    out = []
    for row in rows:
        raised = sites.get(row.reason)
        if not raised:
            if not row.oauth:
                out.append(f"{row.reason}: row {row.status} {row.code}, raised by no error class")
            continue
        same_code = sorted((s for s in raised if s.code == row.code), key=_answer)
        if not same_code:
            status, code, cls, _ = min(raised, key=_answer)
            out.append(
                f"{row.reason}: row {row.status} {row.code}, raised {status} {code} by {cls}"
            )
            continue
        out += [
            f"{row.reason}: row {row.status} {row.code}, raised {s.status} {s.code} by {s.cls}"
            for s in same_code
            if s.status != row.status
        ]
        if row.retryable and True not in {s.retryable for s in same_code}:
            out.append(f"{row.reason}: row retryable, raised retryable by no site")
        out += [
            f"{row.reason}: row not retryable, raised retryable by {s.cls}"
            for s in same_code
            if not row.retryable and s.retryable
        ]
    return out


def withheld_mismatches(rows: tuple[Refusal, ...], sites: dict[str, set[Site]]) -> list[str]:
    """The reasons a stored write names in `withheld` whose row disagrees with their raise
    sites: a 200 answers them, so one has a row only while an error class still refuses
    another call with it."""
    listed = {row.reason for row in rows}
    out = []
    for reason in get_args(Withheld.model_fields["reason"].annotation):
        if reason in listed and reason not in sites:
            out.append(f"{reason}: a 200 withheld reason has a refusal row")
        elif reason in sites and reason not in listed:
            out.append(f"{reason}: refused with no refusal row")
    return out


def unmapped(rows: tuple[Refusal, ...]) -> list[str]:
    """The rows whose code no SDK maps to a class: a code neither `CLASS_BY_CODE` nor the
    errors reference names, or one Ruby's generated class table lacks (the SDKs generate
    their tables from the same list of codes)."""
    doc = ERRORS_DOC.read_text(encoding="utf-8")
    ruby = GENERATED["ruby"].read_text(encoding="utf-8")
    out = []
    for row in rows:
        if row.code not in CLASS_BY_CODE and f"`{row.code}`" not in doc:
            out.append(f"{row.reason}: {row.code} is no known code")
        if f'"{row.code}" =>' not in ruby:
            out.append(f"{row.reason}: ruby maps no class to {row.code}")
    return out


@pytest.fixture(scope="module")
def walked() -> Walk:
    return walk_server(_error_classes())


@pytest.fixture(scope="module")
def sites(walked: Walk) -> dict[str, set[Site]]:
    return walked.sites


def test_every_row_has_a_known_code() -> None:
    assert unmapped(REFUSALS) == []
    classes = _error_classes()
    for row in REFUSALS:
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


def test_a_reason_only_the_token_route_answers_is_in_an_oauth_error_body(walked: Walk) -> None:
    answered = walked.oauth
    oauth = [row for row in REFUSALS if row.oauth]
    assert [row.reason for row in oauth] == ["delegation_required"]
    for row in oauth:
        assert row.reason in answered, f"{row.reason} is in no OAuth error body under server/"
    # The walk reads an entry's string (`audience_ambiguous`) and a module constant
    # (`consent.DELEGATION_REQUIRED`, the only form `delegation_required` takes there).
    assert "audience_ambiguous" in answered


def test_row_status_is_its_raise_sites(sites: dict[str, set[Site]]) -> None:
    assert row_mismatches(REFUSALS, sites) == []
    # The walk sees each kind of site: a call, a class's own `super().__init__`, a token
    # error's class-level reason, and a site's own retry flag.
    assert Site(422, "VALIDATION_FAILED", "ValidationError", False) in sites["preview_mismatch"]
    assert any(s.cls == "OrderRecentNeedsAWordError" for s in sites["order_recent_needs_a_word"])
    assert Site(503, "AUTH_UNAVAILABLE", "BotFlagsPending", True) in sites["bot_flags_pending"]
    pending = {
        s.retryable for s in sites["derivation_pending"] if s.cls == "DerivationPendingError"
    }
    assert pending == {True, False}
    # A reason a module binds to a name (`alias_rows.TAKEN`), one it imports
    # (`source_reads_as.READS_AS_PERSON`), and one the mail guard computes, under the class
    # of the call that raises it.
    taken = Site(409, "PRECONDITION_FAILED", "PreconditionFailedError", False)
    refused = Site(422, "VALIDATION_FAILED", "ValidationError", False)
    assert taken in sites["alias_taken"]
    assert refused in sites["reads_as_person"] and refused in sites["personal_mailbox"]


def test_a_seeded_row_at_another_status_or_retry_flag_fails(sites: dict[str, set[Site]]) -> None:
    seeded = replace(REFUSALS_BY_REASON["preview_mismatch"], status=400)
    assert row_mismatches((seeded,), sites) == [
        "preview_mismatch: row 400 VALIDATION_FAILED, raised 422 VALIDATION_FAILED by ValidationError"
    ]
    seeded = replace(REFUSALS_BY_REASON["bot_flags_pending"], code="SCHEMA_PENDING")
    assert row_mismatches((seeded,), sites) == [
        "bot_flags_pending: row 503 SCHEMA_PENDING, raised 503 AUTH_UNAVAILABLE by BotFlagsPending"
    ]
    seeded = replace(REFUSALS_BY_REASON["export_running"], retryable=True)
    assert row_mismatches((seeded,), sites) == [
        "export_running: row retryable, raised retryable by no site"
    ]
    seeded = replace(REFUSALS_BY_REASON["bot_flags_pending"], retryable=False)
    assert row_mismatches((seeded,), sites) == [
        "bot_flags_pending: row not retryable, raised retryable by BotFlagsPending"
    ]


def test_a_row_no_error_class_raises_fails(sites: dict[str, set[Site]]) -> None:
    seeded = Refusal("seeded", 403, "AUTH_INSUFFICIENT", retryable=False, next_step="")
    assert row_mismatches((seeded,), sites) == [
        "seeded: row 403 AUTH_INSUFFICIENT, raised by no error class"
    ]
    assert row_mismatches((replace(seeded, oauth="invalid_target"),), sites) == []


def test_a_withheld_reason_has_a_row_only_while_a_call_is_refused_with_it(
    sites: dict[str, set[Site]],
) -> None:
    """A copy of a row that carries items is still refused `derived_from_mirror`, the word
    a stored write names in `withheld`; nothing is refused `per_item_label_too_wide`."""
    assert withheld_mismatches(REFUSALS, sites) == []
    assert any(s.cls == "DerivedFromMirrorError" for s in sites["derived_from_mirror"])
    seeded = replace(REFUSALS_BY_REASON["derived_from_mirror"], reason="per_item_label_too_wide")
    assert withheld_mismatches((*REFUSALS, seeded), sites) == [
        "per_item_label_too_wide: a 200 withheld reason has a refusal row"
    ]
    dropped = tuple(r for r in REFUSALS if r.reason != "derived_from_mirror")
    assert withheld_mismatches(dropped, sites) == [
        "derived_from_mirror: refused with no refusal row"
    ]


def test_an_unmapped_row_fails() -> None:
    seeded = Refusal("seeded", 422, "NOPE", retryable=False, next_step="x.")
    assert unmapped((seeded,)) == [
        "seeded: NOPE is no known code",
        "seeded: ruby maps no class to NOPE",
    ]
    wrong = replace(seeded, code="AUTH_INVALID", sdk_class="LabelRefused")
    with pytest.raises(ValueError, match="seeded: LabelRefused cannot carry code AUTH_INVALID"):
        reason_classes((wrong,))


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


@pytest.mark.parametrize(
    "cause", get_args(get_type_hints(PerItemLabelOverLimitError.__init__)["cause"])
)
def test_an_over_limit_body_keeps_the_step_of_its_cause(cause: str) -> None:
    """The row is keyed by code and reason, never `cause`: the error's own step reaches the
    HTTP body and the MCP text once, and the row's never does."""
    row = REFUSALS_BY_REASON["per_item_label_over_limit"]
    err = PerItemLabelOverLimitError(cause=cause)
    detail = err.to_detail()
    body = classified(detail, err.status_code)
    step = detail["next_step"]
    assert body["next_step"] == step != row.next_step
    assert refusal_text(body) == (
        f"VALIDATION_FAILED (per_item_label_over_limit): {detail['message']} Next: {step}"
    )
    assert not re.search(r"\d", step), cause


def test_an_over_limit_body_without_a_step_gets_a_writes_and_a_shares() -> None:
    row = REFUSALS_BY_REASON["per_item_label_over_limit"]
    body = classified(_body(row, cause="kept_limit"), row.status)
    assert body["next_step"] == row.next_step
    assert "For a write" in row.next_step and "for a share" in row.next_step


def test_a_step_the_message_already_says_is_said_once() -> None:
    err = DisclosureIncompleteError(2)
    body = classified(err.to_detail(), err.status_code)
    assert body["next_step"] == REFUSALS_BY_REASON["disclosure_incomplete"].next_step
    text = refusal_text(body)
    assert text == f"VALIDATION_FAILED (disclosure_incomplete): {body['message']}"
    assert text.endswith(body["next_step"])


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


def test_the_bot_flags_wait_is_in_the_body_and_its_step() -> None:
    """Fails when a bot whose flags this server does not enforce is told to retry shortly
    while `Retry-After` names the wait."""
    error = BotFlagsPending(frozenset({"later"}))
    body = classified(
        {"code": "AUTH_UNAVAILABLE", "message": "m", **unavailable_reason(error)}, 503
    )
    assert body["retry_after_s"] == error.retry_after_s == 30
    assert body["next_step"] == "Retry after 30 seconds."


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
    assert text == f"VALIDATION_FAILED (unknown_field): m Next: {row.next_step}"
    # A step the body sets wins over the row's, and a body with no reason heads with its code.
    own = refusal_text(classified(_body(row, next_step="Do this."), row.status))
    assert own == "VALIDATION_FAILED (unknown_field): m Next: Do this."
    assert refusal_text({"code": "VALIDATION_FAILED", "message": "m"}) == "VALIDATION_FAILED: m"
