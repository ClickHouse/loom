"""A user or person erasure matches a stored name under each of the erased spellings as
`lowerUTF8` folds both. The spellings are lowered in Python, and `str.lower()` keeps some
capitals that `lowerUTF8` lowers (`clickhouse_local.NEWER_CAPITAL`), so a term that folds
the column alone matches no row of a user or person whose name holds one: the step leaves
the row and a census by the same term counts none. A column the server stores lowered by
`str.lower()` is compared with the spellings as bound, and folding them there misses the
same rows. The census, the person census and the steps' selection run as real SQL on
clickhouse-local; the last case reads every term the erasure's store modules build."""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
import re
from collections.abc import Coroutine, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import server.erasure.store as erasure_store
from server.core import ch_params
from server.erasure.domain.scopes import MEMORY_ACTS
from server.erasure.store import census as erasure_census
from server.erasure.store import (
    memory_names,
    predicates,
    speaker_code_rows,
    steps_discussion_turns,
    steps_ledgers,
    steps_living_documents,
    steps_memory,
    steps_principals,
    writes_left,
)
from server.erasure.store.exports import Shown
from server.erasure.store.predicates import UID, user_params
from server.memory.domain.run_reads import subjects_of
from server.memory.domain.trust import names_user
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    NEWER_CAPITAL,
    KeptCH,
    LocalCH,
    assert_folds_apart,
    ddl,
    ddl_less_vector_codec,
    run,
)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG = "o"
# A user id of ASCII alone, and one that starts with a capital Python keeps and `lowerUTF8`
# lowers; each erased under its spelling as `folded_spellings` gives it, `str.lower()`.
ASCII_ID, NEWER_ID = "emile", f"{NEWER_CAPITAL}mile"
# The user-scope census rows whose predicate folds a column with `lowerUTF8`.
FOLDING = tuple(
    s
    for s in erasure_census._CENSUS
    if s.counted_in("user_id") and any("lowerUTF8" in p for p in s.counted("user_id"))
)
# A table's CHECK constraints, which a row of one value in every column breaks.
_CONSTRAINT = re.compile(r"\n\s*CONSTRAINT [^\n]*")


def _tables() -> list[str]:
    return [
        _CONSTRAINT.sub("", ddl_less_vector_codec(t.removeprefix("loom.")))
        for t in sorted({s.table for s in FOLDING})
    ]


