"""The surface census of the ops being added and of the existing ops whose surface changes.

`tests/unit/new_op_roles.json` holds one row for every op of `CENSUS_OPS` the registry
serves, sorted by op: its role, the scope of the callers its handler admits, whether it
reads, whether an org-wide id alone addresses it, its MCP placement (a curated roster,
`loom_op`, or hidden), its dashboard placement (a call site, the name of a reason constant
of `server/operations/dashboard.py`, or `named` for an existing op's literal reason), its
feature page and whether it is new. These tests hold each column equal to what the server
declares and require an out-of-reach case for a new op that reads or that an id alone
addresses. `tests/integration/test_new_op_roles.py` sends each row a call from below its
role and from outside its scope, and `tests/unit/test_where_to_use_it.py` reads each row's
feature page.

A hidden op's MCP refusal is built by `person_decision`, `operator_read` or
`_credential_instead` (`server/transport/mcp_op.py`), never written by hand: every refusal
that opens as one of them ends as they end, and a person's decision or an operator's read
names a command after its place. The op reference and `loom call <op> --help` print an op's
contract words, from one rule held twice (the SDK imports nothing of the server).
"""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path
from typing import Any, Literal

import pytest
from loom import cli
from loom.ops import OPS

from scripts.codegen import docs_reference
from scripts.codegen.op_reach_census import dashboard_violations
from server.operations import dashboard
from server.operations.base import Operation
from server.operations.dashboard import NOT_IN_DASHBOARD, NOT_YET_IN_DASHBOARD, SERVER_PAGE
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS, ASSISTANT_TOOLSET, op_toolsets
from server.transport.mcp_op import (
    _CREDENTIAL_INPUT,
    _INSTEAD,
    _NO_WORKAROUND,
    _TELL_THE_USER,
    OPERATOR_READ,
    PERSON_DECISION,
    operator_read,
    person_decision,
)

ROOT = Path(__file__).resolve().parents[2]
CENSUS = ROOT / "tests" / "unit" / "new_op_roles.json"
ROWS: list[dict[str, Any]] = json.loads(CENSUS.read_text(encoding="utf-8"))

# Every op the census covers: an op being added (`new`), or an existing op whose fields,
# placement or meaning change (`changed`). A registered op of this table needs a row, and a
# row needs an op of it. A change to another op of a group (a memory read, a tracker read,
# a content write) adds the op here with its row.
CENSUS_OPS: dict[str, Literal["new", "changed"]] = {
    **dict.fromkeys(
        (
            "assistant.feedback.close",
            "assistant.feedback.list",
            "assistant.feedback.submit",
            "audit.reads",
            "collection.settings_set",
            "compliance.export",
            "content.screen",
            "content.screen_terms.list",
            "content.screen_terms.set",
            "credentials.list",
            "delegation.admin_consent.list",
            "delegation.admin_consent.revoke",
            "delegation.admin_consent.set",
            "delegation.consent_link",
            "delegation.grant",
            "delegation.list",
            "delegation.revoke",
            "entity.suggestions",
            "governance.declassify",
            "governance.labelled_list",
            "identity.members_in",
            "knowledge.access.explain",
            "knowledge.catalog",
            "knowledge.composite.approve",
            "knowledge.composite.list",
            "knowledge.composite.remove",
            "knowledge.composite.set",
            "knowledge.ingest_retry",
            "knowledge.links.audit",
            "knowledge.links.confirm",
            "knowledge.source.held",
            "knowledge.source.import_archive",
            "knowledge.source.list_org",
            "knowledge.source.locate",
            "knowledge.source.worker.put_batch",
            "knowledge.source.worker.put_identities",
            "knowledge.source.worker.renew",
            "knowledge.vector_search_report",
            "live.catalogue.confirm",
            "live.query",
            "live.source.add",
            "live.source.approve",
            "live.source.check",
            "live.source.list",
            "live.source.remove",
            "live.source.rotate",
            "live.source.set_spec",
            "tracker.source.set_audience",
        ),
        "new",
    ),
    **dict.fromkeys(
        (
            "assistant.ask",
            "code.repo.add_branch",
            "code.repo.set_access",
            "code.repo.set_documents",
            "code.repos",
            "context.pack",
            "cost.budget_status",
            "cost.summary",
            "entity.decide",
            "erasure.export",
            "erasure.list",
            "erasure.request",
            "erasure.speaker_preview",
            "erasure.status",
            "erasure.suppressions_list",
            "erasure.suppressions_remove",
            "grants.create",
            "grants.revoke",
            "insights.query",
            "knowledge.bulk_add",
            "knowledge.citations.check",
            "knowledge.get",
            "knowledge.ingest",
            "knowledge.list",
            "knowledge.query",
            "knowledge.query_history.add",
            "knowledge.reports.request_removal",
            "knowledge.search",
            "knowledge.source.add",
            "knowledge.source.check",
            "knowledge.source.exclude",
            "knowledge.source.inspect",
            "knowledge.source.list",
            "knowledge.source.push_configure",
            "knowledge.source.push_confirm",
            "knowledge.source.remove",
            "knowledge.source.rotate",
            "knowledge.source.set_rules",
            "knowledge.source.sync_now",
            "knowledge.source.update",
            "knowledge.source.worker.claim",
            "knowledge.source.worker.commit",
            "knowledge.source.worker.put",
            "knowledge.source.worker_approve",
            "knowledge.source.worker_assign",
            "knowledge.source.worker_profiles",
            "knowledge.suites.publish",
            "knowledge.upsert",
            "knowledge.vector_search_set",
            "knowledge.vector_search_status",
            "memory.search",
            "memory_schema.register",
            "namespace.register",
            "namespace.register_ontology",
            "namespace.worklist",
            "ops.capabilities",
            "org.issuers.set",
            "org.sso.set",
            "search.query",
            "tracker.contract",
            "tracker.source.add",
            "tracker.source.inspect",
            "tracker.source.rotate",
        ),
        "changed",
    ),
}

