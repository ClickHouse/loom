"""The follow engine's subject for vocabulary refs, on a real git history: a pending row is
baselined at the commit it was resolved at; a docstring edit, a comment edit and a method
body edit move the baseline quietly, also after an exact rename; a method renamed in a
referenced class, a parameter added, a message field retyped and a Go struct field
renamed or embedded read Changed, with the members or the signatures before and after and
the commit of the change; a definition renamed on a lane without a grammar reads Renamed,
or Unresolved for a small one under an unrelated name, and a reformat there is quiet; a
Markdown section reads Changed with its lines around the change, read again against its
baseline at each change (when that has left the mirror, the lists it holds stay until a
later change, after which, as when it holds none, it lists its lines at head); a ref
whose code comes back leaves the stale states with nothing left over; a file ref is never
Changed; and rows printed under other rules are printed again without a flag (a checked
text gone with a rewrite reads as the baseline, and a change the older rules read settles
as these read it), or baselined at head when their baseline cannot be printed again (a
flagged row keeps its flag, its next change judged against the text it was last checked
at when that was its baseline's, whose fingerprint it takes under new rules, and read as
a new change when that text has left the mirror too), while a change behind them is still
found, also when the backlog outlasts a slice. A class's docstring or attribute docstring
added, removed or edited and a method body edited in one pass are quiet together, as each
is alone, and so is a function's docstring added or removed; a field's `# type:` comment
and a Go directive are code and flag the ref, while a `# type:` comment in a method's
body reads quiet, and so does a statement of a class that declares no member, the
exception `material_change` names."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import anchor_follow, memory_links
from server.code.app.anchor_reads import RepoReads, Turnover
from server.code.domain.anchor import Definition
from server.code.domain.declaration import fingerprint_version
from server.code.domain.symbol_prints import PRINTS_VERSION, Prints
from server.core.errors import PreconditionFailedError
from server.identity.api.models_ontology_confirm import NamespaceConfirmOntologyInput
from server.identity.app import namespace_ontology_confirm as confirm
from server.identity.app import ontology_refs_follow as follow
from server.identity.app import ontology_refs_pass as refs_pass
from server.identity.app.code_refs import ResolvedRef
from server.identity.app.namespace_ontology import RefView
from server.identity.app.ontology_refs import pending_row
from server.identity.app.ontology_refs_follow import OntologyRefs, settle_owed
from server.identity.app.ontology_refs_pass import RefsResult
from server.identity.domain.ontology_refs import MEMBER_CHARS, MEMBERS_MAX
from server.identity.store import ontology_refs as store
from server.identity.store.ontology_refs import RefRow, ref_row
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock
from tests.unit.git_repo import git
from tests.unit.ontology_refs_fake import CNS, NS, ORG, RID, T0, RefsTable

ACCOUNT = '''class Account:
    """A billing account."""

    def close(self):
        return self.balance == 0

    def open(self, owner):
        self.owner = owner
        return True
'''
UNDOCUMENTED_ACCOUNT = ACCOUNT.replace('    """A billing account."""\n\n', "")
CLOSE_DOCUMENTED = ACCOUNT.replace(
    "def close(self):\n", 'def close(self):\n        """Closes it once paid off."""\n'
)
# a class with a string after a field (an attribute docstring) and after a method, and a
# `# type:` comment on a field and in a method's body
INVOICE = '''class Invoice(BaseModel):
    """A bill."""

    total: int
    """The total, in cents."""
    paid = 0  # type: int

    def lines(self):
        found = []  # type: list[str]
        return found

    """Each line is billed in one currency."""
'''
# a class that declares no member: it has no own print, the exception `material_change`
# names
HANDLER = '''class Handler(Base):
    """Handles a payout."""

    register("payout")
'''
PAY_GO = """package billing

// Pay settles one payout.
func Pay(id int64) error {
\treturn nil
}
"""
CUSTOMER_PROTO = """syntax = "proto3";

message Customer {
  // the customer's id
  int64 id = 1;
  string name = 2;
}
"""

DISPATCHER_GO = """package billing

// Dispatcher sends the payouts of a subscription term.
type Dispatcher struct {
	PausedAt int64
	RenewsAt int64
}
"""
WISHLIST_GRAPHQL = "type Wishlist {\n  id: ID!\n  items: [String!]!\n}\n"
# a definition without a grammar, and its rename: each keeps a word of its old name, as a
# small definition's rename must for the follow to name it (`successor._kin`)
RENAMES = [
    (
        "s.sql",
        "CREATE TABLE payment_holds (\n    id BIGINT PRIMARY KEY,\n    days INT NOT NULL\n);\n",
        "payment_holds",
        "card_holds",
        "table",
        "leaf",
    ),
    ("o.proto", CUSTOMER_PROTO, "Customer", "PayingCustomer", "struct", "container"),
    (
        "s.prisma",
        "model Carrier {\n  id   Int    @id\n  name String\n}\n",
        "Carrier",
        "ShippingCarrier",
        "model",
        "leaf",
    ),
    ("s.graphql", WISHLIST_GRAPHQL, "Wishlist", "SavedWishlist", "struct", "container"),
    (
        "r.md",
        "# Runbook\n\n## Refund window\n\nRefunds are accepted for 30 days.\n",
        "Refund window",
        "Refund window for returns",
        "section",
        "leaf",
    ),
]


class _State:
    """loom.code_index_state as a dict: the cursors and the checked head."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str, str], str] = {}

    async def get_state(self, org: str, namespace: str, key: str) -> str:
        return self.values.get((org, namespace, key), "")

    async def set_state(self, org: str, namespace: str, key: str, value: str) -> None:
        self.values[org, namespace, key] = value


class _Repo:
    """The repository of CNS, one commit per `commit`."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        git(root, "init", "-q", "-b", "main")
        cfg = SimpleNamespace(git_dir=str(root / ".git"))
        monkeypatch.setattr(memory_links, "repo_for_namespace", lambda org, ns: cfg)

    def commit(self, files: dict[str, str | None]) -> str:
        for name, text in files.items():
            if text is None:
                git(self.root, "rm", "-q", name)
                continue
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "c")
        return git(self.root, "rev-parse", "HEAD").strip()


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> RefsTable:
    return RefsTable(monkeypatch)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Repo:
    """A git repository, an empty index and mirror search, and the index's declaration
    head of a definition: its first line at the newest commit."""
    monkeypatch.setattr(memory_links, "CodeRepo", lambda *_: _State())
    made = _Repo(tmp_path, monkeypatch)

    async def no_candidates(org: str, cns: str, **_: Any) -> list[Any]:
        return []

    async def containing(self: RepoReads, base: str, head: str, literal: str, *, limit: int) -> Any:
        return []

    async def turnover(self: RepoReads, base: str, head: str, *, limit: int) -> Turnover:
        return Turnover([], [], [])

    async def indexed(org: str, cns: str, path: str, *, names: Any, qualified_names: Any) -> Any:
        head = git(made.root, "rev-parse", "HEAD").strip()
        file = await memory_links.parsed(org, cns, head, path)
        found = [d for d in file.defs if d.qualified_name in qualified_names] if file else []
        return [(d, file.lines[d.start_line - 1].strip()) for d in found if file]

    monkeypatch.setattr(memory_links, "candidates", no_candidates)
    monkeypatch.setattr(memory_links, "indexed_file_definitions", indexed)
    monkeypatch.setattr(RepoReads, "containing", containing)
    monkeypatch.setattr(RepoReads, "turnover", turnover)
    return made


def _files() -> RepoReads:
    return RepoReads(ORG, CNS, limits=follow.MIRROR_LIMITS, label="vocabulary refs")


async def _qualified(commit: str, path: str, name: str) -> str:
    file = await memory_links.parsed(ORG, CNS, commit, path)
    assert file is not None
    (found,) = [d for d in file.defs if d.name == name]
    return found.qualified_name


async def _baselined(
    table: RefsTable,
    commit: str,
    path: str,
    name: str = "",
    *,
    kind: str,
    def_kind: str,
    term: str = "customer",
) -> dict[str, Any]:
    """A register's pending row of a ref resolved at `commit`, baselined there."""
    qualified = await _qualified(commit, path, name) if name else ""
    declared = f"{RID}:{path}#{name}" if name else f"{RID}:{path}"
    resolved = ResolvedRef(
        declared, "", RID, "acme/billing", CNS, path, qualified, kind, def_kind, commit, "", False
    )
    table.put(
        pending_row(resolved, org=ORG, namespace=NS, kind="entity_type", name=term, actor="a")
    )
    assert await settle_owed(OntologyRefs(ORG, CNS, commit, _files(), RefsResult()), until=math.inf)
    return next(r for r in table.live() if (r["declared"], r["name"]) == (declared, term))