def _quoted(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _rows_naming(tables: list[str], uid: str) -> list[str]:
    """One row in each table that names `uid` in every column of a name: each String
    column holds it, and each Array(String) column holds it alone; `org` holds the org."""
    columns = run(
        tables,
        "SELECT table, name, type FROM system.columns WHERE database = 'loom'"
        " AND default_kind NOT IN ('MATERIALIZED', 'ALIAS') ORDER BY table, position",
    )
    values: dict[str, dict[str, str]] = {}
    for c in columns:
        row = values.setdefault(c["table"], {})
        if c["name"] == "org":
            row["org"] = _quoted(ORG)
        elif c["type"] in ("String", "LowCardinality(String)"):
            row[c["name"]] = _quoted(uid)
        elif c["type"] in ("Array(String)", "Array(LowCardinality(String))"):
            row[c["name"]] = f"[{_quoted(uid)}]"
    return [
        f"INSERT INTO loom.{t} ({', '.join(row)}) VALUES ({', '.join(row.values())})"
        for t, row in values.items()
    ]


def _census(uid: str) -> dict[str, int]:
    """Per table of `FOLDING`, the rows a user census of `uid` counts in a world of one row
    naming `uid` per table, the user's spellings bound as `folded_spellings` binds them."""
    tables = _tables()
    params = {
        "org": ORG,
        "recorded_at": "2100-01-01 00:00:00",
        **user_params(ORG, uid, [uid.lower()], []),
    }
    counts = " UNION ALL ".join(
        f"SELECT '{s.table}' AS t, count() AS n FROM {s.table} WHERE org = {{org:String}} AND {p}"
        for s in FOLDING
        for p in s.counted("user_id")
    )
    out: dict[str, int] = {}
    for r in run([*tables, *_rows_naming(tables, uid)], counts, params):
        out[r["t"]] = out.get(r["t"], 0) + int(r["n"])
    return out


@needs_clickhouse
def test_the_census_counts_a_user_whose_id_holds_a_capital_python_keeps_as_one_of_ascii() -> None:
    """Each user-scope census count whose predicate folds a column with `lowerUTF8` finds the
    row of a user whose id starts with `NEWER_CAPITAL` as it finds the row of one whose id
    is ASCII. Fails when a term compares `lowerUTF8` of a column with the spellings as Python
    lowered them: the count reads 0, so the saga passes its census with the row in place,
    and the step that deletes by the same term never reaches it."""
    assert_folds_apart()
    ascii_counts, newer_counts = _census(ASCII_ID), _census(NEWER_ID)
    assert newer_counts == ascii_counts
    # The generic row reaches the tables whose terms match a bare id; the others need a
    # prefix or a kind it does not write, and count 0 in both worlds.
    assert {
        "loom.read_receipts",
        "loom.search_misses",
        "loom.knowledge_reports",
        "loom.corrections",
        "loom.documents",
        "loom.document_drafts",
        "loom.item_links",
        "loom.item_derivations",
    } <= {t for t, n in ascii_counts.items() if n}


_TURNS = (
    "INSERT INTO loom.discussion_turns (org, namespace, user_id, source_uri, revision, doc_id,"
    " kind, item_type, time_precision, turn_speaker, turn_speaker_ref, turn_start_ms,"
    " turn_end_ms) VALUES"
    " ('o', 'ns', {uid:String}, 'doc://mine', 1, generateUUIDv4(), 'call', 'call', 'day',"
    " [], [], [], []),"
    " ('o', 'ns', 'bob', 'doc://bobs', 1, generateUUIDv4(), 'call', 'call', 'day',"
    " [], [], [], [])"
)


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("uid", [ASCII_ID.capitalize(), NEWER_ID], ids=["ascii", "newer capital"])
async def test_the_users_discussion_turns_go_whatever_capital_their_id_holds(
    tmp_path: Path, uid: str
) -> None:
    """The discussion turns step deletes the turns filed under the user's id and keeps
    another user's, and the census then counts none. Fails for an id that starts with
    `NEWER_CAPITAL` when the step compares `lowerUTF8(user_id)` with the spellings as
    Python lowered them: the step deletes nothing, and the census, which counts by the id
    as stored (`UID`), fails the saga at every run."""
    assert_folds_apart()
    ch = KeptCH(tmp_path, ddl("discussion_turns"))
    await ch.execute(_TURNS, {"uid": uid})
    (turns,) = (s for s in erasure_census._CENSUS if s.table == "loom.discussion_turns")
    assert turns.predicate("user_id") == UID

    async def left() -> int:
        row = await ch.query_one(
            f"SELECT count() AS n FROM loom.discussion_turns WHERE org = {{org:String}} AND {UID}",
            {"org": ORG, "uid": uid},
        )
        return int(row["n"])

    assert await left() == 1
    assert await steps_discussion_turns.delete_by_user(ORG, [uid.lower()], ch=ch) == 1
    assert await left() == 0
    kept = await ch.query_all("SELECT user_id FROM loom.discussion_turns")
    assert kept == [{"user_id": "bob"}]


# The living-document tables, whose census counts the rows filed under the user id as
# stored (`UID`; a link's target user's too), and whose user step selects them by the
# user's spellings: a row by its writer (`_USER_IN`; a link target by its link's) or a
# link by the user its target names (`_TARGET_USER`).
LIVING = (
    "document_parses",
    "document_anchors",
    "document_open_marks",
    "document_marks",
    "document_mark_events",
    "document_links",
    "document_link_targets",
)
_LINK_TABLES = ("document_links", "document_link_targets")


@needs_clickhouse
@pytest.mark.parametrize("uid", [ASCII_ID.capitalize(), NEWER_ID], ids=["ascii", "newer capital"])
def test_the_living_document_step_selects_each_row_its_census_counts(uid: str) -> None:
    """A row filed under the user's id, or a link to their document, is counted by the
    census of each living-document table and selected by the term the step deletes it by,
    and another user's row by neither. Fails for an id that starts with `NEWER_CAPITAL`
    when the step's term compares `lowerUTF8(user_id)` with the spellings as Python
    lowered them: the step selects nothing, and the census, which counts by the id as
    stored, fails the saga at every run."""
    assert_folds_apart()
    census = {s.table.removeprefix("loom."): s.counted("user_id") for s in erasure_census._CENSUS}
    selected = f"({steps_living_documents._USER_IN} OR {steps_living_documents._TARGET_USER})"
    rows = (
        [
            f"INSERT INTO loom.{t} (org, source_uri, user_id) VALUES"
            f" ('o', 'doc://mine', {_quoted(uid)}), ('o', 'doc://bobs', 'bob')"
            for t in LIVING
            if t != "document_mark_events"
        ]
        + [
            # A mark event's day inside its table's TTL, which drops an older one as it lands.
            "INSERT INTO loom.document_mark_events (org, source_uri, user_id, day) VALUES"
            f" ('o', 'doc://mine', {_quoted(uid)}, today()), ('o', 'doc://bobs', 'bob', today())"
        ]
        + [
            f"INSERT INTO loom.{t} (org, source_uri, target_user_id) VALUES"
            f" ('o', 'doc://to-mine', {_quoted(uid)}), ('o', 'doc://to-bobs', 'bob')"
            for t in _LINK_TABLES
        ]
    )
    counts = " UNION ALL ".join(
        f"SELECT '{t}' AS t, countIf({' OR '.join(census[t])}) AS census,"
        f" countIf({selected if t in _LINK_TABLES else steps_living_documents._USER_IN}) AS step"
        f" FROM loom.{t} WHERE org = {{org:String}}"
        for t in LIVING
    )
    params = {"org": ORG, "uid": uid, "uids": [uid.lower()]}
    found = run([*(ddl(t) for t in LIVING), *rows], counts, params)
    each = {t: (2, 2) if t in _LINK_TABLES else (1, 1) for t in LIVING}
    assert {r["t"]: (int(r["census"]), int(r["step"])) for r in found} == each


# A person's address that starts with a capital Python keeps and `lowerUTF8` lowers, and
# one of ASCII alone; a person erasure binds it as `sp`, lowered by `str.lower()`.
ASCII_ADDRESS, NEWER_ADDRESS = "Emile@Example.com", f"{NEWER_CAPITAL}mile@Example.com"
# The person tables `steps_ledgers._SPEAKER_CENSUS` counts by `SPEAKER_RECEIPT_SQL`,
# `SPEAKER_EVENT_SQL` and `SPEAKER_RUN_READ_SQL`.
SPEAKER_TABLES = ("read_receipts", "agent_events", "run_reads")


def _speaker_rows(address: str) -> list[str]:
    """Per table of `SPEAKER_TABLES`, the rows a person erasure of `address` takes, each
    naming the person in another role (read for, as the end user, as their end-user token's
    principal `user:<address>` and as the audience), and one that also names a Loom user,
    which stays. A run's read stores `subjects` as `subjects_of` writes it."""
    a, principal = _quoted(address), _quoted(f"user:{address}")
    subjects = subjects_of(
        user_id=address, actor=f"user:{address}", family=f"user:{address}", principal_set=""
    )
    listed = "[" + ", ".join(_quoted(s) for s in subjects) + "]"
    read = (
        "INSERT INTO loom.run_reads (org, run_key, kind, namespace, user_id, actor, family,"
        " subjects, delegator, expires_at) VALUES"
        f" ('o', 'r1', 'read', 'ns', {a}, {principal}, {principal}, {listed}, '',"
        " '2100-01-01 00:00:00'),"
        f" ('o', 'r2', 'read', 'ns', {a}, {principal}, {principal}, {listed}, 'bob',"
        " '2100-01-01 00:00:00')"
    )
    return [
        "INSERT INTO loom.read_receipts (org, namespace, item_key, person, user_id, actor,"
        " audience) VALUES"
        f" ('o', 'ns', 'k1', {a}, '-', '', []),"
        f" ('o', 'ns', 'k2', '', '-', {principal}, [{principal}]),"
        f" ('o', 'ns', 'k3', {a}, 'bob', '', [])",
        "INSERT INTO loom.agent_events (org, namespace, user_id, subject, audience) VALUES"
        f" ('o', 'ns', {a}, '', ''),"
        f" ('o', 'ns', '-', {principal}, {principal}),"
        f" ('o', 'ns', {a}, 'bob', '')",
        read,
    ]


@needs_clickhouse
@pytest.mark.parametrize("address", [ASCII_ADDRESS, NEWER_ADDRESS], ids=["ascii", "newer capital"])
def test_a_person_census_counts_an_address_whose_capital_python_keeps(address: str) -> None:
    """A person erasure's census of the receipts, the ledger and a run's reads counts the
    rows naming the person's address in each role and leaves the row that also names a
    Loom user, whatever capital the address starts with. Fails when a term compares
    `lowerUTF8` of a column with the spellings as Python lowered them (`person`,
    `user_id`, `actor`, `subject`, `audience`), which counts none of an address that
    starts with `NEWER_CAPITAL` and judges its own principal another's; or when a run's
    `subjects`, stored lowered by `str.lower()`, are compared with the spellings folded
    with `lowerUTF8`."""
    assert_folds_apart()
    params = {
        "org": ORG,
        "ns": ["ns"],
        "sp": [address.lower()],
        "recorded_at": "2100-01-01 00:00:00",
    }
    counts = " UNION ALL ".join(
        f"SELECT '{t}' AS t, count() AS n FROM loom.{t}"
        f" WHERE {steps_ledgers._SPEAKER_CENSUS[f'loom.{t}']}"
        for t in SPEAKER_TABLES
    )
    tables = [ddl_less_vector_codec(t) for t in SPEAKER_TABLES]
    found = run([*tables, *_speaker_rows(address)], counts, params)
    assert {r["t"]: int(r["n"]) for r in found} == {
        "read_receipts": 2,
        "agent_events": 2,
        "run_reads": 1,
    }


# The tables of a user census that compare a name the server stored lowered by
# `str.lower()` with the spellings as bound: a miss's `asker`, a kept line's
# `kept_person`, a question's `readers`, a reminder's `accounts`, a run's read's
# `subjects`, a steward, a publication request's `holders` and `requester`, and the org
# identity's group `members`.
LOWERED_TABLES = (
    "search_misses",
    "tasks",
    "task_events",
    "run_reads",
    "stewardship_events",
    "publication_requests",
    "knowledge_group_members",
)


def _lowered_rows(uid: str) -> list[str]:
    """Rows filed under another user (`bob`) that name `uid` only in a column the server
    stores lowered by `str.lower()`: per table of `LOWERED_TABLES`, the count a census
    of `uid` finds is in `LOWERED_COUNTS`."""
    name = _quoted(uid.lower())
    subjects = subjects_of(user_id="bob", actor="human:bob", family="bob", principal_set=uid)
    listed = "[" + ", ".join(_quoted(s) for s in subjects) + "]"
    return [
        f"INSERT INTO loom.search_misses (org, namespace, user_id, asker) VALUES"
        f" ('o', 'ns', 'bob', {name})",
        "INSERT INTO loom.tasks (org, inbox, task_id, kind, from_subject, kept_person, readers,"
        f" brief) VALUES ('o', 'i', generateUUIDv4(), 'todo', 'bob', {name}, [], '{{}}'),"
        f" ('o', 'i', generateUUIDv4(), 'question', 'bob', '', [{name}], '{{}}'),"
        f" ('o', 'i', generateUUIDv4(), 'namespace_reminder', 'bob', '', [],"
        f" concat('{{\"accounts\": [\"', {name}, '\"]}}'))",
        "INSERT INTO loom.task_events (org, inbox, seq, user_id, kept_person, readers) VALUES"
        f" ('o', 'i', 1, 'bob', {name}, []), ('o', 'i', 2, 'bob', '', [{name}])",
        "INSERT INTO loom.run_reads (org, run_key, kind, namespace, user_id, principal_set,"
        f" subjects, expires_at) VALUES ('o', 'r', 'read', 'ns', 'bob', {_quoted(uid)},"
        f" {listed}, '2100-01-01 00:00:00')",
        "INSERT INTO loom.stewardship_events (org, namespace, steward, actor) VALUES"
        f" ('o', 'ns', {name}, 'human:bob')",
        "INSERT INTO loom.publication_requests (org, request_id, namespace, requester, holders)"
        f" VALUES ('o', 'r1', 'ns', 'bob', [{name}]), ('o', 'r2', 'ns', {name}, ['bob'])",
        "INSERT INTO loom.knowledge_group_members (org, namespace, source_id, group, members)"
        f" VALUES ('o', '', 'org-identity', 'everyone', [{name}])",
    ]


LOWERED_COUNTS = {
    "search_misses": 1,
    "tasks": 3,
    "task_events": 2,
    "run_reads": 1,
    "stewardship_events": 1,
    "publication_requests": 2,
    "knowledge_group_members": 1,
}


@needs_clickhouse
@pytest.mark.parametrize("uid", [ASCII_ID.capitalize(), NEWER_ID], ids=["ascii", "newer capital"])
def test_a_name_stored_lowered_in_python_is_compared_with_the_spellings_as_bound(
    uid: str,
) -> None:
    """A user census counts a row that names the user only as the server stored the name,
    lowered by `str.lower()`, whatever capital their id starts with. Fails when a term
    folds the spellings with `lowerUTF8` to compare them with such a column (`asker`,
    `kept_person`, `readers`, `accounts`, `subjects`, `steward`, `holders`, `requester`,
    `members`): `lowerUTF8` lowers `NEWER_CAPITAL`, which the stored name keeps, so the
    census counts none and the step that deletes by the same term leaves the row."""
    assert_folds_apart()
    where = {
        s.table.removeprefix("loom."): " OR ".join(s.counted("user_id"))
        for s in erasure_census._CENSUS
        if s.table.removeprefix("loom.") in LOWERED_TABLES and s.counted_in("user_id")
    }
    params = {
        "org": ORG,
        "recorded_at": "2100-01-01 00:00:00",
        **user_params(ORG, uid, [uid.lower()], []),
    }
    counts = " UNION ALL ".join(
        f"SELECT '{t}' AS t, count() AS n FROM loom.{t} WHERE org = {{org:String}} AND ({w})"
        for t, w in where.items()
    )
    tables = [_CONSTRAINT.sub("", ddl_less_vector_codec(t)) for t in LOWERED_TABLES]
    found = run([*tables, *_lowered_rows(uid)], counts, params)
    assert {r["t"]: int(r["n"]) for r in found} == LOWERED_COUNTS


# An SSO account (no password: its contact email is verified) whose login handle is the
# user id `{handle}` and whose email is `{email}`.
_ACCOUNT = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, password_hash,"
    " active, created_at, updated_at) VALUES ('o', 'u-emile', {handle}, {email}, '', 1,"
    " now(), now())"
)


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("uid", [ASCII_ID.capitalize(), NEWER_ID], ids=["ascii", "newer capital"])
async def test_a_users_spellings_hold_the_verified_email_of_their_account(
    monkeypatch: pytest.MonkeyPatch, uid: str
) -> None:
    """The spellings a user erasure selects by (`saga_steps.folded_spellings`) hold the
    user id and the verified email of the account whose login handle it is, whatever
    capital the handle and the email start with. Fails when the directory read of the
    accounts holding each spelling compares a handle or an email folded with `lowerUTF8`
    with the spellings as Python lowered them: where both start with `NEWER_CAPITAL` it
    finds no account, the spellings are the id alone, and every step leaves the rows
    filed under the email."""
    from server.core import ch as ch_mod
    from server.erasure.app import saga_steps

    assert_folds_apart()
    email = f"{uid}@Example.com"
    account = _ACCOUNT.format(handle=_quoted(uid), email=_quoted(email))
    ch = LocalCH(ddl("namespaces"), ddl("sso_links"), account)
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(saga_steps, "_default_client", lambda: ch)
    assert await saga_steps.folded_spellings(ORG, uid) == sorted([uid.lower(), email.lower()])


