"""A namespace's history rules judge a call, and its ledger holds the call's row, only
once a check has admitted the caller on that namespace: the role gate's, or the op's
handler's. For an op whose namespace the role gate does not check, the transports' gate
asks no rule; the handler asks once its own check has admitted the caller, and until then
the call's row is filed under no namespace and keeps no name the call sent or was
answered with.

The real ops run behind the real router and MCP dispatch (`tests.unit.nesting_transports`)
with their own handlers over stand-in stores, and the policy side is real over a stand-in
rule store (`tests.unit.test_policy_row_namespace`). The token reads namespace `n` of org
`o`. The harness keeps each ledger row in a list in place of its delivery, so no reader of
a delivered row runs here."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.code.app import draft_doc, repo_scope
from server.core.errors import register_exception_handler
from server.identity.app import history_policy
from server.identity.store import policy as policy_repo
from server.insights.app import audit as audit_app
from server.insights.app import mentor
from server.observability import event_args
from server.observability.event_args import (
    IDENTIFIER_KEYS,
    IDENTITY_KEYS,
    UNPLACED_ROW_KEYS,
    project_result,
)
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.nesting_transports import wire
from tests.unit.test_ledger_row_handler_namespace import (
    _UNHELD,
    _authz_without_a_store,
    _Directory,
    _tenant,
)
from tests.unit.test_ledger_row_unchecked_namespace import (
    _a_code_namespace,
    _Env,
    _keyed,
    _names,
    _naming,
    _refused,
)
from tests.unit.test_ledger_row_unchecked_namespace import env as env  # the fixture
from tests.unit.test_policy_row_namespace import (
    _BY_KEY,
    _FILE,
    _NEVER,
    _REPO,
    _TRANSPORTS,
    _Answer,
    _by_id,
    _ids,
    _is_refusal,
    _over,
    _refused_row,
    _rule,
    _Rules,
    _Served,
)
from tests.unit.test_policy_row_namespace import rules as rules  # the fixture
from tests.unit.test_policy_row_namespace import served as served  # the fixture

_DRAFT = "code.draft_doc"
_OTHER = {"org": "o", "namespace": "other"}
_LINES = {"path": "src/a.py", "start_line": 1, "end_line": 2}

# Each call to an op whose namespace only its handler checks, by a caller the handler
# does not admit: it names `other`, or a repository whose trunk `other` is, or a decision
# no namespace holds.
_NOT_ADMITTED: dict[str, tuple[str, dict[str, Any]]] = {
    "audit.list": ("audit.list", _OTHER),
    "memory.verify by key": ("memory.verify", {**_OTHER, "memory_key": "k", "agent": "a"}),
    "code.why": ("code.why", {**_OTHER, **_LINES}),
    "code.catch_up": ("code.catch_up", {**_OTHER, "path": "src/a.py"}),
    "code.draft_targets": ("code.draft_targets", _FILE),
    "decision.review": (
        "decision.review",
        {"org": "o", "memory_id": _UNHELD, "namespace": "other", "action": "withdraw"},
    ),
}
_UNADMITTED = _over(sorted(_NOT_ADMITTED), _NOT_ADMITTED)


def _said(answer: _Answer) -> tuple[bool, int | None, dict[str, Any], str]:
    """What the caller was answered, but for the headers."""
    return answer.refused, answer.status, answer.body, answer.text


def _rules_on(rules: _Rules, *namespaces: str, condition: dict[str, Any] | None = None) -> None:
    """Each of `namespaces` of org `o` holds one rule on every op, which denies every call
    unless `condition` says otherwise; no other namespace holds one."""
    rule = _rule() if condition is None else _rule(condition)
    rules.stored = {("o", namespace): [rule] for namespace in namespaces}
    history_policy.invalidate()


@pytest.mark.parametrize(("call", "transport"), _UNADMITTED, ids=_ids(_UNADMITTED))
def test_a_caller_the_handler_does_not_admit_gets_its_answer_whatever_rule_the_namespace_holds(
    served: _Served, rules: _Rules, monkeypatch: pytest.MonkeyPatch, call: str, transport: str
) -> None:
    """Fails when a call to an op whose namespace only its handler checks, by a caller
    the handler does not admit on the namespace the call acts in, is answered otherwise
    with a rule on that namespace and on the deployment's code namespace than with none;
    or when it reads a rule, leaves a decision row, or goes past its handler's check."""
    _a_code_namespace(monkeypatch)
    served.holder = "other"
    op, body = _NOT_ADMITTED[call]
    _rules_on(rules)
    with_no_rule = served.send(transport, op, body)
    _rules_on(rules, "other", "codens")
    assert _said(served.send(transport, op, body)) == _said(with_no_rule)
    assert with_no_rule.body.get("code") != "POLICY_FORBIDDEN"
    assert rules.read == []
    assert rules.decided() == []
    assert served.reached == []


