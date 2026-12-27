"""`loom ontology --scope org` against a fake server: each vocabulary op is sent as its org
op, an action the org scope does not take is refused before any call, `--reach` adds the
REACH column and is refused outside the org scope, an org write prints the lines of its
reach, and in a namespace an org term is hidden and shown, never retired."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_ontology

from tests.unit.test_cli_curator import _wired
from tests.unit.test_cli_ontology import LIST, REGISTER, SET_INHERITED, Server, _term

# The org op each namespace op is sent as, and back.
NAMESPACE_OP = {org: ns for ns, org in cli_ontology.ORG_OPS.items()}
REACH = {
    "namespaces": 3,
    "lines": ["Reaches 3 namespaces; payments keeps its own copy."],
}


class OrgServer(Server):
    """`Server` under the org ops: each answered as its namespace op, the writes with
    `REACH`. Records the op each request named."""

    def __init__(self, *terms: dict[str, Any]) -> None:
        super().__init__(*terms)
        self.ops: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.ops.append(op)
        inner = NAMESPACE_OP.get(op, op)
        response = super().__call__(
            httpx.Request("POST", f"http://example.invalid/v1/{inner}", content=request.content)
        )
        if op not in ("org.register_ontology", "org.set_inherited_ontology"):
            return response
        return httpx.Response(response.status_code, json={**response.json(), "reach": REACH})


@pytest.fixture
def org_wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., OrgServer]:
    def wire(*terms: dict[str, Any]) -> OrgServer:
        return _wired(monkeypatch, tmp_path, OrgServer(*terms))

    return wire


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["ontology", *argv, "--org", "acme", "--namespace", "billing"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


INVOICE = _term(
    "invoice", origin="org", copied_in={"total": 2, "namespaces": []}, hidden_in={"total": 1}
)


def test_the_org_scope_sends_each_op_as_its_org_op(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a command under --scope org reaches a namespace op."""
    server = org_wired(INVOICE)
    assert _run(capsys, "list", "--scope", "org")[0] == 0
    assert _run(capsys, "set", "invoice", "--description", "A bill.", "--scope", "org")[0] == 0
    assert _run(capsys, "retire", "invoice", "--scope", "org", "--apply")[0] == 0
    assert server.ops and all(op.startswith("org.") for op in server.ops)
    assert server.bodies(LIST) and server.bodies(REGISTER)