async def _followed(table: RefsTable, checked: str, head: str) -> tuple[dict[str, Any], RefsResult]:
    """The one live row once the follow went from `checked` to `head`."""
    result = RefsResult()
    files = _files()
    subject = OntologyRefs(ORG, CNS, head, files, result)
    assert await anchor_follow.follow_to(subject, ORG, CNS, checked, head, files, result)
    (row,) = table.live()
    return row, result


async def test_ready_leaves_out_pending_rows_and_rows_checked_past_the_head(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    c1 = repo.commit({"a.py": ACCOUNT.replace("return True", "return 1")})
    subject = OntologyRefs(ORG, CNS, c0, _files(), RefsResult())
    base = ref_row(org=ORG, code_namespace=CNS, namespace=NS, kind="entity_type", name="customer")
    pending = ref_row(base, path="p.py", fingerprint_version="")
    ahead = ref_row(base, path="q.py", fingerprint_version="1", checked_commit=c1)
    foreign = ref_row(base, path="r.py", fingerprint_version="older", checked_commit=c0)
    assert await subject._ready([pending, ahead, foreign]) == [foreign]


async def test_a_pending_row_is_baselined_where_it_was_resolved_and_caught_up_to_head(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    defined = (await memory_links.parsed(ORG, CNS, c0, "a.py")).defs  # type: ignore[union-attr]
    (close,) = [d for d in defined if d.name == "close"]
    result = RefsResult()
    table.put(
        pending_row(
            ResolvedRef(
                f"{RID}:a.py#Account.close", "", RID, "acme/billing", CNS, "a.py",
                close.qualified_name, "function", "leaf", c0, "def close(self):", False,
            ),
            org=ORG, namespace=NS, kind="entity_type", name="customer", actor="a",
        )
    )  # fmt: skip
    files = _files()
    subject = OntologyRefs(ORG, CNS, c1, files, result)
    assert await settle_owed(subject, until=math.inf)
    (row,) = table.live()
    assert (row["state"], row["shown_state"], row["checked_commit"], row["covered"]) == (
        "fresh",
        "current",
        c0,
        0,
    )
    assert (row["fingerprint_version"], row["prints_version"]) == (
        fingerprint_version(),
        PRINTS_VERSION,
    )
    assert (row["body_hash"], row["sig_hash"]) == (close.body_hash, close.sig_hash)
    assert row["baseline_signature"] == "def close(self):"
    assert result.baselined == 1
    # the catch-up rechecks it from its baseline: a change before the first pass is found
    await anchor_follow.catch_up(subject, ORG, CNS, c1, files, result, batch=10)
    (row,) = table.live()
    assert (row["shown_state"], row["change_kind"], row["last_change_commit"]) == (
        "changed",
        "signature",
        c1,
    )
    assert row["checked_signature"] == "def close(self, now):"


async def test_a_pending_row_whose_commit_left_the_mirror_is_baselined_at_head(
    table: RefsTable, repo: _Repo
) -> None:
    head = repo.commit({"a.py": ACCOUNT})
    qualified = await _qualified(head, "a.py", "Account")
    gone = "f" * 40
    table.put(
        pending_row(
            ResolvedRef(
                f"{RID}:a.py#Account", "", RID, "acme/billing", CNS, "a.py", qualified,
                "class", "container", gone, "", False,
            ),
            org=ORG, namespace=NS, kind="entity_type", name="customer", actor="a",
        )
    )  # fmt: skip
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, head, _files(), result), until=math.inf)
    (row,) = table.live()
    assert (row["checked_commit"], row["shown_state"], result.baselined_at_head) == (
        head,
        "current",
        1,
    )
    assert result.errors and "taken at the pass head" in result.errors[0]


async def test_a_method_body_or_docstring_edit_in_a_referenced_class_is_quiet(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": ACCOUNT.replace("return True", "return bool(owner)")})
    row, result = await _followed(table, c0, c1)
    assert (row["state"], row["shown_state"], row["change_kind"]) == ("fresh", "current", "")
    assert (row["last_change_commit"], row["members_before"], result.quiet) == ("", [], 1)
    # the baseline is the edited text now: the next change is read against it
    assert (row["body_hash"], row["baseline_commit"]) == (row["checked_hash"], c1)
    c2 = repo.commit(
        {"a.py": ACCOUNT.replace("return True", "return bool(owner)").replace("A billing", "One")}
    )
    row, result = await _followed(table, c1, c2)
    assert (row["shown_state"], result.quiet) == ("current", 1)


@pytest.mark.parametrize(
    ("was", "documented"),
    [
        (ACCOUNT, ACCOUNT.replace("A billing account.", "An account billed monthly.")),
        (ACCOUNT, UNDOCUMENTED_ACCOUNT),
        (UNDOCUMENTED_ACCOUNT, ACCOUNT),
    ],
    ids=["text-edited", "removed", "added"],
)
@pytest.mark.parametrize("body_edit", ["none", "same-commit", "next-commit"])
async def test_a_class_docstring_edit_alone_or_with_a_method_body_edit_is_quiet(
    table: RefsTable, repo: _Repo, was: str, documented: str, body_edit: str
) -> None:
    """An edit of the class docstring's text moves only the own print a memory link
    stores, the body edit only the docstring-blind print; the follow compares the baseline
    with the head alone, so both land together whether one commit or two make them. A
    docstring added or removed moves both of those prints even alone, and the own print
    the ref compares leaves it out all the same."""
    c0 = repo.commit({"a.py": was})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    body_edited = documented.replace("return True", "return bool(owner)")
    if body_edit == "next-commit":
        repo.commit({"a.py": documented})
    head = repo.commit({"a.py": documented if body_edit == "none" else body_edited})
    row, result = await _followed(table, c0, head)
    assert (row["shown_state"], row["change_kind"], row["members_before"]) == ("current", "", [])
    assert (row["baseline_commit"], result.quiet, result.flagged) == (head, 1, 0)


@pytest.mark.parametrize(
    "edited",
    [
        ACCOUNT.replace("A billing account.", "One.").replace("return True", "return 1"),
        UNDOCUMENTED_ACCOUNT,
    ],
    ids=["text-and-body-edited", "removed"],
)
async def test_a_class_flagged_by_its_docstring_under_prints_version_3_reads_current(
    table: RefsTable, repo: _Repo, monkeypatch: pytest.MonkeyPatch, edited: str
) -> None:
    """Version 3 compared a class's own print with its docstring in it, so a docstring
    and a method body edited in one pass, or a docstring removed, read as a members change
    with the same members before and now. `settle_owed` prints the row again and clears
    the flag."""

    def version_3(file: Any, d: Definition, def_kind: str) -> Prints:
        members = d.members_sig if def_kind == "container" else ""
        return Prints(d.head_hash, d.doc_blind_hash, d.own_hash, d.body_hash, members)

    c0 = repo.commit({"a.py": ACCOUNT})
    with monkeypatch.context() as v3:
        v3.setattr(follow, "prints_of", version_3)
        await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
        c1 = repo.commit({"a.py": edited})
        row, _ = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"]) == ("changed", "members")
    assert row["members_before"] == row["members_now"] != []
    table.put(ref_row(row, prints_version=3))
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, c1, _files(), result), until=math.inf)
    (now,) = table.live()
    shown = ("shown_state", "change_kind", "members_before", "last_change_commit")
    assert tuple(now[f] for f in shown) == ("current", "", [], "")
    assert (now["prints_version"], result.rehashed, result.flagged) == (PRINTS_VERSION, 1, 0)