# --------------------------------------------------------------- every term


_LIST = re.compile(r"\{\w+:Array\(String\)\}")
# A bound list each of whose names a term folds with `lowerUTF8` (`ch_params.folded_names`).
_FOLDED_LIST = re.compile(r"arrayMap\(u -> lowerUTF8\(u\), \{\w+:Array\(String\)\}\)")


def _close(sql: str, start: int) -> int:
    """The index past the parenthesis that closes the one at `start`, quotes read."""
    depth, quote, i = 0, "", start
    while i < len(sql):
        c = sql[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c == "'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(sql)


def _args(sql: str, start: int) -> list[str]:
    """The arguments of the call whose parenthesis opens at `start`."""
    end = _close(sql, start)
    out: list[str] = []
    part: list[str] = []
    depth, quote = 0, ""
    for c in sql[start + 1 : end - 1]:
        if quote:
            quote = "" if c == quote else quote
        elif c == "'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "," and depth == 0:
            out.append("".join(part))
            part = []
            continue
        part.append(c)
    return [*out, "".join(part)]


def _unfolded_terms(sql: str) -> list[str]:
    """The terms of `sql` that compare a value folded with `lowerUTF8` with a bound list
    of names the term does not fold as `ch_params.folded_names` does: `lowerUTF8(x) IN {list}` or
    `NOT IN`, or a `has`/`hasAny` one of whose arguments folds a value and the other holds
    such a list."""
    sql = _FOLDED_LIST.sub("folded", sql)
    found: list[str] = []
    for m in re.finditer(r"lowerUTF8\(", sql):
        end = _close(sql, m.end() - 1)
        if listed := re.match(r" (?:NOT )?IN \{\w+:Array\(String\)\}", sql[end:]):
            found.append(sql[m.start() : end + listed.end()])
    for m in re.finditer(r"\bhas(?:Any)?\(", sql):
        args = _args(sql, m.end() - 1)
        if len(args) == 2 and any(
            _LIST.search(a) and "lowerUTF8(" in b for a, b in (args, args[::-1])
        ):
            found.append(sql[m.start() : _close(sql, m.end() - 1)])
    return found


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (tuple, list, frozenset, set)):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)


