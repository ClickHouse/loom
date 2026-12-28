"""`loom ontology --scope org` against a fake server: each vocabulary op is sent as its org
op, an action the org scope does not take is refused before any call, `--reach` adds the
REACH column and is refused outside the org scope, each org dry run and plan print the
lines of its reach, a plan's under each row too, and in a namespace an org term is hidden
and shown, never retired."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_ontology
from loom.cli_apply import APPLY_HINT

from tests.unit import test_cli_ontology_files as files
from tests.unit.test_cli_curator import _wired
from tests.unit.test_cli_ontology import BLOCKS, LIST, REGISTER, SET_INHERITED, TRY, Server, _term

# The org op each namespace op is sent as, and back.
NAMESPACE_OP = {org: ns for ns, org in cli_ontology.ORG_OPS.items()}
REACH = {
    "namespaces": 3,
    "lines": ["Reaches 3 namespaces; payments keeps its own copy."],
}


def _as_namespace_request(ops: list[str], request: httpx.Request) -> tuple[str, httpx.Request]:
    """The org op `request` names, recorded in `ops`, and the request sent as its
    namespace op, which the namespace fakes answer."""
    op = request.url.path.removeprefix("/v1/")
    ops.append(op)
    inner = NAMESPACE_OP.get(op, op)
    return op, httpx.Request("POST", f"http://example.invalid/v1/{inner}", content=request.content)


class OrgServer(Server):
    """`Server` under the org ops: each answered as its namespace op, a register or
    set_inherited dry run with `REACH`, as the org handlers answer `reach` on a dry run
    alone. Records the op each request named."""

    def __init__(self, *terms: dict[str, Any]) -> None:
        super().__init__(*terms)
        self.ops: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op, inner = _as_namespace_request(self.ops, request)
        response = super().__call__(inner)
        reached = op in ("org.register_ontology", "org.set_inherited_ontology")
        if not (reached and response.is_success and json.loads(request.content).get("dry_run")):
            return response
        return httpx.Response(200, json={**response.json(), "reach": REACH})


@pytest.fixture
def org_wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., OrgServer]:
    def wire(*terms: dict[str, Any]) -> OrgServer:
        return _wired(monkeypatch, tmp_path, OrgServer(*terms))

    return wire


class OrgFileServer(files.Server):
    """The plan, apply, list and export of `files.Server`, sent as the org ops. Records
    the op each request named."""

    def __init__(self) -> None:
        super().__init__()
        self.ops: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        return super().__call__(_as_namespace_request(self.ops, request)[1])


@pytest.fixture
def org_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> OrgFileServer:
    return _wired(monkeypatch, tmp_path, OrgFileServer())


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


def test_the_org_set_dry_run_refuses_with_the_commands_apply_prints(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an org `set` without --apply prints the register's own refusal text in
    place of the CLI's commands: the subtypes flags of a type with subtypes, and the `show`
    of a term changed after it was read."""
    server = org_wired(INVOICE)
    text = "Not registered: invoice is the parent type of bill; choose another ..."
    detail = {"code": "VALIDATION_FAILED", "reason": "type_has_children", "message": text}
    server.refusal = (422, {"detail": detail | {"children": ["bill"]}})
    code, out, err = _run(capsys, "set", "invoice", "--status", "retired", "--scope", "org")
    assert (code, out) == (1, "")
    assert server.bodies(REGISTER)[-1]["dry_run"] is True
    assert (
        "retire them with it, `loom ontology retire invoice --with-subtypes --apply --org acme "
        "--scope org`, or make them top-level first, `loom ontology retire invoice "
        "--detach-subtypes --apply --org acme --scope org`"
    ) in err
    moved = {"code": "PRECONDITION_FAILED", "reason": "ontology_entry_moved", "message": "x"}
    server.refusal = (409, {"detail": moved | {"changed_by": "ann@example.com"}})
    code, out, err = _run(capsys, "set", "invoice", "--description", "A bill.", "--scope", "org")
    assert (code, out) == (1, "")
    assert err == (
        "loom ontology set: invoice changed in org acme after it was read (ann@example.com); "
        "read it with `loom ontology show invoice --kind entity_type --org acme --scope org`, "
        "then run this command again\n"
    )