async def test_a_field_type_comment_edited_in_a_referenced_class_flags_it(
    table: RefsTable, repo: _Repo
) -> None:
    """A field's `# type:` comment is code: editing it reads as a change of the class's
    members."""
    c0 = repo.commit({"a.py": INVOICE})
    await _baselined(table, c0, "a.py", "Invoice", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": INVOICE.replace("# type: int", "# type: float")})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], result.flagged) == ("changed", "members", 1)


@pytest.mark.parametrize(
    ("source", "name", "old", "new"),
    [
        (INVOICE, "Invoice", "list[str]", "list[bytes]"),
        (INVOICE, "Invoice", "in cents", "in euros"),
        (INVOICE, "Invoice", '\n    """The total, in cents."""', ""),
        (INVOICE, "Invoice", "in one currency", "in the payer's currency"),
        (HANDLER, "Handler", '"payout"', '"refund"'),
    ],
    ids=[
        "type-comment-in-a-method-body",
        "attribute-docstring-edited",
        "attribute-docstring-removed",
        "string-after-a-method-edited",
        "call-in-a-class-with-no-member",
    ],
)
async def test_an_edit_outside_the_own_print_of_a_referenced_class_is_quiet(
    table: RefsTable, repo: _Repo, source: str, name: str, old: str, new: str
) -> None:
    """A `# type:` comment in a method's body is a body edit, which the own print leaves
    as the method's placeholder, and a string statement of the class (an attribute
    docstring, a string after a method) does nothing and is left out of it. A class that
    declares no member has no own print, so an edit of its own statements leaves the
    prints a container is compared by: the exception `material_change` names."""
    c0 = repo.commit({"a.py": source})
    await _baselined(table, c0, "a.py", name, kind="class", def_kind="container")
    c1 = repo.commit({"a.py": source.replace(old, new)})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], result.quiet, result.flagged) == (
        "current",
        "",
        1,
        0,
    )


async def test_a_go_directive_added_to_a_referenced_function_reads_a_signature_change(
    table: RefsTable, repo: _Repo
) -> None:
    """A `//go:` directive is a comment the toolchain reads: it is code, and starts the
    function's head."""
    c0 = repo.commit({"b.go": PAY_GO})
    await _baselined(table, c0, "b.go", "Pay", kind="function", def_kind="leaf")
    c1 = repo.commit({"b.go": PAY_GO.replace("func Pay", "//go:noinline\nfunc Pay")})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], result.flagged) == ("changed", "signature", 1)


async def test_a_method_renamed_in_a_referenced_class_reads_changed_with_its_members(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(", "def close_account(")})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], row["last_change_commit"]) == (
        "changed",
        "members",
        c1,
    )
    assert row["sig_hash"] == row["checked_sig_hash"]
    assert row["members_sig_hash"] != row["checked_members_sig_hash"]
    assert "def close(self):" in row["members_before"]
    assert "def close_account(self):" in row["members_now"]
    assert result.flagged == 1
    # a later edit of a method body leaves the flag and the members it was read against
    c2 = repo.commit(
        {"a.py": ACCOUNT.replace("def close(", "def close_account(").replace("True", "1")}
    )
    again, _ = await _followed(table, c1, c2)
    assert (again["shown_state"], again["members_before"]) == ("changed", row["members_before"])
    # the code back as it was accepted: no longer stale, nothing left of the change
    c3 = repo.commit({"a.py": ACCOUNT})
    back, _ = await _followed(table, c2, c3)
    assert (back["shown_state"], back["change_kind"], back["last_change_commit"]) == (
        "current",
        "",
        "",
    )
    assert (back["members_before"], back["members_now"]) == ([], [])


async def test_a_parameter_added_reads_a_signature_change_with_both_heads(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "close", kind="function", def_kind="leaf")
    table.put(ref_row(table.live()[0], baseline_signature="def close(self):"))
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    row, _ = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], row["last_change_commit"]) == (
        "changed",
        "signature",
        c1,
    )
    assert (row["baseline_signature"], row["checked_signature"]) == (
        "def close(self):",
        "def close(self, now):",
    )
    assert (row["members_before"], row["members_now"]) == ([], [])


@pytest.mark.parametrize(
    ("was", "now"),
    [
        (ACCOUNT, ACCOUNT.replace("self.balance == 0", "not self.balance")),
        (ACCOUNT, CLOSE_DOCUMENTED),
        (CLOSE_DOCUMENTED, ACCOUNT),
    ],
    ids=["body-edited", "docstring-added", "docstring-removed"],
)
async def test_a_function_body_edit_or_its_docstring_added_or_removed_is_quiet(
    table: RefsTable, repo: _Repo, was: str, now: str
) -> None:
    c0 = repo.commit({"a.py": was})
    await _baselined(table, c0, "a.py", "close", kind="function", def_kind="leaf")
    c1 = repo.commit({"a.py": now})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["last_change_commit"], result.quiet) == ("current", "", 1)


async def test_a_message_without_a_grammar_reads_its_fields_and_ignores_comments(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"c.proto": CUSTOMER_PROTO})
    await _baselined(table, c0, "c.proto", "Customer", kind="struct", def_kind="container")
    c1 = repo.commit({"c.proto": CUSTOMER_PROTO.replace("the customer's id", "its id")})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], result.quiet) == ("current", 1)
    c2 = repo.commit(
        {
            "c.proto": CUSTOMER_PROTO.replace("the customer's id", "its id").replace(
                "int64", "string"
            )
        }
    )
    row, _ = await _followed(table, c1, c2)
    assert (row["shown_state"], row["change_kind"], row["last_change_commit"]) == (
        "changed",
        "members",
        c2,
    )
    assert "int64 id = 1;" in row["members_before"]
    assert "string id = 1;" in row["members_now"]


@pytest.mark.parametrize(
    ("old", "new", "members_now"),
    [
        ("PausedAt", "PausedSince", ["PausedSince int64", "RenewsAt int64"]),  # renamed
        # an embedded field names nothing, and is listed by its line
        (
            "\tPausedAt",
            "\tsync.Mutex\n\tPausedAt",
            ["sync.Mutex", "PausedAt int64", "RenewsAt int64"],
        ),
    ],
)
async def test_a_go_struct_field_renamed_or_embedded_reads_a_members_change_with_its_fields(
    table: RefsTable, repo: _Repo, old: str, new: str, members_now: list[str]
) -> None:
    """A Go type's fields are in its type, which `sig_hash` covers and `head_hash` does
    not: the ref reads its members changed, with the field lines before and now, and two
    equal heads."""
    c0 = repo.commit({"b.go": DISPATCHER_GO})
    await _baselined(table, c0, "b.go", "Dispatcher", kind="struct", def_kind="container")
    c1 = repo.commit({"b.go": DISPATCHER_GO.replace(old, new)})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], row["last_change_commit"]) == (
        "changed",
        "members",
        c1,
    )
    assert row["sig_hash"] == row["checked_sig_hash"]
    assert (row["members_before"], row["members_now"]) == (
        ["PausedAt int64", "RenewsAt int64"],
        members_now,
    )
    assert result.flagged == 1


@pytest.mark.parametrize(("path", "text", "name", "renamed", "kind", "def_kind"), RENAMES)
async def test_a_rename_without_a_grammar_reads_renamed(
    table: RefsTable,
    repo: _Repo,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    text: str,
    name: str,
    renamed: str,
    kind: str,
    def_kind: str,
) -> None:
    """The follow finds the definition under its new name, and no print the quiet-change
    rule compares holds the name: Renamed, never Changed."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    c0 = repo.commit({path: text})
    await _baselined(table, c0, path, name, kind=kind, def_kind=def_kind)
    c1 = repo.commit({path: text.replace(name, renamed)})
    row, result = await _followed(table, c0, c1)
    assert (row["state"], row["shown_state"], row["change_kind"]) == ("moved", "renamed", "")
    assert row["qualified_name"] == await _qualified(c1, path, renamed)
    assert (result.quiet, result.flagged) == (1, 1)


# each small definition above renamed to a name that shares none of its words past the
# words both begin with
UNRELATED = [
    (path, text, name, new, kind, def_kind)
    for (path, text, name, _, kind, def_kind), new in zip(
        RENAMES, ["escrows", "Patron", "Courier", "SavedList", "Refund period"], strict=True
    )
]


@pytest.mark.parametrize(("path", "text", "name", "renamed", "kind", "def_kind"), UNRELATED)
async def test_a_small_definition_renamed_to_an_unrelated_name_reads_unresolved(
    table: RefsTable,
    repo: _Repo,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    text: str,
    name: str,
    renamed: str,
    kind: str,
    def_kind: str,
) -> None:
    """Its text alone does not tell such a rename from a removal beside an addition: the
    ref reads unresolved, which flags nothing."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    c0 = repo.commit({path: text})
    await _baselined(table, c0, path, name, kind=kind, def_kind=def_kind)
    c1 = repo.commit({path: text.replace(name, renamed)})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], result.flagged) == ("unresolved", "", 0)


async def test_a_markdown_section_reads_changed_with_its_text(
    table: RefsTable, repo: _Repo
) -> None:
    """A section is what its text says: a sentence edited reads changed, with the lines
    before and now; a reflow is quiet."""
    runbook = RENAMES[-1][1]
    c0 = repo.commit({"r.md": runbook})
    await _baselined(table, c0, "r.md", "Refund window", kind="section", def_kind="leaf")
    c1 = repo.commit({"r.md": runbook.replace("are accepted for", "are accepted\nfor")})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], result.quiet) == ("current", 1)
    c2 = repo.commit({"r.md": runbook.replace("30 days", "14 days")})
    row, result = await _followed(table, c1, c2)
    assert (row["shown_state"], row["change_kind"], result.flagged) == ("changed", "members", 1)
    assert (row["members_before"], row["members_now"]) == (
        ["Refunds are accepted", "for 30 days."],
        ["Refunds are accepted for 14 days."],
    )