def test_the_org_set_dry_run_is_the_org_registers_and_prints_its_reach(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the dry run asks the namespace try op, which the org scope has none of,
    or leaves out where the change reaches."""
    server = org_wired(INVOICE)
    code, out, _ = _run(capsys, "set", "invoice", "--description", "A bill.", "--scope", "org")
    assert code == 0
    assert server.bodies(REGISTER)[-1]["dry_run"] is True
    assert REACH["lines"][0] in out.splitlines()


def test_an_org_write_prints_its_reach(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    server = org_wired(INVOICE)
    code, out, _ = _run(
        capsys, "set", "invoice", "--description", "A bill.", "--scope", "org", "--apply"
    )
    assert code == 0 and "dry_run" not in server.bodies(REGISTER)[-1]
    assert out.splitlines()[-1] == REACH["lines"][0]


@pytest.mark.parametrize("action", ["try", "verbs", "stale"])
def test_an_action_the_org_scope_does_not_take_is_refused_before_any_call(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str], action: str
) -> None:
    server = org_wired()
    argv = [action, "--scope", "org"] if action != "try" else [action, "x", "--scope", "org"]
    code, _, err = _run(capsys, *argv)
    assert (code, server.ops) == (2, [])
    assert (
        err == f"loom ontology {action}: {action} reads a namespace; run it without --scope org\n"
    )


def test_reach_adds_its_column_and_needs_the_org_scope(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when --reach is not sent as `with_reach`, when the REACH column leaves out a
    count, or when --reach outside the org scope reaches the server."""
    server = org_wired(INVOICE)
    code, out, _ = _run(capsys, "list", "--scope", "org", "--reach")
    assert code == 0 and server.bodies(LIST)[-1]["with_reach"] is True
    header, row = out.splitlines()[:2]
    assert header.split()[-1] == "REACH" and row.endswith("2 copied, 1 hidden")
    before = len(server.ops)
    code, _, err = _run(capsys, "list", "--reach")
    assert (code, len(server.ops)) == (2, before)
    assert "add --scope org" in err


def test_reach_cell_counts_each_kind_of_reach() -> None:
    assert cli_ontology.reach_cell({}) == "-"
    assert cli_ontology.reach_cell({"shadowed_in": {"total": 4}}) == "4 shadowed"


def test_an_org_term_in_a_namespace_is_hidden_not_retired(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `retire` of an org term in a namespace sends a register, which would
    make a retired copy, rather than naming its hide."""
    server = org_wired(_term("invoice", origin="org", sha256="absent"))
    code, _, err = _run(capsys, "retire", "invoice", "--apply")
    assert code == 1 and server.bodies(REGISTER) == []
    assert err == (
        "loom ontology retire: invoice comes from the org; hide it with "
        "`loom ontology hide invoice --kind entity_type --org acme --namespace billing --apply`\n"
    )


def test_a_word_an_org_term_holds_names_its_hide(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refusal that names an org term as the holder of a word
    (`other_origin: org`) prints no runnable hide, as it prints for a seed relation."""
    server = org_wired(_term("vendor"))
    detail = {
        "code": "VALIDATION_FAILED",
        "message": "Not registered: alias bill is already an alias of entity type invoice.",
        "reason": "alias_taken",
        "field": "aliases[0]",
        "alias": "bill",
        "other_kind": "entity_type",
        "other": "invoice",
        "other_origin": "org",
    }
    server.refusal = (422, {"detail": detail})
    code, _, err = _run(capsys, "set", "vendor", "--add-alias", "bill", "--apply")
    assert code == 1
    assert (
        "hide invoice with `loom ontology hide invoice --kind entity_type --org acme "
        "--namespace billing --apply`"
    ) in err


def test_follow_of_an_org_copy_names_the_org(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    server = org_wired(_term("invoice", origin="org", copy_of="org"))
    code, out, _ = _run(capsys, "follow", "invoice", "--apply")
    assert (code, out) == (0, "billing follows the org's invoice again.\n")
    assert server.bodies(SET_INHERITED)[-1]["action"] == "follow"


def test_set_of_an_org_term_in_a_namespace_keeps_its_status(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `set` sends an org term's status back, which the register reads as a
    choice to copy it."""
    server = org_wired(_term("invoice", origin="org", sha256="absent"))
    assert _run(capsys, "set", "invoice", "--usage-notes", "Use for bills.", "--apply")[0] == 0
    assert "status" not in server.bodies(REGISTER)[-1]


def test_a_server_without_the_org_ops_is_said_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a server a release behind answers the org scope with a bare 404."""

    def older(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    _wired(monkeypatch, tmp_path, older)
    code, _, err = _run(capsys, "list", "--scope", "org")
    assert (code, err) == (
        1,
        "loom ontology list: this server does not keep org terms yet; try again after the "
        "upgrade\n",
    )


def test_inherit_memory_facts_at_the_org_scope_is_refused_before_any_call(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the CLI sends `inherit_memory_facts` to the org op, which leaves it out:
    the org layer has only the seed's default to inherit."""
    server = org_wired(_term("caused_by", kind="relation_verb", origin="seed"))
    argv = ["set", "caused_by", "--inherit-memory-facts", "--scope", "org", "--apply"]
    code, _, err = _run(capsys, *argv)
    assert (code, server.bodies(SET_INHERITED)) == (2, [])
    assert err == (
        "loom ontology set: the org layer inherits from the seed alone; use --no-memory-facts\n"
    )


def test_an_unknown_name_at_the_org_scope_names_the_org(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    org_wired(INVOICE)
    code, _, err = _run(capsys, "show", "receipt", "--scope", "org")
    assert (code, err) == (1, "loom ontology show: no term receipt in org acme\n")


def test_accept_of_a_term_pending_at_the_org_is_refused_in_a_namespace(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `accept` in a namespace plans a term the org has not accepted, whose
    document would store a copy of it there."""
    server = org_wired(_term("invoice", origin="org", status="pending", sha256="absent"))
    code, _, err = _run(capsys, "accept", "invoice", "--apply")
    assert code == 1
    assert not [op for op in server.ops if "plan" in op or "apply" in op or "export" in op]
    assert err == (
        "loom ontology accept: invoice is pending at org acme; an org admin accepts it "
        "(loom ontology accept invoice --org acme --scope org)\n"
    )


def test_a_namespace_change_of_an_org_term_sends_the_org_digest_it_read(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `set` or `hide` of an org term leaves out the org's digest it read, so an
    org change after the read would make the save a copy unseen; or when the org scope,
    which inherits only the seed, sends one."""
    server = org_wired(
        _term("invoice", origin="org", sha256="absent", inherited_sha256="f" * 64),
        _term("receipt", origin="org", sha256="absent", inherited_sha256=None),
    )
    assert _run(capsys, "set", "invoice", "--usage-notes", "Bills.", "--apply")[0] == 0
    assert server.bodies(REGISTER)[-1]["if_match_inherited_sha256"] == "f" * 64
    assert _run(capsys, "hide", "receipt", "--apply")[0] == 0
    assert server.bodies(SET_INHERITED)[-1]["if_match_inherited_sha256"] == "absent"
    assert (
        _run(capsys, "set", "invoice", "--description", "A bill.", "--scope", "org", "--apply")[0]
        == 0
    )
    assert "if_match_inherited_sha256" not in server.bodies(REGISTER)[-1]


def test_inherit_memory_facts_names_the_org_where_its_layer_sets_the_relation(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a namespace's `--inherit-memory-facts` of a seed relation the org layer
    holds a row of says the use comes from the seed: the org's row chooses it."""
    org_wired(
        _term(
            "caused_by",
            kind="relation_verb",
            origin="seed",
            memory_facts=False,
            memory_facts_own=True,
            sha256="a" * 64,
            inherited_sha256="b" * 64,
        ),
        _term("blocks", kind="relation_verb", origin="seed", memory_facts_own=True),
    )
    code, out, _ = _run(capsys, "set", "caused_by", "--inherit-memory-facts", "--apply")
    assert (code, out) == (0, "billing takes caused_by's memory-facts use from org acme again.\n")
    code, out, _ = _run(capsys, "set", "blocks", "--inherit-memory-facts", "--apply")
    assert (code, out) == (0, "billing takes blocks's memory-facts use from the seed again.\n")


def test_restore_of_a_term_the_org_retired_makes_it_the_namespaces_own(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `restore` of a follow the org retired names `unhide`, which the server
    refuses on a follow (`not_hidden`), rather than registering the term as billing's own."""
    retired = _term(
        "invoice",
        origin="org",
        status="tombstoned",
        off_at_org="retired",
        description="A bill.",
        sha256="a" * 64,
        inherited_sha256="b" * 64,
    )
    server = org_wired(retired)
    code, out, _ = _run(capsys, "restore", "invoice", "--apply")
    assert (code, out) == (0, "invoice is billing's own term now.\n")
    body = server.bodies(REGISTER)[-1]
    assert (body["status"], body["description"]) == ("accepted", "A bill.")
    assert (body["if_match_sha256"], body["if_match_inherited_sha256"]) == ("a" * 64, "b" * 64)


def test_restore_of_a_seed_relation_the_org_hid_names_the_org_admins_unhide(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    server = org_wired(
        _term(
            "caused_by",
            kind="relation_verb",
            origin="seed",
            status="tombstoned",
            off_at_org="hidden",
        )
    )
    code, _, err = _run(capsys, "restore", "caused_by", "--apply")
    assert (code, server.bodies(REGISTER)) == (1, [])
    assert err == (
        "loom ontology restore: caused_by is hidden at org acme; an org admin shows it with "
        "`loom ontology unhide caused_by --scope org`\n"
    )


@pytest.mark.parametrize("served", ["namespace.list_ontology", "org.list_ontology"])
def test_an_unread_files_entry_of_either_scope_reads_as_unread(served: str) -> None:
    """Fails when `applied --scope org` reads the org op's unread files as nothing
    recorded, which a CI run would then take as no base."""
    answer = {"degraded": [f"{served}: files_unread (TimeoutError)"]}
    assert cli_ontology._files_unread(answer, cli_ontology.LIST_OP)
    assert not cli_ontology._files_unread({"degraded": []}, cli_ontology.LIST_OP)
