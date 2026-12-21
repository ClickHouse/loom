"""`loom ontology` against a fake server: the list's columns, a name resolved to one term
by kind and by the order of the rules, `set` as a field diff before `--apply` and the body
it sends, `retire` and `restore` by the term's history, `--json` per subcommand, and the
exit codes."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_output
from loom.cli_apply import APPLY_HINT

from server.identity.domain.vocabulary_fold import key_text
from tests.unit.test_cli_curator import _wired

LIST = "namespace.list_ontology"
REGISTER = "namespace.register_ontology"
BILLING = "aaaaaaaaaa"
SHOWN = {BILLING: "acme/billing"}


def _term(
    name: str, kind: str = "entity_type", status: str = "accepted", **fields: Any
) -> dict[str, Any]:
    declared = list(fields.pop("code_refs_declared", []))
    return {
        "kind": kind,
        "name": name,
        "status": status,
        "description": "",
        "cardinality": "",
        "created_by": "admin@example.com",
        "updated_at": "2026-05-01T12:00:00Z",
        "aliases": [],
        "origin": "namespace",
        "usage_notes": "",
        "code_refs": [_shown(r) for r in declared],
        "code_refs_declared": declared,
        "code_refs_hidden": 0,
        "transitive": False,
        "rejected": False,
        **fields,
    }


def _shown(ref: str) -> str:
    repo, _, rest = ref.partition(":")
    return f"{SHOWN.get(repo, repo)}:{rest}"


class Server:
    """namespace.list_ontology over `terms` (the names filter folded as the server folds
    it), and a register that answers the term as sent; `refusal` answers the register
    instead. Records each body sent."""

    def __init__(self, *terms: dict[str, Any]) -> None:
        self.terms = list(terms)
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.refusal: tuple[int, dict[str, Any]] | None = None
        self.ignored: list[str] = []
        self.degraded: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        self.sent.append((op, body))
        if op == LIST:
            return httpx.Response(200, json=self._list(body))
        assert op == REGISTER
        if self.refusal is not None:
            return httpx.Response(self.refusal[0], json=self.refusal[1])
        return httpx.Response(200, json=self._register(body))

    def _list(self, body: dict[str, Any]) -> dict[str, Any]:
        wanted = {key_text(n) for n in body.get("names") or ()}
        entries = [
            t
            for t in self.terms
            if body.get("kind") in (None, t["kind"])
            and body.get("status") in (None, t["status"])
            and (not wanted or wanted & {key_text(n) for n in (t["name"], *t["aliases"])})
        ]
        answer = {"entries": entries, "org": "acme", "namespace": "billing"}
        answer |= {"degraded": self.degraded} if self.degraded else {}
        return answer | ({"ignored_args": self.ignored} if self.ignored else {})

    def _register(self, body: dict[str, Any]) -> dict[str, Any]:
        stored = next(
            (t for t in self.terms if (t["kind"], t["name"]) == (body["kind"], body["name"])),
            None,
        )
        status = body.get("status", "accepted")
        entry = _term(body["name"], body["kind"], status) | (stored or {})
        entry |= {k: body[k] for k in ("description", "usage_notes", "aliases") if k in body}
        entry["status"] = status
        if "code_refs" in body:
            entry["code_refs"] = [_shown(r) for r in body["code_refs"]]
        # Retired without ever being accepted, as far as this fake knows.
        entry["rejected"] = status == "tombstoned" and (
            stored is None or stored["status"] == "pending" or stored["rejected"]
        )
        answer = {
            "registered": True,
            "org": "acme",
            "namespace": "billing",
            "kind": body["kind"],
            "name": body["name"],
            "status": status,
            "previous": stored,
            "entry": entry,
        }
        return answer | ({"ignored_args": self.ignored} if self.ignored else {})

    def bodies(self, op: str) -> list[dict[str, Any]]:
        return [b for o, b in self.sent if o == op]


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., Server]:
    def wire(*terms: dict[str, Any]) -> Server:
        return _wired(monkeypatch, tmp_path, Server(*terms))

    return wire


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["ontology", *argv, "--org", "acme", "--namespace", "billing"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _sent(body: dict[str, Any]) -> dict[str, Any]:
    """A register body without the identity the agent adds."""
    identity = ("org", "namespace", "agent", "user_id", "session_id", "run_id")
    return {k: v for k, v in body.items() if k not in identity}


CUSTOMER = _term(
    "customer",
    description="A paying account.",
    code_refs_declared=[f"{BILLING}:models/customer.py#Customer", f"{BILLING}:models/a.py"],
    code_refs_hidden=1,
    aliases=["client"],
)
RETIRED = _term("customers", status="tombstoned", updated_at="2026-04-01T00:00:00Z")


def test_list_prints_one_line_per_term_of_every_status(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    rejected = _term("draft", status="tombstoned", rejected=True)
    server = wired(CUSTOMER, RETIRED, rejected, _term("closes", "relation_verb", "pending"))
    code, out, err = _run(capsys, "list")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "KIND           NAME       STATUS    REFS",
        "entity_type    customer   accepted  2 (+1 hidden)",
        "entity_type    customers  retired   -",
        "entity_type    draft      rejected  -",
        "relation_verb  closes     pending   -",
    ]
    assert _sent(server.bodies(LIST)[0]) == {"status": None}
    for flags in (["--status", "retired"], ["--retired"]):
        _run(capsys, "list", *flags, "--kind", "entity_type")
        assert _sent(server.bodies(LIST)[-1]) == {"status": "tombstoned", "kind": "entity_type"}
    with pytest.raises(SystemExit) as refused:
        cli.main(["ontology", "list", "--status", "tombstoned"])
    assert refused.value.code == 2


def test_show_takes_the_term_a_name_reaches_and_names_the_others(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(CUSTOMER, RETIRED)
    code, out, err = _run(capsys, "show", "Customer")
    assert code == 0
    assert out.splitlines() == [
        "entity type customer (accepted)",
        "  description: A paying account.",
        "  aliases: client",
        "  code refs: acme/billing:models/customer.py#Customer, acme/billing:models/a.py "
        "(+1 in repositories you cannot read)",
        "  changed: 2026-05-01T12:00:00Z by admin@example.com",
    ]
    assert err == "also matches: customers (retired)\n"
    assert _sent(server.bodies(LIST)[0]) == {"names": ["Customer"], "status": None}
    # The name as written goes first, then the accepted one, then the latest.
    code, out, _ = _run(capsys, "show", "customers", "--json")
    assert json.loads(out) == RETIRED
    code, out, _ = _run(capsys, "show", "entity_type/customers", "--json")
    assert json.loads(out)["name"] == "customers"
    assert _sent(server.bodies(LIST)[-1]) == {
        "names": ["customers"],
        "status": None,
        "kind": "entity_type",
    }
    server.terms = [RETIRED, _term("Customers", status="pending")]
    code, out, err = _run(capsys, "show", "CUSTOMER")
    assert out.startswith("entity type Customers (pending)")
    assert err == "also matches: customers (retired)\n"
    code, out, err = _run(capsys, "show", "invoice")
    assert (code, out, err) == (1, "", "loom ontology show: no term invoice in billing\n")
    # What the listing ignored of a field it was not sent follows the term, on stderr.
    server.ignored = ["kind"]
    code, out, err = _run(capsys, "show", "customers")
    ignored = cli_output.ignored_line({"ignored_args": ["kind"]})
    assert (code, err) == (0, f"also matches: Customers (pending)\n{ignored}\n")


def test_a_name_of_two_kinds_needs_kind(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    wired(CUSTOMER, _term("customer", "relation_verb"))
    code, _, err = _run(capsys, "set", "customer", "--usage-notes", "x")
    assert (code, err) == (
        2,
        "loom ontology set: customer is an entity type and a relation; add --kind\n",
    )
    code, out, _ = _run(capsys, "set", "customer", "--kind", "relation_verb", "--usage-notes", "x")
    assert code == 0 and out.startswith('usage notes: "" -> "x"')


def test_set_prints_a_field_diff_and_sends_nothing_without_apply(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(CUSTOMER, RETIRED)
    code, out, err = _run(
        capsys,
        "set",
        "Customer",
        "--usage-notes",
        "Excludes test accounts (is_test).",
        "--add-code-ref",
        "acme/billing:models/invoice.py#Invoice",
        "--remove-code-ref",
        "acme/billing:models/a.py",
        "--add-alias",
        "account holder",
        "--description",
        "d" * 161,
    )
    assert code == 0
    assert out.splitlines() == [
        "Customer: using entity type customer (accepted).",
        f'description: "A paying account." -> "{"d" * 161}"',
        'usage notes: "" -> "Excludes test accounts (is_test)."',
        "aliases: + account holder",
        "code refs: + acme/billing:models/invoice.py#Invoice",
        "code refs: - acme/billing:models/a.py",
        "agents read its first 160 characters; put operational detail in --usage-notes",
        APPLY_HINT,
    ]
    assert err == "also matches: customers (retired)\n"
    assert server.bodies(REGISTER) == []
    code, out, _ = _run(capsys, "set", "customer", "--usage-notes", "", "--json")
    assert json.loads(out) == {
        "register_ontology": {
            "kind": "entity_type",
            "name": "customer",
            "description": "A paying account.",
            "status": "accepted",
            "usage_notes": "",
        },
        "preview": None,
        "new": False,
    }
    code, out, _ = _run(capsys, "set", "customer", "--alias", "client")
    assert out.splitlines() == ["no change", APPLY_HINT]


def test_set_apply_sends_the_stored_fields_back_with_the_changed_ones(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    pending = _term(
        "invoice",
        status="pending",
        cardinality="",
        code_refs_declared=[f"{BILLING}:models/invoice.py#Invoice"],
    )
    server = wired(pending)
    code, out, err = _run(
        capsys,
        "set",
        "invoice",
        "--usage-notes",
        "Net of tax.",
        "--add-code-ref",
        "acme/billing:models/invoice.py#Invoice",
        "--add-code-ref",
        "acme/billing:models/line.py",
        "--apply",
    )
    assert (code, err) == (0, "")
    # A kept ref goes back in its id form, and the pending term stays pending.
    assert _sent(server.bodies(REGISTER)[0]) == {
        "kind": "entity_type",
        "name": "invoice",
        "description": "",
        "status": "pending",
        "usage_notes": "Net of tax.",
        "code_refs": [f"{BILLING}:models/invoice.py#Invoice", "acme/billing:models/line.py"],
    }
    assert out == (
        "Registered entity type invoice (pending). Code: acme/billing:models/invoice.py#Invoice, "
        "acme/billing:models/line.py\n"
    )
    for flags, sent in (
        (["--no-code-refs"], {"code_refs": []}),
        (
            ["--code-ref", "acme/billing:models/invoice.py#Invoice"],
            {"code_refs": [f"{BILLING}:models/invoice.py#Invoice"]},
        ),
        (["--remove-code-ref", f"{BILLING}:models/invoice.py#Invoice"], {"code_refs": []}),
        (["--no-aliases", "--transitive"], {"aliases": [], "transitive": True}),
        (["--status", "retired"], {"status": "tombstoned"}),
    ):
        code, out, _ = _run(capsys, "set", "invoice", *flags, "--json")
        assert code == 0
        assert {k: json.loads(out)["register_ontology"].get(k) for k in sent} == sent


@pytest.mark.parametrize(
    ("flags", "why"),
    [
        (["--remove-alias", "client"], "--remove-alias client: the term does not store it"),
        (
            ["--code-ref", "x.py", "--no-code-refs"],
            "--code-ref and --no-code-refs do not combine",
        ),
        (
            ["--alias", "a", "--add-alias", "b"],
            "--add-alias and --remove-alias change the stored list: not with --alias or "
            "--no-aliases",
        ),
    ],
)
def test_a_list_flag_that_cannot_apply_is_a_usage_error(
    wired: Callable[..., Server],
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    why: str,
) -> None:
    server = wired(_term("invoice"))
    code, _, err = _run(capsys, "set", "invoice", *flags)
    assert (code, err) == (2, f"loom ontology set: {why}\n")
    assert server.bodies(REGISTER) == []


def test_set_of_a_new_name_says_what_apply_adds(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(CUSTOMER)
    code, out, _ = _run(capsys, "set", "custmer", "--usage-notes", "x")
    assert code == 0
    assert out.splitlines() == [
        "custmer is not registered: --apply adds a new entity type custmer (accepted); pass "
        "--kind for another kind, or --status pending to hold it.",
        "did you mean customer?",
        'usage notes: "" -> "x"',
        APPLY_HINT,
    ]
    assert _sent(server.bodies(LIST)[-1]) == {"status": None}
    code, out, _ = _run(capsys, "set", "custmer", "--kind", "attribute", "--status", "pending")
    assert out.splitlines()[0] == (
        "custmer is not registered: --apply adds a new attribute custmer (pending)."
    )
    code, out, _ = _run(capsys, "set", "custmer", "--json")
    assert json.loads(out) == {
        "register_ontology": {"kind": "entity_type", "name": "custmer"},
        "preview": None,
        "new": True,
    }
    code, out, _ = _run(capsys, "set", "custmer", "--apply")
    assert (code, out) == (0, "Added entity type custmer (accepted).\n")
    assert _sent(server.bodies(REGISTER)[-1]) == {"kind": "entity_type", "name": "custmer"}
    code, out, _ = _run(capsys, "set", "custmer", "--apply", "--json")
    assert json.loads(out)["new"] is True and json.loads(out)["registered"] is True


def test_retire_and_restore_change_the_status_alone(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(CUSTOMER)
    code, out, _ = _run(capsys, "retire", "customer")
    assert (code, out) == (0, f"status: accepted -> retired\n{APPLY_HINT}\n")
    code, out, _ = _run(capsys, "retire", "customer", "--json")
    assert json.loads(out) == {
        "register_ontology": {
            "kind": "entity_type",
            "name": "customer",
            "description": "A paying account.",
            "status": "tombstoned",
        }
    }
    code, out, _ = _run(capsys, "retire", "customer", "--apply")
    assert (code, out) == (0, "Retired customer.\n")
    # The vocabulary fields are not sent, so the register keeps them.
    assert set(_sent(server.bodies(REGISTER)[-1])) == {"kind", "name", "description", "status"}
    code, _, err = _run(capsys, "restore", "customer")
    assert (code, err) == (0, "loom ontology restore: customer is accepted; nothing to restore\n")
    server.terms = [_term("customer", status="tombstoned")]
    code, out, _ = _run(capsys, "restore", "customer", "--apply")
    assert (code, out) == (0, "Restored customer.\n")
    assert server.bodies(REGISTER)[-1]["status"] == "accepted"


def test_a_pending_term_retired_is_rejected_and_restores_as_pending(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(_term("draft", status="pending"))
    code, out, _ = _run(capsys, "retire", "draft", "--apply")
    assert (code, out) == (
        0,
        "Rejected draft (it was pending; restore brings it back as pending).\n",
    )
    server.terms = [_term("draft", status="tombstoned", rejected=True)]
    code, out, _ = _run(capsys, "restore", "draft", "--apply")
    assert server.bodies(REGISTER)[-1]["status"] == "pending"
    assert out == (
        "Restored draft as pending; accept it with `loom ontology set draft --kind entity_type "
        "--status accepted --namespace billing --apply --org acme`.\n"
    )


def test_an_older_server_is_said_as_such(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(CUSTOMER)
    server.refusal = (
        422,
        {
            "detail": {
                "code": "VALIDATION_FAILED",
                "message": "Not registered: ... apply to a relation_verb entry only.",
                "reason": "relation_fields_on_kind",
            }
        },
    )
    code, _, err = _run(capsys, "set", "customer", "--add-alias", "patron", "--apply")
    assert (code, err) == (
        1,
        "loom ontology set: this server cannot store an entity type's aliases yet; try again "
        "after the upgrade\n",
    )
    # A field the server did not apply is reported, never as a success.
    server.refusal, server.ignored = None, ["usage_notes"]
    code, out, err = _run(capsys, "set", "customer", "--usage-notes", "x", "--apply")
    assert (code, out) == (1, "")
    assert err == (
        "loom ontology: not applied by this server: usage_notes; the server stored the call "
        "without it\n"
    )


def test_a_refused_code_ref_is_named_as_sent(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    """The position counts the two stored refs sent first, and a ref too long to quote is
    not in the message: the line under it names the ref the user typed."""
    server = wired(CUSTOMER)
    long = "acme/billing:" + "\u00e9" * 900 + ".py"
    server.refusal = (
        422,
        {
            "detail": {
                "code": "VALIDATION_FAILED",
                "message": "Not registered: code ref 3 (name not shown): not in 'acme/billing'.",
                "reason": "ref_path_missing",
                "index": 3,
                "text": long,
            }
        },
    )
    code, out, err = _run(capsys, "set", "customer", "--add-code-ref", long, "--apply")
    assert _sent(server.bodies(REGISTER)[0])["code_refs"][2] == long
    assert (code, out) == (1, "")
    assert err == (
        "loom ontology: [VALIDATION_FAILED] Not registered: code ref 3 (name not shown): "
        "not in 'acme/billing'.\n"
        "  reason: ref_path_missing\n"
        f'  code ref 3 is "{long}"\n'
    )


def test_a_degraded_listing_refuses_a_code_ref_edit_and_says_why(
    wired: Callable[..., Server], capsys: pytest.CaptureFixture[str]
) -> None:
    """A listing that could not read the repository registry shows no stored ref: a list
    sent from it would drop every stored one the register reads, and a dry run would
    show less than the change."""
    server = wired(CUSTOMER | {"code_refs": [], "code_refs_declared": [], "code_refs_hidden": 3})
    server.degraded = ["identity: repo_registry_unread"]
    for flags in (
        ["--add-code-ref", "acme/billing:x.py", "--apply"],
        ["--remove-code-ref", "x", "--apply"],
        ["--code-ref", "acme/billing:x.py", "--apply"],
        ["--no-code-refs", "--apply"],
        ["--add-code-ref", "acme/billing:x.py"],
    ):
        code, out, err = _run(capsys, "set", "customer", *flags)
        assert (code, out) == (1, ""), flags
        assert err == (
            "degraded: identity: repo_registry_unread\nloom ontology set: the server could "
            "not read every code ref the term stores, so a code ref change could drop the "
            "ones it hid; try again when it can\n"
        )
    assert server.bodies(REGISTER) == []
    # A term that hides no ref has none to drop, whatever else the listing could not read.
    server.terms = [CUSTOMER | {"code_refs_hidden": 0}]
    code, _, _ = _run(capsys, "set", "customer", "--add-code-ref", "acme/billing:x.py")
    assert code == 0
    # Another field is sent without the refs, so the stored ones stay; the note follows.
    code, out, err = _run(capsys, "set", "customer", "--usage-notes", "x", "--apply")
    assert code == 0 and "code_refs" not in _sent(server.bodies(REGISTER)[0])
    assert err == "degraded: identity: repo_registry_unread\n"


def test_help_and_output_say_term_never_entry(capsys: pytest.CaptureFixture[str]) -> None:
    for action in ("list", "show", "set", "retire", "restore"):
        with pytest.raises(SystemExit):
            cli.main(["ontology", action, "--help"])
        text = capsys.readouterr().out
        assert "entry" not in text.replace("--kind", "")
        assert "register the term" in text or action != "set"


TRAVERSE = "facts.traverse"


class Walks:
    """facts.traverse answering `answer`; `ignored` names the fields an older server did
    not apply, `refusal` answers instead. Records each body sent."""

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.ignored: list[str] = []
        self.refusal: dict[str, Any] | None = None
        self.sent: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/{TRAVERSE}"
        self.sent.append(_sent(json.loads(request.content)))
        if self.refusal is not None:
            return httpx.Response(422, json={"detail": self.refusal})
        return httpx.Response(200, json=self.answer | {"ignored_args": self.ignored})


def _reached(entity: str, *path: str) -> dict[str, Any]:
    return {"entity": entity, "hop": len(path) - 1, "path": list(path)}


# What checkout reaches by depends_on, as the server lists it: by hop, then name.
REACHED = {
    "seed": "checkout",
    "nodes": [
        _reached("cart", "checkout", "cart"),
        _reached("ledger", "checkout", "ledger"),
        _reached("pricing", "checkout", "cart", "pricing"),
        _reached("tax", "checkout", "cart", "pricing", "tax"),
    ],
    "truncated": False,
}


@pytest.fixture
def walks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., Walks]:
    def wire(answer: dict[str, Any]) -> Walks:
        return _wired(monkeypatch, tmp_path, Walks(answer))

    return wire


def test_closure_prints_a_tree_with_the_facts_behind_each_entity(
    walks: Callable[..., Walks], capsys: pytest.CaptureFixture[str]
) -> None:
    server = walks(REACHED)
    code, out, err = _run(capsys, "closure", "depends_on", "--from", "checkout")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "What checkout reaches by depends_on (facts recorded in memories):",
        "  cart  via: checkout -depends_on-> cart",
        "    pricing  via: checkout -depends_on-> cart -depends_on-> pricing",
        "      tax  via: checkout -depends_on-> cart -depends_on-> pricing -depends_on-> tax",
        "  ledger  via: checkout -depends_on-> ledger",
    ]
    # No max_hops, max_nodes or as_of unless given: a closure's own defaults apply.
    assert server.sent == [
        {"seed_entity": "checkout", "relations": ["depends_on"], "closure": "out"}
    ]
    flags = ("--max-hops", "2", "--max-nodes", "50", "--as-of", "2026-01-01T00:00:00Z")
    _run(capsys, "closure", "depends_on", "--from", "checkout", "--direction", "in", *flags)
    assert server.sent[-1] == {
        "seed_entity": "checkout",
        "relations": ["depends_on"],
        "closure": "in",
        "max_hops": 2,
        "max_nodes": 50,
        "as_of": "2026-01-01T00:00:00Z",
    }


def test_closure_in_writes_each_chain_in_the_facts_direction(
    walks: Callable[..., Walks], capsys: pytest.CaptureFixture[str]
) -> None:
    walks(
        {
            "seed": "checkout",
            "nodes": [
                _reached("tax", "checkout", "tax"),
                _reached("pricing", "checkout", "tax", "pricing"),
            ],
            "truncated": True,
        }
    )
    code, out, _ = _run(capsys, "closure", "depends_on", "--from", "checkout", "--direction", "in")
    assert code == 0
    assert out.splitlines() == [
        "What reaches checkout by depends_on (facts recorded in memories):",
        "  tax  via: tax -depends_on-> checkout",
        "    pricing  via: pricing -depends_on-> tax -depends_on-> checkout",
        "Stopped at 2 nodes; raise --max-nodes (up to 5000).",
    ]


@pytest.mark.parametrize(
    "direction, line",
    [
        ("out", "checkout reaches nothing by depends_on."),
        ("in", "Nothing reaches checkout by depends_on."),
    ],
)
def test_closure_says_when_nothing_is_reached(
    walks: Callable[..., Walks], capsys: pytest.CaptureFixture[str], direction: str, line: str
) -> None:
    walks({"seed": "checkout", "nodes": [], "truncated": False})
    argv = ("closure", "depends_on", "--from", "checkout", "--direction", direction)
    assert _run(capsys, *argv) == (0, f"{line}\n", "")


def test_closure_json_prints_the_answer(
    walks: Callable[..., Walks], capsys: pytest.CaptureFixture[str]
) -> None:
    walks(REACHED)
    code, out, _ = _run(capsys, "closure", "depends_on", "--from", "checkout", "--json")
    assert code == 0 and json.loads(out)["nodes"] == REACHED["nodes"]


def test_closure_on_an_older_server_or_a_refused_relation_exits_1(
    walks: Callable[..., Walks], capsys: pytest.CaptureFixture[str]
) -> None:
    # Fails when an older server's plain walk, which ignored `closure`, prints as the
    # closure.
    server = walks(REACHED)
    server.ignored = ["closure"]
    code, out, err = _run(capsys, "closure", "depends_on", "--from", "checkout")
    assert (code, out) == (1, "")
    assert err == "loom ontology closure: this server cannot follow one relation yet\n"
    server.ignored, server.refusal = (
        [],
        {
            "code": "VALIDATION_FAILED",
            "message": "relation calls is not marked transitive in namespace billing; ...",
            "reason": "relation_not_transitive",
        },
    )
    code, out, err = _run(capsys, "closure", "calls", "--from", "checkout")
    assert (code, out) == (1, "")
    assert err == (
        "loom ontology: [VALIDATION_FAILED] relation calls is not marked transitive in "
        "namespace billing; ...\n  reason: relation_not_transitive\n"
    )


def test_closure_help_names_what_it_follows(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["ontology", "closure", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert (
        "Follows one transitive relation through the facts recorded in memories, not code "
        "imports: for code dependencies use code.impact or code.callers."
    ) in text
    # The direction is worded by what it lists, not by the edge words.
    assert "out: what ENTITY reaches; in: what reaches ENTITY (default: out)" in text
    for bad in (["--max-hops", "5"], ["--max-nodes", "5001"], ["--direction", "up"]):
        with pytest.raises(SystemExit) as usage:
            cli.main(["ontology", "closure", "depends_on", "--from", "checkout", *bad])
        assert usage.value.code == 2