COLUMNS = (
    "op",
    "required_role",
    "scope",
    "reads",
    "id_addressed",
    "mcp",
    "dashboard",
    "doc_page",
    "kind",
)
ROLES = ("viewer", "writer", "admin", "org_admin", "platform_admin")
SCOPES = ("namespace", "org", "deployment", "worker", "bot")
PLACEMENTS = ("roster", "loom_op", "hidden")

# The openings of a built refusal, and how every one ends. The credential refusal names
# where the user sets the credential, and no command.
_CREDENTIAL_OPENING = f"{_CREDENTIAL_INPUT}; "
_OPENINGS = (f"{OPERATOR_READ}, ", f"{PERSON_DECISION}: ", _CREDENTIAL_OPENING)
_ENDING = f". {_TELL_THE_USER}"

# A leakage case of an op, as `tests/integration/` names it.
_LEAKAGE_CASE = re.compile(r"^(?:async )?def (test_\w+_out_of_reach_answers_as_missing)\(", re.M)


def _op(row: dict[str, Any]) -> Operation:
    return OPERATIONS_BY_NAME[row["op"]]


def _ids(rows: list[dict[str, Any]]) -> list[str]:
    return [row["op"] for row in rows]


def _registered() -> list[dict[str, Any]]:
    """The rows whose op the registry serves; a row for any other fails the first test."""
    return [row for row in ROWS if row["op"] in OPERATIONS_BY_NAME]


def reason_constants() -> dict[str, str]:
    """The reason constants of `server/operations/dashboard.py`, by name."""
    return {
        name: value
        for name, value in vars(dashboard).items()
        if name.isupper() and isinstance(value, str)
    }


def placement(name: str) -> str:
    """'hidden' for an op in `_MCP_HIDDEN_OPS`; 'roster' when a curated toolset lists it
    (the `all` and `assistant` listings are not rosters); else 'loom_op'."""
    if name in _MCP_HIDDEN_OPS:
        return "hidden"
    return "roster" if set(op_toolsets(name)) - {"all", ASSISTANT_TOOLSET} else "loom_op"


def dashboard_value(called: bool, reason: str | None) -> str:
    """'call_site' for an op the dashboard calls; else the name of the reason constant the
    op's `NOT_IN_DASHBOARD` reason is, or opens with before a ':' or ';'; else 'named'."""
    if called:
        return "call_site"
    for name, text in reason_constants().items():
        if reason == text or (reason or "").startswith((f"{text}:", f"{text};")):
            return name
    return "named"


def interim_tail(reason: str) -> str:
    """The text after `NOT_YET_IN_DASHBOARD` and its ':' or ';': the control that will
    call the op."""
    return reason[len(NOT_YET_IN_DASHBOARD) + 1 :].strip()


