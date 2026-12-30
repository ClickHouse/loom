"""A grant's expiry is enforced in reads, so every read that decides liveness folds it and
every writer of a grant row decides it.

The reads: a statement on `loom.namespace_grants` under server/ that tests
`revoked_at IS NULL` itself, without `UNENDED_GRANT` or `LIVE_GRANT`, is one that rewrites
or reserves, listed with its reason. A WHERE fragment handed to a read that names the table
itself (`_WHERE_READS`) counts as a statement on it. The writers: every caller of the grant
store's inserts, `insert_admin_grant` and `grant_self_admin`, listed with what it writes,
and every write of the table outside the store, which refuses a row that leaves either
column out (`grant_sql.refuse_undecided`)."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"
TABLE = "loom.namespace_grants"
STORE = "server.identity.store.grants"

# Reads that keep an expired row: they rewrite it or hold its name.
REWRITES = {
    "server/identity/store/grants.py:grant_spellings_in_org": (
        "revoking a person's grants needs each stored spelling, including expired grants"
    ),
    "server/identity/store/grants.py:live_rows_of": "a person's revocation rewrites its rows",
    "server/identity/app/claim_release.py:_release": "revokes a released namespace's grants",
    "server/identity/app/token_grants.py:_live_grants": "a token's revocation rewrites them",
    "server/auth/self_signup.py:_HELD_ACCOUNTS": "a grant, expired or not, keeps a name in use",
    "server/auth/self_signup.py:_HEADS_HELD": "a grant, expired or not, keeps a name in use",
}

NONE = "a new grant that replaces no live one: no expiry, no reason"
CARRIED = "rewrites a row, carrying its expiry and reason"
# Every caller of the store's writes and of the two admin-grant helpers, with its rule.
WRITERS = {
    "server/cli/instance_import.py:_write_grants": "the bundle's values",
    "server/code/app/repo_admin.py:_store_entry": NONE,
    "server/identity/app/account_admin.py:_carry_revoked": "the address's row, revoked",
    "server/identity/app/claim_release.py:_release": CARRIED,
    "server/identity/app/collections.py:_write_new": NONE,
    "server/identity/app/grants.py:_decide_request": CARRIED,
    "server/identity/app/grants.py:_write_grant": "what grants.create is sent",
    "server/identity/app/grants.py:_write_revoke": CARRIED,
    "server/identity/app/grants.py:adopt_namespace": NONE,
    "server/identity/app/grants.py:forget_granter": CARRIED + ", the reason blanked",
    "server/identity/app/grants.py:revoke_subject": CARRIED + "; an erasure blanks the reason",
    "server/identity/app/namespace.py:_after_registered": NONE,
    "server/identity/app/namespace.py:insert_admin_grant": NONE,
    "server/identity/app/namespace_autoregister.py:ensure_registered": NONE,
    "server/identity/app/namespace_membership.py:_drop": CARRIED,
    "server/identity/app/namespace_membership.py:_join": NONE + "; an elevation request " + CARRIED,
    "server/identity/app/namespace_snapshot.py:handle_namespace_restore": (
        "the snapshot's expiry and reason"
    ),
    "server/identity/app/registration.py:grant_self_admin": NONE,
    "server/identity/app/token_grants.py:grant_restricted_to_token": NONE,
    "server/identity/app/token_grants.py:revoke_token_grants": CARRIED,
    "server/tracker/app/sources.py:_make_admin": NONE,
}
_HELPERS = {"insert_admin_grant", "grant_self_admin"}
# Reads that take a WHERE fragment on the grants table, which never names the table, as
# (receiver, function): the Postgres head's and the grant store's own.
_WHERE_READS = {("pg_grants", "exists"), ("pg_grants", "count"), ("", "_pg_state")}

# Writes of the table outside the store, each in a function that refuses an undecided row
# first, or reached only through one that does.
DIRECT = {
    "server/auth/self_signup.py:_write_grant": "refuses",
    "server/code/app/index/maintainers.py:_write_subject": "refuses",
    "server/code/app/index/maintainers.py:_write_grants": "maintainers._write_subject",
    "server/identity/store/grants.py:_governed": "refuses",
}


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SERVER.rglob("*.py")):
        yield path.relative_to(ROOT).as_posix(), ast.parse(path.read_text())


def _units(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    """The module's functions, its classes' methods and its assignments, by name."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef | ast.AsyncFunctionDef):
                    yield f"{node.name}.{sub.name}", sub
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            yield node.targets[0].id, node
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            yield node.target.id, node