@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("probe_op", ["checks", "unchecked"])
def test_an_op_that_admits_the_caller_on_no_namespace_is_judged_by_none(
    env: _Env, rules: _Rules, probe_op: str, transport: str
) -> None:
    """Fails when a call to an op that skips the role gate's namespace check, whose
    handler admits the caller on no namespace (its check refuses, or it makes none), is
    answered otherwise naming a namespace that holds a denying rule than naming it with
    no rule, or than naming a name no namespace has; or when it reads a rule."""
    op = getattr(env, probe_op)
    sender = _Served(wired=env.wired, rows=env.rows, held=None)
    _rules_on(rules, "other")
    ruled = sender.send(transport, op.name, _naming("other"))
    _rules_on(rules)
    plain = sender.send(transport, op.name, _naming("other"))
    unknown = sender.send(transport, op.name, _naming("no-such-namespace"))
    assert _said(ruled) == _said(plain) == _said(unknown)
    assert not ruled.refused and ruled.body == {"found": probe_op == "unchecked"}
    assert rules.read == []
    assert rules.decided() == []


@dataclasses.dataclass
class _Drafting:
    """`code.draft_doc` behind both transports with its own handler, as far as the read
    of the index: the repository `_REPO` has the trunk `trunk`, the deployment's code
    namespace is `codens`, and the index holds no head, so a call that goes past the
    target check ends 409 `index_not_ready`."""

    served: _Served
    # The namespaces the caller may write, beside what its token admits.
    writes: set[str] = dataclasses.field(default_factory=set)
    # Each role check, each read of a namespace's rules and each step past the target
    # check, in the order the call made them.
    order: list[str] = dataclasses.field(default_factory=list)

    def send(self, transport: str, body: dict[str, Any]) -> _Answer:
        """`body` sent over `transport`: HTTP, the MCP dispatcher, or `POST /mcp`."""
        if transport != "/mcp":
            return self.served.send(transport, _DRAFT, body)
        op = OPERATIONS_BY_NAME[_DRAFT]
        result = self.served.wired.frames(op, body, batch=False).json()["result"]
        content = result.get("structuredContent") or {}
        return _Answer(
            result["isError"], content, content.get("status"), result["content"][0]["text"]
        )