def test_an_org_write_prints_what_it_saved_and_no_reach(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an org write asks a dry run, or prints more than the term it saved: the
    org register and set_inherited answer no reach on a write."""
    server = org_wired(INVOICE, BLOCKS)
    code, out, _ = _run(
        capsys, "set", "invoice", "--description", "A bill.", "--scope", "org", "--apply"
    )
    assert code == 0 and "dry_run" not in server.bodies(REGISTER)[-1]
    assert out == "Registered entity type invoice (accepted).\n"
    code, out, _ = _run(capsys, "hide", "blocks", "--scope", "org", "--apply")
    assert code == 0 and "dry_run" not in server.bodies(SET_INHERITED)[-1]
    assert out == "Hid blocks in org acme.\n"


@pytest.mark.parametrize(
    ("argv", "action"),
    [
        (["hide", "blocks"], "hide"),
        (["unhide", "blocks"], "show"),
        (["follow", "blocks"], "follow"),
        (["set", "blocks", "--memory-facts"], "use_for_memory_facts"),
        (["set", "blocks", "--no-memory-facts"], "stop_using_for_memory_facts"),
    ],
)
def test_an_org_set_inherited_dry_run_prints_its_reach_before_the_hint(
    org_wired: Callable[..., OrgServer],
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    action: str,
) -> None:
    """Fails when an org hide, unhide, follow or memory-facts change says what it would do
    but not which namespaces it reaches, or when --json prints more than the answer."""
    server = org_wired(BLOCKS)
    code, out, err = _run(capsys, *argv, "--scope", "org")
    assert (code, err) == (0, "")
    assert out.splitlines() == [server.consequence, *REACH["lines"], APPLY_HINT]
    body = server.bodies(SET_INHERITED)[-1]
    assert (body["action"], body["dry_run"]) == (action, True)
    code, out, _ = _run(capsys, *argv, "--scope", "org", "--json")
    assert code == 0 and json.loads(out)["reach"] == REACH


def test_an_org_retire_or_restore_dry_run_is_the_org_registers_with_its_reach(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an org retire or restore without --apply previews the status alone,
    asking no dry run that refuses as --apply would and says where it reaches, or when a
    namespace's sends a register."""
    receipt = _term("receipt", origin="org", status="tombstoned")
    server = org_wired(INVOICE, receipt, _term("vendor"))
    code, out, err = _run(capsys, "retire", "invoice", "--scope", "org")
    assert (code, err) == (0, "")
    assert out.splitlines() == ["status: accepted -> retired", *REACH["lines"], APPLY_HINT]
    body = server.bodies(REGISTER)[-1]
    assert (body["name"], body["status"], body["dry_run"]) == ("invoice", "tombstoned", True)
    code, out, _ = _run(capsys, "restore", "receipt", "--scope", "org")
    assert out.splitlines() == ["status: retired -> accepted", *REACH["lines"], APPLY_HINT]
    code, out, _ = _run(capsys, "retire", "invoice", "--scope", "org", "--json")
    printed = json.loads(out)
    assert code == 0 and "dry_run" not in printed["register_ontology"]
    assert (printed["preview"]["name"], printed["preview"]["reach"]) == ("invoice", REACH)
    sent = len(server.bodies(REGISTER))
    code, out, _ = _run(capsys, "retire", "vendor")
    assert (code, len(server.bodies(REGISTER))) == (0, sent)
    assert out.splitlines() == ["status: accepted -> retired", APPLY_HINT]
    text = "Not registered: invoice is the parent type of bill; choose another ..."
    detail = {"code": "VALIDATION_FAILED", "reason": "type_has_children", "message": text}
    server.refusal = (422, {"detail": detail | {"children": ["bill"]}})
    code, out, err = _run(capsys, "retire", "invoice", "--scope", "org")
    assert (code, out) == (1, "")
    assert (
        "retire them with it, `loom ontology retire invoice --with-subtypes --apply --org acme "
        "--scope org`, or make them top-level first, `loom ontology retire invoice "
        "--detach-subtypes --apply --org acme --scope org`"
    ) in err


def test_an_org_plan_prints_each_rows_reach_under_it_and_the_plans_after_the_totals(
    org_files: OrgFileServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an org plan's row leaves out where its change reaches, prints it apart
    from its consequence, or when --json prints more than the plan."""
    path = tmp_path / "ontology.yaml"
    path.write_text("format: loom-ontology/1\nterms: []\n", encoding="utf-8")
    delivered = "Delivered to agents in 3 namespaces (has usage notes)."
    org_files.plan = files._plan(
        files.ADD | {"reach_lines": [delivered]},
        files.CHANGE | {"reach_lines": ["Copied in payments.", "Hidden in ops."]},
        files.SAME | {"reach_lines": []},
        reach=REACH,
    )
    code, out, err = _run(capsys, "apply", str(path), "--scope", "org")
    assert (code, err, org_files.ops) == (0, "", ["org.plan_ontology"])
    lines = out.splitlines()
    assert lines[1].startswith("add     entity_type/invoice   Adds invoice;")
    assert lines[2] == f"    {delivered}"
    assert lines[3].startswith("change  entity_type/customer  Applies the file's usage notes")
    assert lines[4:6] == ["    Copied in payments.", "    Hidden in ops."]
    assert lines[6].startswith("    usage_notes: loom - (ann, ")
    assert lines[7:] == ["Add 1 · Change 1 · Refused 0 · 1 same", *REACH["lines"], APPLY_HINT]
    code, out, _ = _run(capsys, "apply", str(path), "--scope", "org", "--json")
    assert code == 0 and json.loads(out) == org_files.plan


def test_an_org_accept_dry_run_prints_the_reach_of_its_rows_and_of_its_plan(
    org_files: OrgFileServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an in-memory apply at the org scope prints its plan's rows without
    where they reach, as `apply` prints them."""
    invoice = files._type("invoice", "pending")
    org_files.terms = [invoice | {"origin": "org", "sha256": files.SHA, "aliases": []}]
    org_files.exported = files._exported(invoice)
    offered = "Extraction offers it in 3 namespaces."
    accepted = files._row("entity_type", "invoice", "change", consequence="Accepts invoice.")
    org_files.plan = files._plan(accepted | {"reach_lines": [offered]}, reach=REACH)
    code, out, err = _run(capsys, "accept", "invoice", "--scope", "org")
    assert (code, err) == (0, "")
    assert out.splitlines()[1:] == [
        "change  entity_type/invoice  Accepts invoice.",
        f"    {offered}",
        "Change 1 · Refused 0 · 0 same",
        *REACH["lines"],
        APPLY_HINT,
    ]
    assert "org.plan_ontology" in org_files.ops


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


@pytest.mark.parametrize("command", ["retire", "restore"])
def test_retire_or_restore_of_a_seed_relation_the_org_hid_names_the_org_admins_unhide(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """Fails when `retire` names the namespace's `hide`, which the server refuses on a seed
    relation the org hides (`not_inherited`), or `restore` names its `unhide`."""
    server = org_wired(
        _term(
            "caused_by",
            kind="relation_verb",
            origin="seed",
            status="tombstoned",
            off_at_org="hidden",
        )
    )
    code, _, err = _run(capsys, command, "caused_by", "--apply")
    assert (code, server.bodies(REGISTER), server.bodies(SET_INHERITED)) == (1, [], [])
    assert err == (
        f"loom ontology {command}: caused_by is hidden at org acme; an org admin shows it "
        "with `loom ontology unhide caused_by --scope org`\n"
    )


@pytest.mark.parametrize("flags", [["--apply"], []])
@pytest.mark.parametrize(
    "argv",
    [
        ["hide", "caused_by"],
        ["unhide", "caused_by"],
        ["follow", "caused_by"],
        ["set", "caused_by", "--memory-facts"],
    ],
)
def test_an_action_on_a_seed_relation_the_org_hid_names_the_org_admins_unhide(
    org_wired: Callable[..., OrgServer],
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    flags: list[str],
) -> None:
    """Fails when an action on a seed relation the org hides is sent: the list serves the
    org row's digest, which a replica a release behind takes and writes the action over,
    or when the stop names the namespace's own `retire` or `restore`."""
    server = org_wired(
        _term(
            "caused_by",
            kind="relation_verb",
            origin="seed",
            status="tombstoned",
            off_at_org="hidden",
            inherited_sha256="b" * 64,
        )
    )
    code, out, err = _run(capsys, *argv, *flags)
    assert (code, out, server.bodies(SET_INHERITED)) == (1, "", [])
    assert err == (
        f"loom ontology {argv[0]}: caused_by is hidden at org acme; an org admin shows it "
        "with `loom ontology unhide caused_by --scope org`\n"
    )


def _org_hidden_copy(**fields: Any) -> dict[str, Any]:
    """billing's copy of the seed `caused_by`, which the org hides: the copy applies."""
    return _term(
        "caused_by",
        kind="relation_verb",
        origin="seed",
        copy_of="seed",
        org_hidden=True,
        inverse="cause_of",
        inherited_sha256="b" * 64,
        **fields,
    )


@pytest.mark.parametrize("flags", [["--apply"], []])
def test_follow_of_a_copy_of_a_seed_relation_the_org_hid_names_the_org_admins_unhide(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    """Fails when `follow` sends the drop of billing's copy, which the org's hide would then
    leave applying nowhere, or says anything but the org admin's show the server names."""
    server = org_wired(_org_hidden_copy())
    code, out, err = _run(capsys, "follow", "caused_by", *flags)
    assert (code, out, server.bodies(SET_INHERITED)) == (1, "", [])
    assert err == (
        "loom ontology follow: caused_by is hidden at org acme; an org admin shows it "
        "with `loom ontology unhide caused_by --scope org`\n"
    )


@pytest.mark.parametrize("argv", [["hide", "caused_by"], ["set", "caused_by", "--memory-facts"]])
def test_an_action_refused_as_the_orgs_hide_since_the_read_names_the_org_admins_unhide(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    """Fails when a seed relation the org hid after the list was read is called billing's
    own term with a `retire` to run, as the server's `not_inherited` is for an own term."""
    server = org_wired(_term("caused_by", kind="relation_verb", origin="seed", sha256="absent"))
    server.refusal = (422, {"detail": {"reason": "not_inherited", "field": "name"}})
    code, _, err = _run(capsys, *argv, "--apply")
    assert code == 1 and server.bodies(SET_INHERITED)
    assert err == (
        f"loom ontology {argv[0]}: caused_by is hidden at org acme; an org admin shows it "
        "with `loom ontology unhide caused_by --scope org`\n"
    )


@pytest.mark.parametrize(("hidden", "said"), [(False, True), (True, False)])
def test_show_says_billings_copy_of_a_seed_relation_the_org_hides_keeps_applying(
    org_wired: Callable[..., OrgServer],
    capsys: pytest.CaptureFixture[str],
    hidden: bool,
    said: bool,
) -> None:
    """Fails when `show` of billing's copy of a seed relation the org hides leaves out that
    the copy keeps applying, as the dashboard row says it, or says so of a copy billing
    hides too."""
    status = "tombstoned" if hidden else "accepted"
    org_wired(_org_hidden_copy(status=status, hidden=hidden))
    code, out, _ = _run(capsys, "show", "caused_by")
    line = "  Org acme hides caused_by; billing's copy keeps applying here."
    assert (code, line in out.splitlines()) == (0, said)


@pytest.mark.parametrize("flags", [["--apply"], []])
@pytest.mark.parametrize(("hidden", "status"), [(False, None), (True, "tombstoned")])
def test_set_of_a_seed_relation_the_org_hid_sends_back_only_the_namespaces_hide(
    org_wired: Callable[..., OrgServer],
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    hidden: bool,
    status: str | None,
) -> None:
    """Fails when `set` sends back the hidden status the list serves for the org's hide,
    which the register reads as a hide in the namespace and refuses, so the save stores
    nothing; or when it leaves out the namespace's own hide under it."""
    server = org_wired(
        _term(
            "caused_by",
            kind="relation_verb",
            origin="seed",
            status="tombstoned",
            off_at_org="hidden",
            hidden=hidden,
            inherited_sha256="b" * 64,
        )
    )
    code, _, _ = _run(capsys, "set", "caused_by", "--description", "x", *flags)
    body = server.bodies(REGISTER)[-1] if flags else server.bodies(TRY)[-1]["entry"]
    assert (code, body["description"], body.get("status")) == (0, "x", status)


@pytest.mark.parametrize(
    ("served", "said"),
    [
        ({"status": "tombstoned", "off_at_org": "hidden"}, "hidden at org"),
        # a save that makes a copy, which applies under the org's hide (`org_hidden`)
        ({"status": "accepted", "off_at_org": None, "org_hidden": True}, "accepted"),
    ],
)
def test_set_of_a_seed_relation_the_org_hid_prints_the_status_the_register_answers(
    org_wired: Callable[..., OrgServer],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    served: dict[str, Any],
    said: str,
) -> None:
    """Fails when `set` prints a status other than the one the register's entry is served
    at, such as the org's hide over a copy that applies."""
    server = org_wired(
        _term(
            "caused_by",
            kind="relation_verb",
            origin="seed",
            status="tombstoned",
            off_at_org="hidden",
            inherited_sha256="b" * 64,
        )
    )
    register = server._register

    def answered(body: dict[str, Any]) -> dict[str, Any]:
        out = register(body)
        return out | {"entry": out["entry"] | served}

    monkeypatch.setattr(server, "_register", answered)
    code, out, _ = _run(capsys, "set", "caused_by", "--description", "x", "--apply")
    assert (code, out) == (0, f"Registered relation caused_by ({said}).\n")


@pytest.mark.parametrize("hidden", [False, True])
def test_list_and_show_print_a_seed_relation_the_org_hides_as_hidden_at_the_org(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str], hidden: bool
) -> None:
    """Fails when `list` or `show` print a seed relation the org hides as retired, which
    no namespace command restores, or as hidden in billing alone, which `unhide` does not
    undo: `set` and the dashboard say the org hides it."""
    org_wired(
        _term(
            "caused_by",
            kind="relation_verb",
            origin="seed",
            status="tombstoned",
            off_at_org="hidden",
            hidden=hidden,
            inherited_sha256="b" * 64,
        )
    )
    code, out, _ = _run(capsys, "list")
    assert code == 0
    assert out.splitlines()[1].startswith("relation_verb  caused_by  hidden at org  seed")
    code, out, _ = _run(capsys, "show", "caused_by")
    assert (code, out.splitlines()[0]) == (0, "relation caused_by (hidden at org)")


# The register's refusal of a save that leaves billing's copy of a seed relation the org
# hides no relation field of its own, as the server words it.
_COPY_DROPPED = {
    "code": "VALIDATION_FAILED",
    "reason": "not_inherited",
    "field": "name",
    "message": (
        "Not registered: caused_by is hidden at org acme, and billing's copy is the only way "
        "it applies here; keep a relation field that differs from the seed's, or hide it with "
        'namespace.set_inherited_ontology {action: "hide"} to leave it off. An org admin '
        "shows it with org.set_inherited_ontology."
    ),
}


@pytest.mark.parametrize("flags", [["--apply"], []])
def test_set_that_drops_a_copy_of_a_seed_relation_the_org_hides_names_the_commands(
    org_wired: Callable[..., OrgServer], capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    """Fails when `set` over billing's copy of a seed relation the org hides that clears its
    one relation field of its own, which the register and its try refuse (`not_inherited`),
    prints the server's text, which names wire ops, in place of the CLI's `hide` and the
    org admin's `unhide`."""
    server = org_wired(_org_hidden_copy(aliases=["because_of"]) | {"inverse": ""})
    server.refusal = server.tried = (422, {"detail": _COPY_DROPPED})
    code, out, err = _run(capsys, "set", "caused_by", "--no-aliases", *flags)
    sent = [b.get("entry", b) for b in server.bodies(REGISTER if flags else TRY)]
    assert (code, out, [b["aliases"] for b in sent]) == (1, "", [[]])
    assert err == (
        "loom ontology set: caused_by is hidden at org acme, and billing's copy is the only "
        "way it applies here; keep a relation field that differs from the seed's, or hide it "
        "with `loom ontology hide caused_by --kind relation_verb --org acme --namespace "
        "billing --apply` to leave it off; an org admin shows it with `loom ontology unhide "
        "caused_by --scope org`\n"
    )


@pytest.mark.parametrize("served", ["namespace.list_ontology", "org.list_ontology"])
def test_an_unread_files_entry_of_either_scope_reads_as_unread(served: str) -> None:
    """Fails when `applied --scope org` reads the org op's unread files as nothing
    recorded, which a CI run would then take as no base."""
    answer = {"degraded": [f"{served}: files_unread (TimeoutError)"]}
    assert cli_ontology._files_unread(answer, cli_ontology.LIST_OP)
    assert not cli_ontology._files_unread({"degraded": []}, cli_ontology.LIST_OP)