# a section with an intro, two subsections, a line past MEMBER_CHARS and more lines than
# MEMBERS_MAX
_HOLD = "A hold keeps the card authorization until the parcel ships, " * 3 + "and then it lapses."
GUIDE = (
    "# Guide\n\nRead this first.\n\n## Refunds\n\nRefunds are accepted for 30 days.\n\n"
    f"## Holds\n\n{_HOLD}\n\n" + "".join(f"- step {i}\n" for i in range(40)) + "\nThe end.\n"
)
_HOLD_HEAD, _HOLD_TAIL = _HOLD[:MEMBER_CHARS], _HOLD[MEMBER_CHARS:]


@pytest.mark.parametrize(
    ("old", "new", "before", "now"),
    [
        # a sentence in a subsection
        (
            "30 days",
            "14 days",
            ["## Refunds", "Refunds are accepted for 30 days.", "## Holds"],
            ["## Refunds", "Refunds are accepted for 14 days.", "## Holds"],
        ),
        # the section's own intro
        (
            "Read this first.",
            "Read this before anything.",
            ["Read this first.", "## Refunds"],
            ["Read this before anything.", "## Refunds"],
        ),
        # past the cut of a long line
        (
            "it lapses.",
            "it is released.",
            [_HOLD_HEAD, _HOLD_TAIL, "- step 0"],
            [_HOLD_HEAD, _HOLD_TAIL.replace("it lapses.", "it is released."), "- step 0"],
        ),
        # past the section's first MEMBERS_MAX lines
        ("The end.", "The last line.", ["- step 39", "The end."], ["- step 39", "The last line."]),
    ],
)
async def test_a_markdown_section_lists_its_lines_around_the_change(
    table: RefsTable, repo: _Repo, old: str, new: str, before: list[str], now: list[str]
) -> None:
    """A section changes with its text, its subsections' included, so its lists are its
    lines around the change: neither its subsections' headings alone nor its first lines,
    each cut at MEMBER_CHARS, which can be equal while the text is not."""
    c0 = repo.commit({"r.md": GUIDE})
    await _baselined(table, c0, "r.md", "Guide", kind="section", def_kind="leaf")
    c1 = repo.commit({"r.md": GUIDE.replace(old, new)})
    row, _ = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"]) == ("changed", "members")
    assert (row["members_before"], row["members_now"]) == (before, now)


async def test_a_markdown_section_changed_again_lists_its_newest_change(
    table: RefsTable, repo: _Repo
) -> None:
    """Where a section's lists start depends on the text now, so a later change is listed
    against the baseline read again, not against the lists of the first change."""
    c0 = repo.commit({"r.md": GUIDE})
    await _baselined(table, c0, "r.md", "Guide", kind="section", def_kind="leaf")
    c1 = repo.commit({"r.md": GUIDE.replace("30 days", "14 days")})
    first, _ = await _followed(table, c0, c1)
    assert first["members_now"][1] == "Refunds are accepted for 14 days."
    # the first change undone, another made at the end
    c2 = repo.commit({"r.md": GUIDE.replace("The end.", "The last line.")})
    again, _ = await _followed(table, c1, c2)
    assert (again["shown_state"], again["last_change_commit"]) == ("changed", c2)
    assert (again["members_before"], again["members_now"]) == (
        ["- step 39", "The end."],
        ["- step 39", "The last line."],
    )
    # a baseline that cannot be read again keeps the lists the row holds while they show
    # its newest change: a reflow is none
    _, path, name = anchor_follow.baseline_source(ref_row(again))
    table.put(ref_row(again, baseline_commit="f" * 40, baseline_path=path, baseline_name=name))
    reflowed = GUIDE.replace("The end.", "The last line.").replace("accepted for", "accepted\nfor")
    c3 = repo.commit({"r.md": reflowed})
    kept, _ = await _followed(table, c2, c3)
    assert (kept["last_change_commit"], kept["members_before"], kept["members_now"]) == (
        c2,
        again["members_before"],
        again["members_now"],
    )
    # a later change: its lists would need the baseline, and the held ones show the text
    # before it, so the section is listed at head from its start
    c4 = repo.commit({"r.md": GUIDE.replace("Read this first.", "Read this before anything.")})
    later, _ = await _followed(table, c3, c4)
    head = ["Read this before anything.", "## Refunds", "Refunds are accepted for 30 days."]
    head += ["## Holds", _HOLD_HEAD, _HOLD_TAIL]
    steps = [f"- step {i}" for i in range(MEMBERS_MAX - len(head))]
    assert (later["last_change_commit"], later["members_before"], later["members_now"]) == (
        c4,
        [],
        head + steps,
    )


async def test_a_markdown_section_whose_baseline_left_the_mirror_lists_its_lines_at_head(
    table: RefsTable, repo: _Repo
) -> None:
    """A current section whose baseline commit has left the mirror holds no lists to keep:
    a change lists the section at head from its start, as a container lists its members
    at head, and not two empty lists under a Changed state. Those lists stay until a
    later change, though none of them is the baseline's."""
    c0 = repo.commit({"r.md": GUIDE})
    row = await _baselined(table, c0, "r.md", "Guide", kind="section", def_kind="leaf")
    _, path, name = anchor_follow.baseline_source(ref_row(row))
    table.put(ref_row(row, baseline_commit="f" * 40, baseline_path=path, baseline_name=name))
    c1 = repo.commit({"r.md": GUIDE.replace("The end.", "The last line.")})
    changed, _ = await _followed(table, c0, c1)
    assert (changed["shown_state"], changed["change_kind"]) == ("changed", "members")
    head = ["Read this first.", "## Refunds", "Refunds are accepted for 30 days.", "## Holds"]
    head += [_HOLD_HEAD, _HOLD_TAIL]
    steps = [f"- step {i}" for i in range(MEMBERS_MAX - len(head))]
    assert (changed["members_before"], changed["members_now"]) == ([], head + steps)
    # a reflow of a listed line is no new change: read again, the lists would split it
    reflowed = GUIDE.replace("The end.", "The last line.").replace("accepted for", "accepted\nfor")
    c2 = repo.commit({"r.md": reflowed})
    kept, _ = await _followed(table, c1, c2)
    assert (kept["last_change_commit"], kept["members_before"], kept["members_now"]) == (
        c1,
        [],
        head + steps,
    )


async def test_a_graphql_reformat_is_quiet(table: RefsTable, repo: _Repo) -> None:
    c0 = repo.commit({"s.graphql": WISHLIST_GRAPHQL})
    await _baselined(table, c0, "s.graphql", "Wishlist", kind="struct", def_kind="container")
    reformatted = WISHLIST_GRAPHQL.replace(": ", " : ").replace("[String!]", "[ String! ]")
    c1 = repo.commit({"s.graphql": reformatted})
    row, result = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"], result.quiet) == ("current", "", 1)