@pytest.fixture
def drafting(monkeypatch: pytest.MonkeyPatch, rules: _Rules) -> _Drafting:
    rows: list[Any] = []
    repository = repo_scope.Repository("r1", _REPO, "trunk")
    cfg = SimpleNamespace(git_remote="", repo=_REPO)
    check, list_rules = authz.check_authorized, policy_repo.list_rules

    async def _ready(*_a: Any, **_k: Any) -> bool:
        return True

    async def _readable(_org: str, *, repo: str, **_: Any) -> Any:
        return repo_scope.ReadableRepository(repository, "trunk", cfg) if repo == _REPO else None

    async def _no_targets(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _no_head(*_a: Any, **_k: Any) -> dict[str, Any]:
        out.order.append("past the target check")
        return {}

    async def _checked(auth: Any, role: Any, org: Any = None, namespace: Any = None) -> None:
        out.order.append(f"role check on {namespace}")
        if namespace not in out.writes:
            await check(auth, role, org=org, namespace=namespace)

    async def _listed(org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        out.order.append(f"rules of {namespace}")
        return await list_rules(org, namespace, **kw)

    _authz_without_a_store(monkeypatch)
    _a_code_namespace(monkeypatch)
    monkeypatch.setattr(authz, "check_authorized", _checked)
    monkeypatch.setattr(policy_repo, "list_rules", _listed)
    monkeypatch.setattr(event_args, "directory", lambda: _Directory())
    monkeypatch.setattr(mentor, "call_hint", lambda *_a, **_k: None)
    monkeypatch.setattr(draft_doc, "require_code_intel", lambda: None)
    monkeypatch.setattr(draft_doc.machines, "fleet_at", _ready)
    monkeypatch.setattr(repo_scope, "readable_repository", _readable)
    monkeypatch.setattr(
        repo_scope, "namespace_repo_tag", lambda _o, ns: "repo:r1" if ns == "trunk" else ""
    )
    monkeypatch.setattr(repo_scope, "anchor_targets", _no_targets)
    monkeypatch.setattr(draft_doc, "index_as_of", _no_head)
    monkeypatch.setattr(draft_doc.document_rules, "review_actor", lambda: "human:alice")
    monkeypatch.setattr(draft_doc, "_model", lambda: None)
    wired = wire(monkeypatch, [OPERATIONS_BY_NAME[_DRAFT]], rows)
    register_exception_handler(wired.app)
    out = _Drafting(served=_Served(wired=wired, rows=rows, held=None))
    return out


_DRAFT_OF = {"org": "o", "repo": _REPO, "path": "svc"}
# The two forms of a draft by a caller who may write neither `other` nor the trunk, each
# with the handler's refusal; the form that names no namespace also runs through
# `POST /mcp`, whose screen refuses a named namespace the caller cannot read.
_NO_WRITER = [
    (transport, named, said)
    for named, said in (
        ("other", "You can't write other: that needs writer."),
        ("", "You can't add documents to acme/app: that needs maintainer."),
    )
    for transport in (*_TRANSPORTS, *(() if named else ("/mcp",)))
]


@pytest.mark.parametrize(
    ("transport", "named", "said"),
    _NO_WRITER,
    ids=[f"{t}-{n or 'trunk'}" for t, n, _ in _NO_WRITER],
)
def test_a_draft_by_a_caller_who_may_not_write_the_target_reads_no_rule(
    drafting: _Drafting, rules: _Rules, transport: str, named: str, said: str
) -> None:
    """Fails when `code.draft_doc` by a caller who may not write the namespace it would
    write to (the one it names, else the repository's trunk) is answered otherwise than
    by its handler's own refusal, with a denying rule on that namespace, on the trunk and
    on the deployment's code namespace as with none; reads a rule; or files its row in a
    namespace or with an argument of the call."""
    body = {**_DRAFT_OF, **({"namespace": named} if named else {})}
    _rules_on(rules)
    with_no_rule = drafting.send(transport, body)
    drafting.served.rows.clear()
    _rules_on(rules, "other", "codens", "trunk")
    answer = drafting.send(transport, body)
    assert _said(answer) == _said(with_no_rule)
    assert answer.refused and answer.status == 403
    assert answer.body["code"] == "AUTH_INSUFFICIENT"
    assert answer.body["message"].startswith(said)
    assert answer.body["namespace"] == (named or "trunk")
    assert rules.read == []
    assert rules.decided() == []
    assert "past the target check" not in drafting.order
    row = drafting.served.row()
    assert (_tenant(row), row.error_code) == (("o", "-"), "AUTH_INSUFFICIENT")
    assert {"path", "repo", "namespace", "error"} & set(row.args) == set()


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_a_draft_is_judged_by_the_namespace_it_writes_to_once_its_writer_check_passed(
    drafting: _Drafting, rules: _Rules, transport: str
) -> None:
    """Fails when `code.draft_doc` into a namespace the caller writes, which holds a
    denying rule, is not refused by that rule; is asked before the handler's writer check
    passed; leaves another decision row than one in that namespace; goes past the target
    check; or files its row outside that namespace. Fails also when a draft that names no
    namespace, by a maintainer of the repository's trunk, is judged by the rules of the
    deployment's code namespace and not by the trunk's."""
    _rules_on(rules, "drafts")
    drafting.writes = {"drafts"}
    answer = drafting.send(transport, {**_DRAFT_OF, "namespace": "drafts"})
    _is_refusal(answer, _DRAFT, transport)
    assert drafting.order == ["role check on drafts", "rules of drafts"]
    assert rules.decided() == [(_DRAFT, "drafts", "deny", True)]
    row = drafting.served.row()
    assert (_tenant(row), row.error_code) == (("o", "drafts"), "POLICY_FORBIDDEN")
    _rules_on(rules, "trunk")
    drafting.writes = {"trunk"}
    drafting.order.clear()
    _is_refusal(drafting.send(transport, _DRAFT_OF), _DRAFT, transport)
    assert drafting.order == ["role check on trunk", "rules of trunk"]
    assert rules.decided()[1:] == [(_DRAFT, "trunk", "deny", True)]
    assert ("o", "codens") not in rules.read
    assert _tenant(drafting.served.row()) == ("o", "trunk")


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_a_draft_no_rule_blocks_is_filed_in_the_namespace_it_writes_to(
    drafting: _Drafting, rules: _Rules, transport: str
) -> None:
    """Fails when the row of `code.draft_doc` into a namespace the caller writes, which
    holds no rule, is filed outside that namespace or without the path the call sent,
    once the handler's writer check passed: here the call ends 409 after the check."""
    _rules_on(rules)
    drafting.writes = {"drafts"}
    answer = drafting.send(transport, {**_DRAFT_OF, "namespace": "drafts"})
    assert answer.refused and answer.body["code"] == "PRECONDITION_FAILED"
    assert answer.body["reason"] == "index_not_ready"
    assert drafting.order == ["role check on drafts", "rules of drafts", "past the target check"]
    assert rules.decided() == []
    row = drafting.served.row()
    assert (_tenant(row), row.error_code) == (("o", "drafts"), "PRECONDITION_FAILED")
    assert row.args["path"] == "svc"


def _role_gate_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The role gate refuses every call."""

    async def _refuse(*_a: Any, **_k: Any) -> None:
        raise PermissionError("role viewer is below the role the op needs")

    monkeypatch.setattr("server.code.app.member_writes.authorize_op", _refuse)


@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("refused_by", ["validation", "the role gate"])
def test_a_call_refused_before_the_gate_admitted_it_names_no_namespace(
    env: _Env, monkeypatch: pytest.MonkeyPatch, refused_by: str, transport: str
) -> None:
    """Fails when the row of a call to an op that names a namespace the role gate does
    not check, refused before the gate admitted it (its body fails validation, or the
    role gate refuses it), is filed in the namespace its body names, or loses the agent
    and user the call sent, the count it sent or the error's class and message, or holds
    the key it sent; or when the row of such a call to an op whose namespace the gate
    checks is filed outside the namespace it names."""
    body = {**_keyed("other"), "user_id": "u9"}
    code = "AUTH_INSUFFICIENT"
    if refused_by == "validation":
        body, code = {**body, "limit": "not-a-number"}, "VALIDATION_FAILED"
    else:
        _role_gate_refuses(monkeypatch)
    row = _refused(env, env.checks, body, transport, code)
    assert (_tenant(row), row.agent, row.user_id) == (("o", "-"), "a", "u9")
    assert row.args["limit"] == str(body["limit"])
    assert row.args["error_class"] and row.args["error"]
    assert _names(row) == []
    gated = _refused(env, env.gated, body, transport, code)
    assert (_tenant(gated), gated.agent, gated.user_id) == (("o", "other"), "a", "u9")


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_a_verify_whose_body_fails_validation_names_no_namespace(
    served: _Served, transport: str
) -> None:
    """Fails when the row of `memory.verify` naming a namespace, whose `memory_key` is
    not a string, is filed in the namespace its body names, loses the agent and user the
    call sent or the validation message, or holds a key."""
    body = {**_OTHER, "memory_key": ["k"], "agent": "a", "user_id": "u9"}
    answer = served.send(transport, "memory.verify", body)
    assert answer.refused and answer.body["code"] == "VALIDATION_FAILED"
    row = served.row()
    assert (_tenant(row), row.agent, row.user_id) == (("o", "-"), "a", "u9")
    assert row.args["error_class"] and "memory_key" in row.args["error"]
    assert _names(row) == []


def test_a_row_no_check_placed_keeps_no_name_of_its_answer() -> None:
    """Fails when `project_result` without names keeps an identifier entry of the answer
    under a key outside `UNPLACED_ROW_KEYS`, or drops one under a key of it; or when with
    names, the default, it keeps another set of entries than every identifier key."""
    for key in sorted(IDENTIFIER_KEYS - IDENTITY_KEYS):
        answer = {key: "canary"}
        named = {k for k, v in project_result(answer, names=True).items() if v == "canary"}
        assert named == {f"out_{key}"}, key
        assert project_result(answer) == project_result(answer, names=True), key
        kept = {k for k, v in project_result(answer, names=False).items() if v == "canary"}
        assert kept == ({f"out_{key}"} if key in UNPLACED_ROW_KEYS else set()), key
    whole = dict.fromkeys(IDENTIFIER_KEYS, "canary")
    held = {
        k.removeprefix("out_")
        for k, v in project_result(whole, names=False).items()
        if v == "canary"
    }
    assert held and held <= UNPLACED_ROW_KEYS


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_the_served_row_of_a_code_read_no_check_placed_holds_no_path(
    served: _Served, rules: _Rules, transport: str
) -> None:
    """Fails when the row of a served `code.why` naming a code namespace its handler did
    not admit the caller on is filed in a namespace, holds the path the answer states, or
    loses the counts of its response."""
    served.holder = "other"
    _rules_on(rules)
    answer = served.send(transport, "code.why", {**_OTHER, **_LINES})
    assert not answer.refused and answer.body["path"] == "src/a.py"
    row = served.row()
    assert (_tenant(row), row.success) == (("o", "-"), True)
    assert "out_path" not in row.args
    assert _names(row) == []
    assert row.args["out_source_bodies"] == "0"


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_a_row_a_check_placed_keeps_its_answers_identifiers(
    served: _Served, rules: _Rules, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the row of a served `memory.verify` by id, which its handler's check
    placed in the namespace that holds the row, loses the id, the version or the content
    hash its answer states."""
    _rules_on(rules)
    op, body = _by_id(served, monkeypatch, "memory.verify")
    answer = served.send(transport, op, body)
    assert not answer.refused
    row = served.row()
    assert (_tenant(row), row.success) == (("o", "n"), True)
    for key in ("memory_id", "version", "content_sha256"):
        assert row.args[f"out_{key}"] == str(answer.body[key]), key


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_a_replayed_verify_by_key_runs_no_handler_and_asks_no_rule(
    served: _Served, rules: _Rules, transport: str
) -> None:
    """Fails when `memory.verify` by key, sent twice with one idempotency key under a
    rule that applies and does not deny, is not served both times, looks the key up
    twice, or leaves a second decision row: the stored answer is replayed with no handler
    run, so no rule is asked for it."""
    _rules_on(rules, "n", condition=_NEVER)
    answers = [
        served.send(transport, "memory.verify", _BY_KEY, key=f"key-{transport}") for _ in range(2)
    ]
    assert [answer.refused for answer in answers] == [False, False]
    assert served.reached == ["source read"]
    assert rules.decided() == [("memory.verify", "n", "allow", False)]


_NAMING_NOTHING: dict[str, tuple[str, dict[str, Any]]] = {
    "code.why": ("code.why", {"org": "o", **_LINES}),
    "code.catch_up": ("code.catch_up", {"org": "o", "path": "src/a.py"}),
    "code.draft_targets": ("code.draft_targets", _FILE),
}
_UNNAMED = _over(sorted(_NAMING_NOTHING), _NAMING_NOTHING)


@pytest.mark.parametrize(("call", "transport"), _UNNAMED, ids=_ids(_UNNAMED))
def test_a_code_read_that_names_nothing_is_judged_in_its_handler_by_the_deployments_code_namespace(
    served: _Served, rules: _Rules, monkeypatch: pytest.MonkeyPatch, call: str, transport: str
) -> None:
    """Fails when `code.why` or `code.catch_up` that names neither a repository nor a
    namespace, or `code.draft_targets` of a repository, on a deployment whose code
    namespace is the trunk the caller reads and holds a denying rule, is not refused by
    that rule; leaves another decision row than one there; reads or serves; files its row
    outside that namespace; or is rendered over MCP without `status` 403 or without the
    code before the message."""
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    op, body = _NAMING_NOTHING[call]
    answer = served.send(transport, op, body)
    _is_refusal(answer, op, transport)
    assert served.reached == []
    assert rules.decided() == [(op, "n", "deny", True)]
    _refused_row(served, op, transport)
    if transport == "mcp":
        assert answer.status == 403
        assert answer.text == f"POLICY_FORBIDDEN: {answer.body['message']}"


def test_a_document_check_of_the_audit_is_refused_by_the_namespaces_rule_and_serves_nothing(
    served: _Served, rules: _Rules, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `audit.list` with `document_source` and `document_day`, by an admin of
    the namespace it names, which holds a denying rule, is not refused by that rule,
    leaves another decision row than one there, or reads or serves a page."""

    async def _removed(*_a: Any, **_k: Any) -> list[str]:
        return ["0" * 64]

    monkeypatch.setattr(audit_app.audit_repo, "removed_on_day", _removed)
    body = {"org": "o", "namespace": "n", "document_source": "notes", "document_day": "2030-01-01"}
    _is_refusal(served.send("http", "audit.list", body), "audit.list", "http")
    assert rules.decided() == [("audit.list", "n", "deny", True)]
    assert served.reached == []