def dashboard_problems(row: dict[str, Any], called: bool, reason: str | None) -> list[str]:
    """How `row`'s dashboard column disagrees with the op's placement, or breaks its rule."""
    value = dashboard_value(called, reason)
    out: list[str] = []
    if row["dashboard"] != value:
        out.append(
            f"the dashboard column says {row['dashboard']!r}; the op's placement is {value!r}"
        )
    if row["kind"] == "new" and value == "named":
        out.append(
            "a new op's NOT_IN_DASHBOARD reason opens with a reason constant of "
            "server/operations/dashboard.py, then ':' or ';'"
        )
    if value == "NOT_YET_IN_DASHBOARD" and not interim_tail(reason or ""):
        out.append("NOT_YET_IN_DASHBOARD is followed by the control that will call the op")
    return out


def refusal_problems(text: str, *, new: bool) -> list[str]:
    """How a hidden op's MCP refusal breaks the one form the three builders render. A new op's
    text opens with one of their openings; any text that does ends with the same tail and
    holds its place between them, and a person's decision or an operator's read names a
    command after the place."""
    opening = next((o for o in _OPENINGS if text.startswith(o)), None)
    if opening is None:
        return (
            ["build it with person_decision, operator_read or _credential_instead"] if new else []
        )
    if not text.endswith(_ENDING):
        return [f"a built refusal ends {_ENDING!r}: build it, do not write it by hand"]
    middle = text[len(opening) : -len(_ENDING)]
    if not middle.strip():
        return ["a built refusal names where the user does it"]
    if opening != _CREDENTIAL_OPENING and ", or " not in middle:
        return [
            "a person's decision or an operator's read names the place, then ', or ', the command"
        ]
    return []


@cache
def leakage_cases(root: Path = ROOT / "tests" / "integration") -> frozenset[str]:
    """The out-of-reach cases the integration tests define, by function name."""
    return frozenset(
        name for path in root.rglob("*.py") for name in _LEAKAGE_CASE.findall(path.read_text())
    )


def leakage_case(op: str) -> str:
    """The name of `op`'s out-of-reach case."""
    return f"test_{op.replace('.', '_')}_out_of_reach_answers_as_missing"


def missing_leakage_case(row: dict[str, Any], cases: frozenset[str]) -> str | None:
    """The out-of-reach case a new row that reads, or that an org-wide id addresses, lacks;
    None when it has one or needs none. The `reads` column decides, whatever the role: an
    admin's read and an audited read need a case as a viewer's does."""
    if row["kind"] != "new" or not (row["reads"] or row["id_addressed"]):
        return None
    case = leakage_case(row["op"])
    return None if case in cases else case


def test_each_row_has_the_census_columns_in_op_order() -> None:
    assert _ids(ROWS) == sorted(_ids(ROWS)), "keep tests/unit/new_op_roles.json sorted by op"
    for row in ROWS:
        assert tuple(row) == COLUMNS, (row.get("op"), tuple(row))
        assert row["required_role"] in ROLES and row["scope"] in SCOPES, row
        assert row["mcp"] in PLACEMENTS and row["kind"] in ("new", "changed"), row
        assert isinstance(row["reads"], bool) and isinstance(row["id_addressed"], bool), row
        assert row["doc_page"] is None or isinstance(row["doc_page"], str), row


def test_every_present_census_op_has_one_row_and_no_row_is_a_stray() -> None:
    names = _ids(ROWS)
    assert not sorted({n for n in names if names.count(n) > 1}), "an op has two rows"
    missing = sorted(n for n in CENSUS_OPS if n in OPERATIONS_BY_NAME and n not in names)
    assert not missing, f"add each op's row to {CENSUS.name}: {missing}"
    strays = sorted(n for n in names if n not in CENSUS_OPS or n not in OPERATIONS_BY_NAME)
    assert not strays, f"a row names an op that is not registered or not in CENSUS_OPS: {strays}"
    kinds = sorted(r["op"] for r in ROWS if r["kind"] != CENSUS_OPS[r["op"]])
    assert not kinds, f"the kind column differs from CENSUS_OPS: {kinds}"


@pytest.mark.parametrize("row", _registered(), ids=_ids(_registered()))
def test_the_role_is_the_registrys_and_the_sdks(row: dict[str, Any]) -> None:
    """The SDK's table is what `loom call --list` prints with no server."""
    assert row["required_role"] == _op(row).required_role.name.lower() == OPS[row["op"]].role