async def test_a_class_moved_to_another_file_reads_current_at_its_new_path(
    table: RefsTable, repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def containing(self: RepoReads, base: str, head: str, literal: str, *, limit: int) -> Any:
        # the mirror's grep: the files the range added or changed that hold the word
        changed = git(repo.root, "diff", "--name-only", base, head).split()
        return [p for p in changed if literal in git(repo.root, "show", f"{head}:{p}")]

    monkeypatch.setattr(RepoReads, "containing", containing)
    rest = "TAX = 1\n"
    c0 = repo.commit({"a.py": ACCOUNT + "\n\n" + rest})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": rest, "b.py": ACCOUNT})
    moved, result = await _followed(table, c0, c1)
    assert (moved["path"], moved["state"], moved["shown_state"]) == ("b.py", "moved", "current")
    assert moved["qualified_name"] == await _qualified(c1, "b.py", "Account")
    assert (moved["declared"], moved["last_change_commit"], result.flagged) == (
        row["declared"],
        "",
        0,
    )


async def test_a_change_names_its_commit_in_a_pass_over_several(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    edited = ACCOUNT.replace("def close(self)", "def close(self, now)")
    c1 = repo.commit({"a.py": edited})
    c2 = repo.commit({"a.py": edited + "\n\nLIMIT = 3\n"})
    row, _ = await _followed(table, c0, c2)
    assert (row["shown_state"], row["last_change_commit"]) == ("changed", c1)
    # deleted, then its file edited again
    c3 = repo.commit({"a.py": "LIMIT = 3\n"})
    c4 = repo.commit({"a.py": "LIMIT = 4\n"})
    row, _ = await _followed(table, c2, c4)
    assert (row["shown_state"], row["last_change_commit"]) == ("missing", c3)


async def test_a_ref_changed_twice_in_one_pass_is_confirmed_at_the_second_change(
    table: RefsTable, repo: _Repo
) -> None:
    """The first edit is to a docstring alone, which is no change of the ref's: naming it
    would hide the change of the head."""
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    documented = ACCOUNT.replace("A billing account", "One account")
    c1 = repo.commit({"a.py": documented})
    edited = documented.replace("def close(self)", "def close(self, now)")
    c2 = repo.commit({"a.py": edited})
    c3 = repo.commit({"a.py": edited + "\n\nLIMIT = 3\n"})
    row, _ = await _followed(table, c0, c3)
    assert (row["shown_state"], row["last_change_commit"]) == ("changed", c2)

    view = RefView(readable=frozenset({RID}), names={RID: "acme/billing"})
    entry = {"org": ORG, "namespace": NS, "kind": "entity_type", "name": "customer"}
    stale: Any = [row]
    with pytest.raises(PreconditionFailedError) as refused:
        confirm._check(NamespaceConfirmOntologyInput(**entry, seen_commits=[c1]), stale, view)
    assert refused.value.extra["unseen"] == [{"ref": "acme/billing:a.py#Account", "commit": c2}]
    confirm._check(NamespaceConfirmOntologyInput(**entry, seen_commits=[c2]), stale, view)


async def test_a_file_ref_never_reads_changed_and_reads_missing_once_removed(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT, "b.py": "X = 1\n"})
    row = await _baselined(table, c0, "a.py", kind="", def_kind="file")
    assert (row["def_kind"], row["body_hash"], row["shown_state"]) == ("file", "file", "current")
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    result = RefsResult()
    files = _files()
    subject = OntologyRefs(ORG, CNS, c1, files, result)
    assert await anchor_follow.follow_to(subject, ORG, CNS, c0, c1, files, result)
    (row,) = table.live()
    assert row["shown_state"] == "current"
    c2 = repo.commit({"a.py": None})
    row, _ = await _followed(table, c1, c2)
    assert (row["shown_state"], row["last_change_commit"]) == ("missing", c2)


async def test_write_covered_keeps_the_time_a_lost_row_was_lost_at(
    table: RefsTable, repo: _Repo
) -> None:
    head = repo.commit({"a.py": ACCOUNT})
    then = "c" * 40
    base = ref_row(org=ORG, code_namespace=CNS, namespace=NS, kind="entity_type",
                   name="customer", fingerprint_version="1", checked_commit=then, checked_at=T0)  # fmt: skip
    lost = ref_row(base, path="gone.py", state="missing", shown_state="missing")
    fresh = ref_row(base, path="a.py", state="fresh", shown_state="current")
    table.put(lost, fresh)
    subject = OntologyRefs(ORG, CNS, head, _files(), RefsResult())
    await subject.write_covered(ORG, CNS, [lost, fresh], head)
    by_path = {r["path"]: r for r in table.live()}
    assert (by_path["gone.py"]["checked_at"], by_path["gone.py"]["checked_commit"]) == (T0, then)
    assert by_path["a.py"]["checked_at"] > T0
    assert by_path["a.py"]["checked_commit"] == head
    assert {r["covered"] for r in table.live()} == {1}


async def test_a_prints_version_bump_rehashes_without_a_flag(table: RefsTable, repo: _Repo) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": ACCOUNT.replace("return True", "return 1")})
    row, _ = await _followed(table, c0, c1)
    table.put(ref_row(row, prints_version=0, members_sig_hash="", checked_members_sig_hash=""))
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, c1, _files(), result), until=math.inf)
    (now,) = table.live()
    assert (now["shown_state"], now["prints_version"], now["checked_commit"]) == (
        "current",
        PRINTS_VERSION,
        c1,
    )
    assert now["members_sig_hash"] == now["checked_members_sig_hash"] != ""
    assert (result.rehashed, result.flagged) == (1, 0)


@pytest.mark.parametrize(
    ("path", "text", "name", "edit", "kind", "def_kind", "read", "settled"),
    [
        # a Go struct's field renamed: a change of its head, with no members listed
        (
            "b.go", DISPATCHER_GO, "Dispatcher", ("PausedAt", "PausedSince"), "struct",
            "container", "signature",
            ("changed", "changed", "members", ["PausedAt int64", "RenewsAt int64"],
             ["PausedSince int64", "RenewsAt int64"]),
        ),
        # a SQL table renamed: a change of its columns
        (
            *RENAMES[0][:3], ("payment_holds", "card_holds"), "table", "leaf", "columns",
            ("moved", "renamed", "", [], []),
        ),
        # a GraphQL type reformatted: a change of its members
        (
            "s.graphql", WISHLIST_GRAPHQL, "Wishlist", (": ", " : "), "struct", "container",
            "members", ("fresh", "current", "", [], []),
        ),
        # a sentence in a section's subsection: a change of its lines, listed around it
        (
            "r.md", GUIDE, "Guide", ("30 days", "14 days"), "section", "leaf", "signature",
            ("changed", "changed", "members",
             ["## Refunds", "Refunds are accepted for 30 days.", "## Holds"],
             ["## Refunds", "Refunds are accepted for 14 days.", "## Holds"]),
        ),
        # the same, read as a change of its members, which version 1 listed as a
        # container's: its subsections' headings, equal before and now
        (
            "r.md", GUIDE, "Guide", ("30 days", "14 days"), "section", "leaf", "members",
            ("changed", "changed", "members",
             ["## Refunds", "Refunds are accepted for 30 days.", "## Holds"],
             ["## Refunds", "Refunds are accepted for 14 days.", "## Holds"]),
        ),
    ],
    ids=["go-field-rename", "sql-rename", "graphql-reformat", "md-section-text",
         "md-section-headings"],
)  # fmt: skip
async def test_a_change_version_1_of_the_prints_read_settles_as_this_build_reads_it(
    table: RefsTable,
    repo: _Repo,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    text: str,
    name: str,
    edit: tuple[str, str],
    kind: str,
    def_kind: str,
    read: str,
    settled: tuple[Any, ...],
) -> None:
    """Version 1 of the prints read each edit as a material change of the kind `read`,
    and listed a section's members as a container's. `settle_owed` prints such a row
    again and settles it as this build reads the edit, flagging nothing."""
    from server.settings import settings

    async def container_lists(
        self: OntologyRefs,
        r: RefRow,
        base: tuple[str, str, str],
        now: tuple[str, str, str],
        *,
        newest: bool,
    ) -> tuple[list[str], list[str]]:
        before = r["members_before"] or await self._members(*base)
        return before, await self._members(*now)

    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    c0 = repo.commit({path: text})
    await _baselined(table, c0, path, name, kind=kind, def_kind=def_kind)
    c1 = repo.commit({path: text.replace(*edit)})
    with monkeypatch.context() as v1:
        # the row as version 1 wrote it
        v1.setattr(OntologyRefs, "_material", staticmethod(lambda r, a, b: True))
        v1.setattr(follow, "change_kind", lambda symbol_kind, a, b: read)
        v1.setattr(OntologyRefs, "_member_lists", container_lists)
        row, _ = await _followed(table, c0, c1)
    assert (row["shown_state"], row["change_kind"]) == ("changed", read)
    table.put(ref_row(row, prints_version=1))
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, c1, _files(), result), until=math.inf)
    (now,) = table.live()
    shown = ("state", "shown_state", "change_kind", "members_before", "members_now")
    assert tuple(now[f] for f in shown) == settled
    assert (now["prints_version"], result.rehashed, result.flagged) == (PRINTS_VERSION, 1, 0)


_PRINT_KEYS = ("sig_hash", "doc_blind_hash", "own_hash", "members_sig_hash")