def _store_modules() -> list[ModuleType]:
    return [
        importlib.import_module(f"{erasure_store.__name__}.{info.name}")
        for info in pkgutil.iter_modules(erasure_store.__path__)
    ]


# The helpers that build a term folding with `lowerUTF8`.
_FOLDING_HELPERS = (ch_params.spelled, ch_params.folded_names, names_user)


def _folds_in_body(module: ModuleType, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether the body of `fn` builds a term that folds with `lowerUTF8`, which the scan of
    the module's values cannot read: it holds a literal naming `lowerUTF8`, or calls a
    helper that folds (`_FOLDING_HELPERS`); or it holds a bound list (`{name:Array(String)}`)
    and names a module global, imported or not, whose value holds a fold, so it may join
    the two (as `PROVEN_QUERY_ACTOR` joins a list with `ACTOR_SUBJECT`)."""
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    nodes = [n for statement in body for n in ast.walk(statement)]
    texts = [n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    if any("lowerUTF8" in t for t in texts):
        return True
    named = [
        getattr(module, n.id, None)
        for n in nodes
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
    ]
    if any(any(v is h for h in _FOLDING_HELPERS) for v in named):
        return True
    return any(_LIST.search(t) for t in texts) and any(
        "lowerUTF8" in text for v in named for text in _strings(v)
    )


def _functions_that_fold() -> set[str]:
    """`<module>.<function>` of each module-level function of the store whose body builds
    a term that folds with `lowerUTF8`, or may join one with a bound list
    (`_folds_in_body`)."""
    return {
        f"{module.__name__.rsplit('.', 1)[1]}.{node.name}"
        for module in _store_modules()
        for node in ast.parse(inspect.getsource(module)).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _folds_in_body(module, node)
    }


async def _built_in_functions() -> dict[str, list[str]]:
    """Per function of `_functions_that_fold`, what it returns, or the statements it sends
    to a recording client that answers every read with no row, called as its callers call
    it."""
    ch = RecordingCH(strict=False)

    async def sent(*calls: Coroutine[Any, Any, object]) -> list[str]:
        start = len(ch.calls)
        for call in calls:
            await call
        return [s.sql for s in ch.calls[start:]]

    columns = ("actor", "user_id")
    before = datetime(2100, 1, 1, tzinfo=UTC)
    return {
        "memory_names._theirs": [memory_names._theirs(c) for c in columns],
        "predicates.memory_act": [
            predicates.memory_act(c, before=b) for c in MEMORY_ACTS for b in (False, True)
        ],
        "predicates._other_principal": [predicates._other_principal(c) for c in columns],
        "predicates._user_named": [predicates._user_named("audience")],
        "predicates._names_other_user": [predicates._names_other_user("audience")],
        "steps_ledgers._admin": [steps_ledgers._admin(c) for c in columns],
        "steps_living_documents._people": [
            *steps_living_documents._people(None).values(),
            *steps_living_documents._people(before).values(),
        ],
        "steps_living_documents.scrub_rules": await sent(
            steps_living_documents.scrub_rules(ORG, ["ada"], ch=ch),
            steps_living_documents.scrub_rules(ORG, ["ada"], before=before, ch=ch),
        ),
        "speaker_code_rows.logins_of": await sent(
            speaker_code_rows.logins_of(ORG, ["ns"], ["h"], prefix="p", ch=ch)
        ),
        "steps_memory.count_principals": await sent(
            steps_memory.count_principals(ORG, ["ada"], ch=ch),
            steps_memory.count_principals(ORG, ["ada"], before=before, ch=ch),
        ),
        "steps_principals.delete_person_aliases_by_user": await sent(
            steps_principals.delete_person_aliases_by_user(ORG, ["ada"], ["ada@example.com"], ch=ch)
        ),
        "writes_left.memories_written_left": await sent(
            writes_left.memories_written_left(ORG, "ada", ["ada"], shown=Shown(), ch=ch)
        ),
    }


@pytest.mark.asyncio
async def test_no_erasure_term_folds_a_column_and_not_the_names_it_compares_it_with() -> None:
    """Every term the erasure's store modules build that folds a column with `lowerUTF8`
    folds the bound names it compares that column with too (`ch_params.folded_names`).
    Read: every string a store module holds, in a tuple, list, set or dict too; the
    principal term they share (`trust.names_user`); and what each module-level function
    returns or sends whose body builds such a term, or holds a bound list and names a
    global whose value folds (`_functions_that_fold`). Not read: a function that only
    passes on a term the module's values hold, a list bound outside the function's own
    text, a class's methods, and a branch the recorded run does not take. Fails when a
    term compares `lowerUTF8(column)` with the spellings as Python lowered them, or when
    such a function is not run here."""
    built = await _built_in_functions()
    assert sorted(built) == sorted(_functions_that_fold())
    found: set[str] = set()
    for module in _store_modules():
        for value in vars(module).values():
            for sql in _strings(value):
                found.update(_unfolded_terms(sql))
    for sql in [names_user("actor"), *(s for sent in built.values() for s in sent)]:
        found.update(_unfolded_terms(sql))
    assert sorted(found) == []