@pytest.mark.parametrize("row", _registered(), ids=_ids(_registered()))
def test_the_scope_matches_the_ops_flags(row: dict[str, Any]) -> None:
    """`deployment` is an op the gate checks no namespace of, for any caller the deployment
    admits; `org` is one whose handler authorizes the caller in its own org (it skips the
    namespace check, and may also be deployment-scoped, as `namespace.register` is);
    `namespace` is gated on the namespace it names."""
    op, scope = _op(row), row["scope"]
    assert scope != "deployment" or op.deployment_scoped, f"{op.name} is not deployment-scoped"
    assert not op.deployment_scoped or scope in ("deployment", "org"), (
        f"{op.name} is deployment-scoped: its scope is deployment, or org"
    )
    assert scope != "namespace" or not op.skip_namespace_authz, f"{op.name} skips the check"
    assert scope != "org" or op.skip_namespace_authz, f"{op.name} is gated on a namespace"


@pytest.mark.parametrize("row", _registered(), ids=_ids(_registered()))
def test_the_reads_column_agrees_with_the_registry(row: dict[str, Any]) -> None:
    """The registry tells a read only of a viewer op that is idempotent, unaudited and not
    marked `writes`, and a write only of an op marked `writes`; the row decides the rest."""
    op = _op(row)
    assert row["reads"] or not op.read_only, f"{op.name} is read-only: it reads"
    assert not (row["reads"] and op.writes), f"{op.name} is marked writes: it does not read"


@pytest.mark.parametrize("row", _registered(), ids=_ids(_registered()))
def test_id_addressed_rows_are_row_scoped(row: dict[str, Any]) -> None:
    op = _op(row)
    assert not row["id_addressed"] or op.row_scoped or op.skip_namespace_authz, op.name


@pytest.mark.parametrize("row", _registered(), ids=_ids(_registered()))
def test_the_mcp_placement_is_the_toolsets(row: dict[str, Any]) -> None:
    assert row["mcp"] == placement(row["op"])
    if row["mcp"] == "hidden":
        problems = refusal_problems(_INSTEAD.get(row["op"], ""), new=row["kind"] == "new")
        assert not problems, (row["op"], problems)


def test_every_built_refusal_keeps_the_one_form() -> None:
    """Any hidden op's refusal, in the census or not, that opens as a built one."""
    broken = {name: refusal_problems(text, new=False) for name, text in _INSTEAD.items()}
    assert not {name: p for name, p in broken.items() if p}


def test_the_refusal_builders_render_one_form_and_name_no_op() -> None:
    assert person_decision("in the dashboard's X", "`loom x`") == (
        f"{PERSON_DECISION}: in the dashboard's X, or `loom x`. Tell the user. {_NO_WORKAROUND}"
    )
    assert operator_read("in the dashboard's X", "`loom x`") == (
        f"{OPERATOR_READ}, in the dashboard's X, or `loom x`. Tell the user. {_NO_WORKAROUND}"
    )
    for build in (person_decision, operator_read):
        for command in ("loom call memory.set", "the `loom_memory_set` tool"):
            with pytest.raises(ValueError, match="names"):
                build("on the dashboard's page", command)


def test_a_hand_written_refusal_fails_the_form() -> None:
    """A text that opens as a built refusal and ends otherwise, holds no place, or names no
    command; and a new hidden op's text that opens as none of them."""
    assert refusal_problems(f"{PERSON_DECISION}: on the page. Tell the user.", new=False)
    assert refusal_problems(f"{PERSON_DECISION}: {_ENDING}", new=False)
    assert refusal_problems(f"{OPERATOR_READ}, on the dashboard's page{_ENDING}", new=False)
    assert refusal_problems("only an admin reads this: tell the user", new=True)
    assert not refusal_problems("only an admin reads this: tell the user", new=False)


@pytest.mark.parametrize("row", _registered(), ids=_ids(_registered()))
def test_the_dashboard_placement_is_the_census(row: dict[str, Any]) -> None:
    op = _op(row)
    problems = dashboard_problems(row, "dashboard" in op.reach, NOT_IN_DASHBOARD.get(op.name))
    assert not problems, (op.name, problems)


def test_the_dashboard_census_holds_for_every_row() -> None:
    """Each row's op is on the dashboard or says why not, never both."""
    names = {row["op"] for row in ROWS}
    broken = [v for v in dashboard_violations(list(ALL_OPERATIONS)) if v.split(":")[0] in names]
    assert not broken