def _text(node: ast.AST) -> str:
    return " ".join(
        n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    )


def _store_names(tree: ast.Module) -> set[str]:
    """The names a module binds the grant store under."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "server.identity.store":
            names |= {a.asname or a.name for a in node.names if a.name == "grants"}
        elif isinstance(node, ast.Import):
            names |= {a.asname for a in node.names if a.name == STORE and a.asname}
    return names


def _called(node: ast.Call) -> tuple[str, str]:
    """(receiver, name) of a call: ("", name) for a bare name."""
    f = node.func
    if isinstance(f, ast.Attribute):
        return (f.value.id if isinstance(f.value, ast.Name) else "?"), f.attr
    return "", f.id if isinstance(f, ast.Name) else ""


def _calls(node: ast.AST) -> Iterator[ast.Call]:
    return (n for n in ast.walk(node) if isinstance(n, ast.Call))


def _reads_unrevoked(node: ast.AST) -> bool:
    """Whether a unit tests `revoked_at IS NULL` itself in a statement on the grants table:
    one that names the table, or a fragment handed to a read that does."""
    text = _text(node)
    if "revoked_at IS NULL" not in text and "isNull(revoked_at)" not in text:
        return False
    return "namespace_grants" in text or any(_called(c) in _WHERE_READS for c in _calls(node))


def test_every_read_of_unrevoked_grants_folds_the_expiry_or_says_why_not() -> None:
    found = set()
    spelling_readers = set()
    for path, tree in _modules():
        for name, node in _units(tree):
            if _reads_unrevoked(node):
                found.add(f"{path}:{name}")
            if any(_called(c)[1] == "grant_spellings_in_org" for c in _calls(node)):
                spelling_readers.add(f"{path}:{name}")
    assert found == set(REWRITES)
    assert spelling_readers == {"server/identity/app/person_remove.py:_revoke_grants"}


@pytest.mark.parametrize(
    "call",
    [
        'pg_grants.exists("org = $1 AND revoked_at IS NULL", org)',
        'pg_grants.count("org = $1 AND revoked_at IS NULL", org)',
        '_pg_state(org, ns, who, "revoked_at IS NULL")',
    ],
)
def test_a_where_fragment_that_tests_revocation_alone_is_a_read(call: str) -> None:
    unit = ast.parse(f"async def reads():\n    return await {call}\n").body[0]
    assert _reads_unrevoked(unit)


def test_every_grant_writer_is_listed_with_what_it_writes() -> None:
    found = set()
    for path, tree in _modules():
        store = _store_names(tree)
        for name, node in _units(tree):
            for call in _calls(node):
                receiver, called = _called(call)
                if called in _HELPERS or (
                    receiver in store and called in {"insert_row", "insert_rows"}
                ):
                    found.add(f"{path}:{name}")
    assert found == set(WRITERS)


def test_every_write_outside_the_store_refuses_an_undecided_row() -> None:
    found = {}
    for path, tree in _modules():
        for name, node in _units(tree):
            for call in _calls(node):
                table = call.args[0] if call.args else None
                named = isinstance(table, ast.Constant) and table.value == TABLE
                named |= path == "server/identity/store/grants.py" and (
                    isinstance(table, ast.Name) and table.id == "TABLE"
                )
                if named and _called(call)[1] in {"insert", "governed_write"}:
                    refuses = any(_called(c)[1] == "refuse_undecided" for c in _calls(node))
                    found[f"{path}:{name}"] = refuses
    assert set(found) == set(DIRECT)
    for unit, rule in DIRECT.items():
        assert found[unit] == (rule == "refuses"), unit