def _baseline_prints(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(row[k] for k in _PRINT_KEYS)


async def _printed_at(commit: str, path: str, name: str, def_kind: str) -> tuple[str, ...]:
    """The prints of `name` at `commit` under this build's rules, as the follow takes them."""
    subject = OntologyRefs(ORG, CNS, commit, _files(), RefsResult())
    prints = await subject._prints_at(commit, path, name, def_kind)
    assert prints is not None
    return (prints.sig, prints.doc_blind, prints.own, prints.members_sig)


async def test_a_move_keeps_the_baseline_it_printed_again_under_this_builds_rules(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    # printed under older rules, which had no members print
    table.put(ref_row(row, prints_version=0, members_sig_hash="", checked_members_sig_hash=""))
    # the class moves down its file unchanged: the follow meets it as a move, before any
    # settle of owed rows prints it again
    c1 = repo.commit({"a.py": "X = 1\n\n\n" + ACCOUNT})
    moved, _ = await _followed(table, c0, c1)
    assert moved["start_line"] != row["start_line"]
    assert moved["prints_version"] == PRINTS_VERSION
    expected = await _printed_at(c0, "a.py", row["qualified_name"], "container")
    assert _baseline_prints(moved) == expected
    assert moved["members_sig_hash"] != ""
    # a method body edit after it is read against that baseline: quiet
    c2 = repo.commit({"a.py": "X = 1\n\n\n" + ACCOUNT.replace("return True", "return 1")})
    edited, result = await _followed(table, c1, c2)
    assert (edited["shown_state"], result.quiet, result.flagged) == ("current", 1, 0)


async def test_a_change_keeps_the_baseline_it_printed_again_under_this_builds_rules(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    table.put(ref_row(row, prints_version=0, members_sig_hash="", checked_members_sig_hash=""))
    c1 = repo.commit({"a.py": ACCOUNT.replace("class Account:", "class Account(Base):")})
    changed, _ = await _followed(table, c0, c1)
    assert (changed["shown_state"], changed["change_kind"]) == ("changed", "signature")
    assert changed["prints_version"] == PRINTS_VERSION
    expected = await _printed_at(c0, "a.py", row["qualified_name"], "container")
    assert _baseline_prints(changed) == expected


@pytest.mark.parametrize("rules", ["current", "older"])
async def test_an_edit_after_an_exact_rename_is_read_against_the_renamed_text(
    table: RefsTable, repo: _Repo, rules: str
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    baselined = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    if rules == "older":
        # printed under older rules, which had no members print: the rename takes this
        # build's prints from the renamed text, and the row is no longer owed
        table.put(ref_row(baselined, prints_version=0, members_sig_hash=""))
    renamed = ACCOUNT.replace("class Account:", "class Ledger:")
    c1 = repo.commit({"a.py": renamed})
    row, _ = await _followed(table, c0, c1)
    assert (row["shown_state"], row["baseline_commit"], row["prints_version"]) == (
        "renamed",
        c1,
        PRINTS_VERSION,
    )
    # the baseline is the renamed text, its prints with it: what a re-hash prints there
    expected = await _printed_at(c1, "a.py", row["qualified_name"], "container")
    assert _baseline_prints(row) == expected
    # a method body edit, then a docstring edit, of the renamed class: each is quiet
    edited, checked = renamed, c1
    for old, new in (("return True", "return 1"), ("A billing", "One")):
        edited = edited.replace(old, new)
        commit = repo.commit({"a.py": edited})
        now, result = await _followed(table, checked, commit)
        assert (now["shown_state"], now["change_kind"], now["last_change_commit"]) == (
            "renamed",
            "",
            row["last_change_commit"],
        )
        assert (now["members_before"], result.quiet, result.flagged) == ([], 1, 0)
        checked = commit


def _unprintable(row: dict[str, Any], gone: str) -> RefRow:
    """`row` printed under older rules, which had no members print, whose baseline cannot
    be printed again: its commit has left the mirror since, or does not hold it."""
    commit, path, name = anchor_follow.baseline_source(ref_row(row))
    if gone == "commit":
        commit = "f" * 40
    else:
        name += "Gone"
    return ref_row(
        row,
        prints_version=0,
        members_sig_hash="",
        checked_members_sig_hash="",
        baseline_commit=commit,
        baseline_path=path,
        baseline_name=name,
    )


@pytest.mark.parametrize("gone", ["commit", "definition"])
async def test_a_change_whose_baseline_cannot_be_printed_again_is_baselined_at_head(
    table: RefsTable, repo: _Repo, gone: str
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    table.put(_unprintable(row, gone))
    c1 = repo.commit({"a.py": ACCOUNT.replace("return True", "return 1")})
    now, result = await _followed(table, c0, c1)
    # no old-rules print is compared with this build's: taken at head, flagging nothing
    assert (now["shown_state"], now["change_kind"], now["last_change_commit"]) == (
        "current",
        "",
        "",
    )
    assert (now["baseline_commit"], now["prints_version"]) == (c1, PRINTS_VERSION)
    assert _baseline_prints(now) == await _printed_at(
        c1, "a.py", row["qualified_name"], "container"
    )
    assert (result.flagged, result.baselined_at_head) == (0, 1)
    assert result.errors and "cannot be printed again" in result.errors[0]


@pytest.mark.parametrize("gone", ["commit", "definition"])
async def test_a_move_whose_baseline_cannot_be_printed_again_takes_it_at_head_unreported(
    table: RefsTable, repo: _Repo, gone: str
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    table.put(_unprintable(row, gone))
    # the class moves down its file unchanged: the text at head has the baseline's
    # fingerprint, so its prints are the baseline's and nothing is lost
    c1 = repo.commit({"a.py": "X = 1\n\n\n" + ACCOUNT})
    moved, result = await _followed(table, c0, c1)
    assert moved["start_line"] != row["start_line"]
    assert (moved["shown_state"], moved["baseline_commit"], moved["prints_version"]) == (
        "current",
        c1,
        PRINTS_VERSION,
    )
    assert _baseline_prints(moved) == await _printed_at(
        c1, "a.py", row["qualified_name"], "container"
    )
    assert (result.errors, result.baselined_at_head, result.flagged) == ([], 0, 0)


async def test_a_rehash_whose_baseline_left_the_mirror_is_baselined_at_head(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    row = await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    table.put(ref_row(row, prints_version=0, anchored_commit="f" * 40))
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, c0, _files(), result), until=math.inf)
    (now,) = table.live()
    assert (now["shown_state"], now["anchored_commit"], now["prints_version"]) == (
        "current",
        c0,
        PRINTS_VERSION,
    )
    assert (result.rehashed, result.baselined_at_head) == (0, 1)
    assert result.errors and "cannot be printed again" in result.errors[0]


@pytest.mark.parametrize("gone", ["commit", "definition"])
async def test_a_flagged_change_whose_baseline_cannot_be_printed_again_keeps_its_flag(
    table: RefsTable, repo: _Repo, gone: str
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    edited = ACCOUNT.replace("def close(", "def close_account(")
    c1 = repo.commit({"a.py": edited})
    flagged, _ = await _followed(table, c0, c1)
    assert (flagged["shown_state"], flagged["change_kind"]) == ("changed", "members")
    table.put(_unprintable(flagged, gone))
    # a method body edit, then a docstring edit: there is no false flag to avoid, and no
    # baseline to read either as quiet against, so the flag, its kind, its members and
    # its commit stay
    checked = c1
    for old, new in (("return True", "return 1"), ("A billing", "One")):
        edited = edited.replace(old, new)
        commit = repo.commit({"a.py": edited})
        now, result = await _followed(table, checked, commit)
        assert (now["shown_state"], now["change_kind"], now["last_change_commit"]) == (
            "changed",
            "members",
            c1,
        )
        assert (now["members_before"], now["state_since"]) == (
            flagged["members_before"],
            flagged["state_since"],
        )
        assert (result.quiet, result.flagged) == (0, 0)
        assert await settle_owed(OntologyRefs(ORG, CNS, commit, _files(), result), until=math.inf)
        checked = commit
    # settled: no baseline prints under this build's rules, and its checked ones
    (now,) = table.live()
    assert (now["shown_state"], now["prints_version"]) == ("changed", PRINTS_VERSION)
    assert _baseline_prints(now) == ("", "", "", "")
    checked_prints = tuple(now[f"checked_{k}"] for k in _PRINT_KEYS)
    assert checked_prints == await _printed_at(checked, "a.py", now["qualified_name"], "container")
    # the code comes back to the text it was flagged against: the flag clears, and that
    # text at head is its baseline now
    c4 = repo.commit({"a.py": ACCOUNT})
    back, _ = await _followed(table, checked, c4)
    assert (back["shown_state"], back["change_kind"], back["last_change_commit"]) == (
        "current",
        "",
        "",
    )
    assert (back["baseline_commit"], back["prints_version"]) == (c4, PRINTS_VERSION)
    assert _baseline_prints(back) == await _printed_at(
        c4, "a.py", back["qualified_name"], "container"
    )
    # so a change of its head after it reads Changed
    c5 = repo.commit({"a.py": ACCOUNT.replace("class Account:", "class Account(Base):")})
    signed, _ = await _followed(table, c4, c5)
    assert (signed["shown_state"], signed["change_kind"], signed["last_change_commit"]) == (
        "changed",
        "signature",
        c5,
    )


@pytest.mark.parametrize("later", ["body", "head"])
@pytest.mark.parametrize("shown", ["changed", "renamed", "missing"])
async def test_a_flagged_rehash_whose_baseline_left_the_mirror_keeps_its_flag(
    table: RefsTable, repo: _Repo, shown: str, later: str
) -> None:
    # the head that flags it ('' removes its file), and a later change of that head
    heads = {
        "changed": ("class Account(Base):", "class Account(Base, Mixin):"),
        "renamed": ("class Ledger:", "class Ledger(Base):"),
        "missing": ("", "class Account(Base):"),
    }
    flag, changed_head = heads[shown]
    c0 = repo.commit({"a.py": ACCOUNT, "b.py": "TAX = 1\n"})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": ACCOUNT.replace("class Account:", flag) if flag else None})
    flagged, _ = await _followed(table, c0, c1)
    assert flagged["shown_state"] == shown
    table.put(_unprintable(flagged, "commit"))
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, c1, _files(), result), until=math.inf)
    (now,) = table.live()
    kept = ("state", "shown_state", "state_since", "change_kind", "last_change_commit")
    place = ("path", "qualified_name", "anchored_path", "anchored_name", "anchored_commit")
    for k in (*kept, *place, "body_hash", "checked_commit", "covered"):
        assert now[k] == flagged[k], k
    assert (now["prints_version"], _baseline_prints(now)) == (PRINTS_VERSION, ("", "", "", ""))
    assert (result.rehashed, result.baselined_at_head, result.flagged) == (0, 0, 0)
    assert result.errors and "its flag is kept" in result.errors[0]
    # then a method body edit, or a change of its head; a Missing ref's code comes back
    # with either
    text = ACCOUNT.replace("class Account:", flag or "class Account:")
    if later == "head":
        text = ACCOUNT.replace("class Account:", changed_head)
    c2 = repo.commit({"a.py": text.replace("return True", "return 1")})
    edited, _ = await _followed(table, c1, c2)
    expected = {
        # nothing to read a body edit as quiet against: the flag, its kind and commit stay
        ("changed", "body"): ("changed", "signature", c1),
        # read against the renamed text it was last checked at: quiet, and Renamed by
        # its place
        ("renamed", "body"): ("renamed", "", c1),
        # its code back with a quiet change of the text it was removed at
        ("missing", "body"): ("current", "", ""),
    }.get((shown, later), ("changed", "signature", c2))
    assert (edited["shown_state"], edited["change_kind"], edited["last_change_commit"]) == expected
    if edited["shown_state"] == shown:
        assert edited["state_since"] == flagged["state_since"]


@pytest.mark.parametrize("shown", ["renamed", "missing"])
async def test_a_flag_kept_over_a_fingerprint_bump_reads_no_change_by_itself(
    table: RefsTable, repo: _Repo, monkeypatch: pytest.MonkeyPatch, shown: str
) -> None:
    state = _State()  # the follow's parked paths, read by the retry
    monkeypatch.setattr(memory_links, "CodeRepo", lambda *_: state)
    c0 = repo.commit({"a.py": ACCOUNT, "b.py": "TAX = 1\n"})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    renamed = ACCOUNT.replace("class Account:", "class Ledger:")
    c1 = repo.commit({"a.py": renamed if shown == "renamed" else None})
    flagged, _ = await _followed(table, c0, c1)
    assert flagged["shown_state"] == shown
    # hashed under older fingerprint rules, its baseline commit since gone
    older: dict[str, Any] = {
        "fingerprint_version": "older",
        "body_hash": "old",
        "checked_hash": "old",
    }
    table.put(ref_row(_unprintable(flagged, "commit"), **older))
    # a line added below the renamed class, or the removed code back as it was: the
    # follow parks the file until the row is hashed again, and the retry rechecks it
    c2 = repo.commit({"a.py": renamed + "\nX = 1\n" if shown == "renamed" else ACCOUNT})
    result = RefsResult()
    files = _files()
    subject = OntologyRefs(ORG, CNS, c2, files, result)
    assert await anchor_follow.follow_to(subject, ORG, CNS, c1, c2, files, result)
    assert await settle_owed(subject, until=math.inf)
    await anchor_follow.retry_unparsed(subject, ORG, CNS, c2, files, result)
    (now,) = table.live()
    expected = {"renamed": ("renamed", "", c1), "missing": ("current", "", "")}[shown]
    assert (now["shown_state"], now["change_kind"], now["last_change_commit"]) == expected
    # rechecked, and baselined at the text it was found at
    version = fingerprint_version()
    assert (now["checked_commit"], now["baseline_commit"], now["fingerprint_version"]) == (
        c2,
        c2,
        version,
    )
    assert result.flagged == 0


@pytest.mark.parametrize("shown", ["renamed", "missing"])
async def test_a_flag_kept_with_no_prints_reads_changed_after_a_fingerprint_bump(
    table: RefsTable, repo: _Repo, monkeypatch: pytest.MonkeyPatch, shown: str
) -> None:
    """With its checked commit gone too, nothing gives the kept row the baseline's
    fingerprint under new rules: the recheck after a fingerprint rule change reads the
    code against the old one, and the row reads Changed with nothing material changed."""
    state = _State()  # the follow's parked paths, read by the retry
    monkeypatch.setattr(memory_links, "CodeRepo", lambda *_: state)
    c0 = repo.commit({"a.py": ACCOUNT, "b.py": "TAX = 1\n"})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    renamed = ACCOUNT.replace("class Account:", "class Ledger:")
    c1 = repo.commit({"a.py": renamed if shown == "renamed" else None})
    flagged, _ = await _followed(table, c0, c1)
    older: dict[str, Any] = {
        "fingerprint_version": "older",
        "body_hash": "old",
        "checked_hash": "old",
        "checked_commit": "f" * 40,
    }
    table.put(ref_row(_unprintable(flagged, "commit"), **older))
    c2 = repo.commit({"a.py": renamed + "\nX = 1\n" if shown == "renamed" else ACCOUNT})
    result = RefsResult()
    files = _files()
    subject = OntologyRefs(ORG, CNS, c2, files, result)
    assert await anchor_follow.follow_to(subject, ORG, CNS, c1, c2, files, result)
    assert await settle_owed(subject, until=math.inf)
    await anchor_follow.retry_unparsed(subject, ORG, CNS, c2, files, result)
    (now,) = table.live()
    assert (now["shown_state"], now["change_kind"], now["last_change_commit"]) == (
        "changed",
        "signature",
        c2,
    )


async def test_a_ref_removed_while_changed_reads_changed_when_that_code_comes_back(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT, "b.py": "TAX = 1\n"})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    changed = ACCOUNT.replace("class Account:", "class Account(Base):")
    c1 = repo.commit({"a.py": changed})
    await _followed(table, c0, c1)
    c2 = repo.commit({"a.py": None})
    missing, _ = await _followed(table, c1, c2)
    assert missing["shown_state"] == "missing"
    table.put(_unprintable(missing, "commit"))
    assert await settle_owed(OntologyRefs(ORG, CNS, c2, _files(), RefsResult()), until=math.inf)
    # the text it was removed at is not its baseline's, so nothing stands in for the
    # baseline: the changed code back is not quiet against itself
    c3 = repo.commit({"a.py": changed})
    back, result = await _followed(table, c2, c3)
    assert (back["shown_state"], back["change_kind"], back["last_change_commit"]) == (
        "changed",
        "signature",
        c3,
    )
    assert (result.quiet, result.flagged) == (0, 1)


@pytest.mark.parametrize("later", ["body", "head"])
@pytest.mark.parametrize("shown", ["changed", "renamed", "missing"])
async def test_a_kept_flag_whose_checked_commit_left_the_mirror_reads_any_change_as_new(
    table: RefsTable, repo: _Repo, shown: str, later: str
) -> None:
    """A flagged row whose baseline cannot be printed again and whose checked commit has
    left the mirror too keeps its flag with no prints. Nothing stands in for its baseline
    and nothing tells a change from its last check, so its next change, a method body
    edit included, reads Changed at that change's commit: a Renamed or Missing ref as a
    change of its head, a Changed one keeping its kind."""
    # the head that flags it ('' removes its file), and a later change of that head
    heads = {
        "changed": ("class Account(Base):", "class Account(Base, Mixin):"),
        "renamed": ("class Ledger:", "class Ledger(Base):"),
        "missing": ("", "class Account(Base):"),
    }
    flag, changed_head = heads[shown]
    c0 = repo.commit({"a.py": ACCOUNT, "b.py": "TAX = 1\n"})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": ACCOUNT.replace("class Account:", flag) if flag else None})
    flagged, _ = await _followed(table, c0, c1)
    assert flagged["shown_state"] == shown
    # printed under older rules; a rewrite took its baseline commit and the commit it was
    # last checked at
    table.put(ref_row(_unprintable(flagged, "commit"), checked_commit="f" * 40))
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, c1, _files(), result), until=math.inf)
    (now,) = table.live()
    kept = ("state", "shown_state", "state_since", "change_kind", "last_change_commit")
    for k in (*kept, "body_hash", "checked_hash"):
        assert now[k] == flagged[k], k
    checked_prints = tuple(now[f"checked_{k}"] for k in _PRINT_KEYS)
    assert (now["checked_commit"], now["prints_version"]) == ("f" * 40, PRINTS_VERSION)
    assert (_baseline_prints(now), checked_prints) == (("", "", "", ""), ("", "", "", ""))
    assert result.errors and "its flag is kept" in result.errors[0]
    # a method body edit, or a change of its head; a Missing ref's code comes back with it
    head = changed_head if later == "head" else flag or "class Account:"
    text = ACCOUNT.replace("class Account:", head).replace("return True", "return 1")
    c2 = repo.commit({"a.py": text})
    edited, _ = await _followed(table, c1, c2)
    kind = flagged["change_kind"] or "signature"
    assert (edited["shown_state"], edited["change_kind"], edited["last_change_commit"]) == (
        "changed",
        kind,
        c2,
    )
    # and no checked text stood in for the baseline, which stays where it was
    place = ("baseline_commit", "baseline_path", "baseline_name", *_PRINT_KEYS)
    assert [edited[k] for k in place] == [now[k] for k in place]


async def test_a_lost_rehash_whose_checked_commit_left_the_mirror_reads_the_baseline(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    c1 = repo.commit({"a.py": "TAX = 1\n"})
    lost, _ = await _followed(table, c0, c1)
    assert lost["state"] in anchor_follow.LOST_STATES
    # printed under older rules; a rewrite took the commit it was last read at
    table.put(ref_row(lost, prints_version=0, checked_commit="f" * 40))
    result = RefsResult()
    assert await settle_owed(OntologyRefs(ORG, CNS, c1, _files(), result), until=math.inf)
    (now,) = table.live()
    assert (now["state"], now["checked_commit"], now["prints_version"]) == (
        lost["state"],
        "f" * 40,
        PRINTS_VERSION,
    )
    # the checked text is read as the baseline: every checked print is the baseline's
    checked = tuple(now[f"checked_{k}"] for k in _PRINT_KEYS)
    assert (now["checked_hash"], checked) == (now["body_hash"], _baseline_prints(now))
    assert _baseline_prints(now) == await _printed_at(
        c0, "a.py", lost["qualified_name"], "container"
    )
    assert (result.rehashed, result.baselined_at_head, result.errors) == (1, 0, [])


async def test_a_change_again_of_a_row_printed_under_other_rules_keeps_its_commit(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "Account", kind="class", def_kind="container")
    renamed = ACCOUNT.replace("def close(", "def close_account(")
    c1 = repo.commit({"a.py": renamed})
    row, _ = await _followed(table, c0, c1)
    assert (row["shown_state"], row["last_change_commit"]) == ("changed", c1)
    # its prints made under older rules, which had no members print
    table.put(ref_row(row, prints_version=0, members_sig_hash="", checked_members_sig_hash=""))
    # a method body edit since the last check: the change to read is still c1's
    c2 = repo.commit({"a.py": renamed.replace("return True", "return 1")})
    again, result = await _followed(table, c1, c2)
    assert (again["shown_state"], again["change_kind"], again["last_change_commit"]) == (
        "changed",
        "members",
        c1,
    )
    assert (again["prints_version"], result.errors) == (PRINTS_VERSION, [])


async def test_a_raced_move_writes_nothing_over_the_newer_version(
    table: RefsTable, repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "close", kind="function", def_kind="leaf")
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    result = RefsResult()
    files = _files()
    subject = OntologyRefs(ORG, CNS, c1, files, result)
    current = subject.current
    kept: list[Any] = []

    async def raced(org: str, moves: Any) -> Any:
        # a confirm lands between the follow's read and its write
        (read,) = table.live()
        table.put(ref_row(read, confirmed_by="admin@x", confirmed_note="still holds"))
        kept.extend(await current(org, moves))
        return kept

    monkeypatch.setattr(subject, "current", raced)
    assert await anchor_follow.follow_to(subject, ORG, CNS, c0, c1, files, result)
    (row,) = table.live()
    assert kept == []
    assert (row["confirmed_by"], row["shown_state"], row["checked_commit"]) == (
        "admin@x",
        "current",
        c0,
    )


async def test_a_rehash_that_lands_changed_takes_its_checked_commit(
    table: RefsTable, repo: _Repo
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT})
    await _baselined(table, c0, "a.py", "close", kind="function", def_kind="leaf")
    c1 = repo.commit({"a.py": ACCOUNT.replace("def close(self)", "def close(self, now)")})
    (row,) = table.live()
    # checked at c1 under older rules that took the change for a quiet one
    table.put(ref_row(row, checked_commit=c1, fingerprint_version="older", prints_version=0))
    assert await settle_owed(OntologyRefs(ORG, CNS, c1, _files(), RefsResult()), until=math.inf)
    (now,) = table.live()
    assert (now["shown_state"], now["change_kind"], now["last_change_commit"]) == (
        "changed",
        "signature",
        c1,
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    for module in (anchor_follow, follow, refs_pass):
        monkeypatch.setattr(module, "time", seam)
    return clock


async def test_a_backlog_longer_than_a_slice_still_flags_a_late_change(
    table: RefsTable, repo: _Repo, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    c0 = repo.commit({"a.py": ACCOUNT, "b.py": ACCOUNT.replace("Account", "Ledger")})
    for path, name in (("a.py", "Account"), ("b.py", "Ledger")):
        await _baselined(table, c0, path, name, kind="class", def_kind="container", term=name)
    await memory_links.set_checked_head(ORG, CNS, c0, mark=follow.CHECKED_MARK)
    # a fingerprint bump: every row is owed, and one page settles per slice
    table.inserted = [r | {"fingerprint_version": "older"} for r in table.inserted]
    monkeypatch.setattr(follow, "BASELINE_PAGE", 1)
    owed = store.owed

    async def slow_owed(*args: Any, **kw: Any) -> Any:
        clock.advance(refs_pass.REPO_SLICE_S)  # a page takes the whole slice
        return await owed(*args, **kw)

    monkeypatch.setattr(store, "owed", slow_owed)
    # the change lands on the row the first slice does not reach
    c1 = repo.commit(
        {"b.py": ACCOUNT.replace("Account", "Ledger").replace("def close(", "def shut(")}
    )
    results = []
    for _ in range(4):
        result = RefsResult()
        files = _files()
        subject = OntologyRefs(ORG, CNS, c1, files, result)
        left = await refs_pass._slice(
            subject, ORG, CNS, c1, files, result, clock.monotonic() + refs_pass.REPO_SLICE_S
        )
        results.append(left)
        clock.advance(refs_pass.REPO_YIELD_S)
    assert results[0] is True  # the backlog went on past the first slice
    by_path = {r["path"]: r for r in table.live()}
    assert {r["fingerprint_version"] for r in by_path.values()} == {fingerprint_version()}
    assert (by_path["b.py"]["shown_state"], by_path["b.py"]["last_change_commit"]) == (
        "changed",
        c1,
    )
    assert by_path["a.py"]["shown_state"] == "current"


async def test_the_lost_window_counts_from_state_since_and_pending_rows_are_never_uncovered() -> (
    None
):
    ch = RecordingCH().on("FROM loom.ontology_code_refs", [])
    await store.lost(ORG, CNS, days=30, ch=ch)  # type: ignore[arg-type]
    await store.uncovered(ORG, CNS, "h", after=None, limit=10, ch=ch)  # type: ignore[arg-type]
    lost, uncovered = (
        s.sql.split(" WHERE ", 1)[1] for s in ch.statements("FROM loom.ontology_code_refs")
    )
    assert "state_since >= now64(3) - toIntervalDay" in lost and "checked_at" not in lost
    assert "state != 'pending'" in uncovered and "fingerprint_version != ''" in uncovered