def test_the_reason_constants_read_as_their_names() -> None:
    new = {"op": "probe.op", "kind": "new", "dashboard": "NOT_YET_IN_DASHBOARD"}
    interim = f"{NOT_YET_IN_DASHBOARD}: the Library → Sources import job panel"
    assert dashboard_value(False, f"{SERVER_PAGE}: the sign-in consent page") == "SERVER_PAGE"
    assert dashboard_value(False, interim) == "NOT_YET_IN_DASHBOARD"
    assert not dashboard_problems(new, False, interim)
    assert dashboard_problems(new, False, NOT_YET_IN_DASHBOARD)
    assert dashboard_value(False, "a reason of its own") == "named"
    assert dashboard_problems({**new, "dashboard": "named"}, False, "a reason of its own")
    assert not dashboard_problems({**new, "kind": "changed", "dashboard": "named"}, False, "x")
    credential = f"{_CREDENTIAL_INPUT}; the user sets it in X{_ENDING}"
    assert not refusal_problems(credential, new=True)
    assert refusal_problems(_CREDENTIAL_INPUT, new=True)


@pytest.mark.parametrize("row", ROWS, ids=_ids(ROWS))
def test_a_new_row_names_its_feature_page(row: dict[str, Any]) -> None:
    page = row["doc_page"]
    assert page is not None or row["kind"] == "changed", f"{row['op']}: name its feature page"
    assert page is None or (ROOT / page).is_file(), f"{row['op']}: {page} does not exist"


@pytest.mark.parametrize("row", ROWS, ids=_ids(ROWS))
def test_a_new_read_or_id_addressed_row_has_its_leakage_case(row: dict[str, Any]) -> None:
    """A new op that reads, or that an org-wide id addresses, has an out-of-reach case under
    tests/integration/: the answer for a row out of reach is the answer for a missing one."""
    case = missing_leakage_case(row, leakage_cases())
    assert case is None, f"add {case} under tests/integration/"


def test_the_leakage_scan_finds_a_case(tmp_path: Path) -> None:
    (tmp_path / "test_x.py").write_text(
        "async def test_x_y_out_of_reach_answers_as_missing(c):\n    pass\n"
        "def helper_out_of_reach_answers_as_missing():\n    pass\n"
    )
    assert leakage_cases(tmp_path) == {"test_x_y_out_of_reach_answers_as_missing"}


def test_an_admin_read_or_an_id_addressed_write_needs_its_leakage_case() -> None:
    """Over probe rows: the gate reads the row's columns, not the op's role."""
    base: dict[str, Any] = {"required_role": "admin", "id_addressed": False, "kind": "new"}
    admin_read = {**base, "op": "probe.audit_read", "reads": True}
    by_id_write = {**base, "op": "probe.by_id", "reads": False, "id_addressed": True}
    for row in (admin_read, by_id_write):
        case = leakage_case(row["op"])
        assert missing_leakage_case(row, frozenset()) == case
        assert missing_leakage_case(row, frozenset({case})) is None
        assert missing_leakage_case({**row, "kind": "changed"}, frozenset()) is None
    write = {**base, "op": "probe.write", "reads": False}
    assert missing_leakage_case(write, frozenset()) is None


@pytest.mark.parametrize("row", _registered(), ids=_ids(_registered()))
def test_help_prints_the_role_and_the_contract(row: dict[str, Any]) -> None:
    """Offline from the SDK's table and online from the op reference the server serves:
    the role and the contract words, never `contract 0`."""
    name, op, spec = row["op"], _op(row), OPS[row["op"]]
    assert spec.contract == op.contract
    words = cli.contract_words(spec.contract, spec.maturity)
    offline = cli._offline_help(name).splitlines()[1]
    assert f"(role {row['required_role']}, " in offline and offline.endswith(f", {words})")
    page, _ = cli._reference(name)
    text = (ROOT / "docs" / page).read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith(f"`POST /v1/{name}` · "))
    assert f" · role `{row['required_role']}` · " in line and line.endswith(f" · {words}")
    assert "contract 0" not in offline + line


@pytest.mark.parametrize(
    ("contract", "maturity", "words"),
    [
        (0, "experimental", "experimental"),
        (2, "stable", "contract 2 (stable)"),
        (3, "deprecated", "contract 3 (deprecated)"),
    ],
)
def test_the_two_contract_word_rules_agree(contract: int, maturity: str, words: str) -> None:
    assert cli.contract_words(contract, maturity) == words
    assert docs_reference.contract_words(contract, maturity) == words
