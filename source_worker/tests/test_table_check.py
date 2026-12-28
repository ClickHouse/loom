"""`loom-source-sync table-check`: the checks that prove a table and its database user
meet the table contract, run against the scripted table of `table_fakes`."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import sys
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_source_worker import sync_main, table_check
from loom_source_worker.readers import table as table_reader
from loom_source_worker.readers import table_kit
from loom_source_worker.readers.table_contract import ACCESS_COLUMNS
from loom_source_worker.service_backend import parse_profile
from object_fakes import SECRET, Bucket, credential, objects_block
from table_fakes import (
    READ_GRANT,
    START_MS,
    Row,
    Table,
    described,
    document,
    object_document,
    secret,
)

_LAG = {"access": "per_document", "permission_lag_s": 3600}
_PASSED_START = [
    "PASS connect: clickhouse.example.com answers",
    "PASS readonly: the session's readonly is 2",
    "PASS grants: the user and its roles hold read grants only",
]


@pytest.fixture(autouse=True)
def _process(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """The settings variable names a file that does not exist, and what `main` sets for
    its process is put back."""
    monkeypatch.setenv(sync_main.CONFIG_VARIABLE, str(tmp_path / "absent.json"))
    package = logging.getLogger("loom_source_worker")
    level, umask = package.level, os.umask(0)
    os.umask(umask)
    yield
    os.umask(umask)
    package.setLevel(level)


@pytest.fixture
def password(tmp_path: Path) -> Path:
    return secret(tmp_path / "password", "first-password")


def _check(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    table: Table,
    held: dict[str, Any],
    *arguments: str,
    store: Bucket | None = None,
) -> tuple[int, list[str], str]:
    """The exit code, the lines `table-check` prints and what it writes to stderr for
    the profile `held` over `table`, whose columns are those a table profile maps
    unless the test set them, and over the objects of `store`."""
    path = Path(held["password_file"]).with_name("profile.json")
    path.write_text(json.dumps(held))
    if table.described is None and held.get("reader") == "table":
        table.described = described_of(held)
    objects = {} if store is None else {"object_transport": store, "object_resolve": store.resolve}
    checks = partial(table_check.run_checks, transport=table, resolve=table.resolve, **objects)
    monkeypatch.setattr(table_check, "run_checks", checks)
    argv = ["loom-source-sync", "table-check", "--profile", str(path), *arguments]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exited:
        sync_main.main()
    out, err = capsys.readouterr()
    assert "first-password" not in out + err and SECRET not in out + err
    return int(exited.value.code or 0), out.splitlines(), err


def described_of(held: dict[str, Any]) -> dict[str, str]:
    return described(parse_profile(json.dumps(held).encode()))


def _acl_rows() -> list[Row]:
    """Three rows of a per-document table: one checked now, one never, one two hours ago."""
    return [
        Row("row-1", START_MS, acl_emails=["pat@example.com"], acl_checked_at=START_MS),
        Row("row-2", START_MS + 1, acl_emails=["pat@example.com"]),
        Row("row-3", START_MS + 2, acl_emails=["pat@example.com"], acl_checked_at=0),
    ]


def test_a_conforming_per_document_snapshot_table_passes_and_reports_its_freshness(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], password: Path
) -> None:
    """Fails when a table that meets the contract fails a check, when the run leaves a
    check out, when the rows served to nobody are not reported as INFO, or when a line
    holds a row's value or the password."""
    table = Table(_acl_rows())
    code, lines, _ = _check(monkeypatch, capsys, table, document(password, *ACCESS_COLUMNS, **_LAG))
    assert code == 0
    assert lines == [
        "PASS profile: table contract 1, access per_document, deletion_mode snapshot, "
        "permission_lag_s 3600",
        *_PASSED_START,
        "PASS columns: 10 mapped columns have admitted types",
        "PASS access_columns: each row carries its own access list",
        "PASS clock: the newest updated_at is within 300 s of the table server's clock",
        "PASS unique_id: no id repeats among 3 rows",
        "PASS snapshot_count: the listing's count and count() agree: 3",
        "INFO access_freshness: 1 row has no check time and 1 is past 3600 s; they are "
        "served to nobody",
        "table-check: 9 passed, 0 failed",
    ]
    assert not any("pat@example.com" in line or "row-" in line for line in lines)
    assert table.of("freshness") == [{"lag": "3600"}]
    # The snapshot check reads one row of the walk's first page: each carries the count.
    assert [values["page_rows"] for values in table.of("walk")] == ["1"]
    assert [request.url.params["max_result_rows"] for request in table.asked("walk")] == ["1"]


@pytest.mark.parametrize(
    ("found", "text"),
    [
        (None, "acl_checked_at (acl_checked_at) is missing or not granted to the user"),
        (
            "String",
            "acl_checked_at (acl_checked_at) is String; admitted: Nullable(DateTime64(3)), "
            "DateTime64(3)",
        ),
        # A type is the origin's text: a control or half of a surrogate pair is escaped.
        (
            "Enum8('\x1b[2J\ud800' = 1)",
            "acl_checked_at (acl_checked_at) is Enum8('\\x1b[2J\\ud800' = 1); admitted: "
            "Nullable(DateTime64(3)), DateTime64(3)",
        ),
    ],
)
def test_a_mapped_column_missing_or_of_another_type_fails_and_the_checks_go_on(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    found: str | None,
    text: str,
) -> None:
    """Fails when a mapped column the table lacks, or holds as a type the contract does
    not admit for it, passes, or when that failure stops the checks after it."""
    held = document(password, *ACCESS_COLUMNS, **_LAG)
    table = Table(_acl_rows())
    table.described = described_of(held)
    del table.described["acl_checked_at"]
    if found is not None:
        table.described["acl_checked_at"] = found
    code, lines, _ = _check(monkeypatch, capsys, table, held)
    assert code == 1
    assert f"FAIL columns: {text}" in lines
    assert lines[-1] == "table-check: 8 passed, 1 failed"


_MAPPED = {"item_id", "title", "body", "link", "changed_at"}


@pytest.mark.parametrize(
    ("keep", "hidden", "found"),
    [
        (
            ["item_id", "notes"],
            {"notes"},
            ["FAIL columns: kept column notes is missing or not granted to the user"],
        ),
        (
            ["item_id", "contact.email"],
            {"contact"},
            ["FAIL columns: kept column contact is missing or not granted to the user"],
        ),
        (
            ["item_id", "notes"],
            set(),
            [
                "PASS columns: 5 mapped columns have admitted types, and every other column "
                "the field profile keeps exists"
            ],
        ),
        (
            None,
            _MAPPED,
            [
                "FAIL columns: none of the 5 mapped columns is visible: the table is missing, "
                "or the user holds no SELECT on it"
            ],
        ),
        (
            ["notes"],
            _MAPPED,
            [
                "FAIL columns: id (item_id) is missing or not granted to the user",
                "FAIL columns: title (title) is missing or not granted to the user",
                "FAIL columns: body (body) is missing or not granted to the user",
                "FAIL columns: link (link) is missing or not granted to the user",
                "FAIL columns: updated_at (changed_at) is missing or not granted to the user",
            ],
        ),
    ],
    ids=["kept-missing", "kept-nested-missing", "kept-present", "not-visible", "unmapped-only"],
)
def test_a_kept_column_and_a_table_the_user_cannot_see_are_checked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    keep: list[str] | None,
    hidden: set[str],
    found: list[str],
) -> None:
    """Fails when a column a field profile keeps, or the top column a nested keep path
    reads, passes while the table lacks it, whose read would then fail at every row, or
    fails while the table has it; when a table that shows no column, as `system.columns`
    shows a user without SELECT on it, fails without saying so; or when a readable table
    that shows only other columns is said to be one the user cannot see, losing the line
    of each mapped column it lacks."""
    held = document(password, **({} if keep is None else {"fields": {"keep": keep}}))
    table = Table([Row("row-1", START_MS, extra={"notes": "A note."})])
    table.described = {k: v for k, v in described_of(held).items() if k not in hidden}
    code, lines, _ = _check(monkeypatch, capsys, table, held)
    assert [one for one in lines if one.split(":")[0].endswith(" columns")] == found
    failed = sum(one.startswith("FAIL") for one in found)
    assert (code, lines[-1].endswith(f", {failed} failed")) == (int(failed > 0), True)


@pytest.mark.parametrize(
    ("direct", "final", "roles", "text"),
    [
        (
            [READ_GRANT, "GRANT INSERT ON feed.documents TO reader"],
            [READ_GRANT, "GRANT INSERT ON feed.documents TO reader"],
            [],
            "the user holds INSERT ON feed.documents; a table source reads with SELECT only",
        ),
        (
            ["GRANT SELECT ON feed.documents TO reader WITH GRANT OPTION"],
            ["GRANT SELECT ON feed.documents TO reader WITH GRANT OPTION"],
            [],
            "the user holds a grant on feed.documents WITH GRANT OPTION; a table source "
            "reads with SELECT only",
        ),
        (
            [READ_GRANT, "GRANT writers TO reader"],
            [READ_GRANT],
            [],
            "the user holds role writers, which is not a default role, so what it grants "
            "cannot be checked",
        ),
        (
            [READ_GRANT, "GRANT writers TO reader"],
            [READ_GRANT, "GRANT ALTER UPDATE ON feed.documents TO reader"],
            [{"role_name": "writers", "with_admin_option": 0}],
            "the user holds ALTER UPDATE ON feed.documents; a table source reads with SELECT only",
        ),
    ],
)
def test_a_grant_beyond_reading_fails_and_no_check_runs_after_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    direct: list[str],
    final: list[str],
    roles: list[dict[str, Any]],
    text: str,
) -> None:
    """Fails when a user that can write, grant, or hold what a role it does not enable
    grants passes, or when a check runs as that user after the grants fail."""
    table = Table([Row("row-1", START_MS)])
    table.grants, table.grants_final, table.roles = direct, final, roles
    code, lines, _ = _check(monkeypatch, capsys, table, document(password))
    assert code == 1
    assert lines[1:] == [
        *_PASSED_START[:2],
        f"FAIL grants: {text}",
        "table-check: 3 passed, 1 failed",
    ]
    assert table.kinds(kit=True) == ["readonly", "grants", "grants_final", "roles"]


def test_a_session_that_is_not_readonly_2_or_does_not_answer_stops_the_checks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], password: Path
) -> None:
    """Fails when a check runs after the session was found writable, or after the origin
    did not answer, or when either is not a FAIL."""
    table = Table([Row("row-1", START_MS)])
    table.readonly = "0"
    code, lines, _ = _check(monkeypatch, capsys, table, document(password))
    assert (code, lines[1:]) == (
        1,
        [
            _PASSED_START[0],
            "FAIL readonly: the session's readonly is 0; the user needs readonly = 2",
            "table-check: 2 passed, 1 failed",
        ],
    )
    assert table.kinds(kit=True) == ["readonly"]

    table = Table()
    table.down = True
    code, lines, _ = _check(monkeypatch, capsys, table, document(password))
    assert (code, lines[1:]) == (
        1,
        ["FAIL connect: upstream_unavailable", "table-check: 1 passed, 1 failed"],
    )


def test_a_row_ahead_of_the_clock_and_an_id_held_twice_each_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], password: Path
) -> None:
    """Fails when a row whose time is ahead of the table server's clock, or two current
    rows of one id, pass, or when either failure stops the checks after it."""
    table = Table([Row("row-1", START_MS), Row("row-2", START_MS + 1), Row("row-1", START_MS + 2)])
    table.now_ms = START_MS - 600_000
    code, lines, _ = _check(monkeypatch, capsys, table, document(password))
    assert code == 1
    assert lines[6:] == [
        "FAIL clock: the newest updated_at is ahead of the table server's clock by more than 300 s",
        "FAIL unique_id: 1 of 3 current rows repeats an id",
        "PASS snapshot_count: the listing's count and count() agree: 3",
        "table-check: 7 passed, 2 failed",
    ]


def test_access_columns_a_namespace_profile_would_read_past_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], password: Path
) -> None:
    """Fails when a namespace profile over a table whose rows carry access columns
    passes, unless it says it reads none of them."""
    for keys, found in (
        (
            {},
            "FAIL access_columns: acl_columns_present: the table has acl_emails, acl_anyone "
            "and the profile declares access namespace",
        ),
        (
            {"acl_columns": "ignore"},
            "PASS access_columns: the profile reads none of the table's access columns",
        ),
    ):
        held = document(password, **keys)
        table = Table([Row("row-1", START_MS)])
        table.described = {
            **described_of(held),
            "acl_emails": "Array(String)",
            "acl_anyone": "UInt8",
        }
        code, lines, _ = _check(monkeypatch, capsys, table, held)
        assert (code, lines[5]) == (int(found.startswith("FAIL")), found)


def test_an_access_column_a_namespace_profile_ignores_is_not_judged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], password: Path
) -> None:
    """Fails when a namespace profile that maps access columns under `acl_columns:
    ignore`, which no statement reads, fails `columns` for one the table dropped or
    retyped."""
    held = document(password, *ACCESS_COLUMNS, acl_columns="ignore")
    table = Table([Row("row-1", START_MS)])
    table.described = {**described_of(held), "acl_emails": "String"}
    del table.described["acl_checked_at"]
    code, lines, _ = _check(monkeypatch, capsys, table, held)
    assert (code, lines[4]) == (0, "PASS columns: 5 mapped columns have admitted types")


def test_a_container_table_is_checked_over_the_item_it_is_asked_for(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], password: Path
) -> None:
    """Fails when the checks of a container table read another item than `--item`, or
    the profile's first without it, or when an item the profile does not name is
    checked."""
    held = document(password, "container", items=["acme/widgets", "acme/gadgets"])
    rows = [
        Row("7", START_MS, container="acme/widgets"),
        Row("7", START_MS, container="acme/gadgets"),
    ]
    for arguments, item in (((), "acme/widgets"), (("--item", "acme/gadgets"), "acme/gadgets")):
        table = Table(rows)
        code, lines, _ = _check(monkeypatch, capsys, table, held, *arguments)
        assert (code, lines[-1]) == (0, "table-check: 9 passed, 0 failed")
        assert {values["item"] for values in table.of("unique") + table.of("clock")} == {item}

    table = Table(rows)
    code, lines, err = _check(monkeypatch, capsys, table, held, "--item", "acme/other")
    assert (code, lines, table.requests) == (2, [], [])
    assert "names no item 'acme/other'" in err


def test_a_profile_that_cannot_be_read_or_is_no_table_profile_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when a file that cannot be read exits other than 2, or when a profile that
    does not load, or that is not a table's, connects anywhere or exits other than 1."""
    gone = tmp_path / "gone.json"
    monkeypatch.setattr(sys, "argv", ["loom-source-sync", "table-check", "--profile", str(gone)])
    with pytest.raises(SystemExit) as exited:
        sync_main.main()
    assert exited.value.code == 2
    assert "cannot be read" in capsys.readouterr().err

    table = Table()
    code, lines, _ = _check(monkeypatch, capsys, table, {**document(password), "contract": 7})
    assert code == 1 and lines[-1] == "table-check: 0 passed, 1 failed"
    assert lines[0].startswith("FAIL profile: ") and table.requests == []
    site = {"reader": "sitemap", "origin": "https://docs.example.com", "max_pages": 10}
    (tmp_path / "site.json").write_text(json.dumps({**site, "max_page_bytes": 10_000}))
    argv = ["loom-source-sync", "table-check", "--profile", str(tmp_path / "site.json")]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exited:
        sync_main.main()
    assert (exited.value.code, capsys.readouterr().out.splitlines()) == (
        1,
        [
            "FAIL profile: invalid: $.reader: table-check reads a table profile",
            "table-check: 0 passed, 1 failed",
        ],
    )


def test_every_column_a_profile_maps_has_its_admitted_types() -> None:
    """Fails when a profile may map a column the columns check has no type for, when the
    check admits types for a column no profile maps, or when it admits a SHA-256 held as
    32 raw bytes, which the row read never takes as the 64 hex digits it requires."""
    thread = {
        f"thread_{key}"
        for block in (table_reader._ThreadColumns, table_reader._EmailThreadColumns)
        for key in block.model_fields
    }
    mapped = {
        *table_reader._Columns.model_fields,
        *thread - {"thread_shape", "thread_event_fields"},
    }
    assert mapped == set(table_kit.ADMITTED_TYPES)
    for logical, found in (
        ("updated_at", "DateTime64(3, 'UTC')"),
        ("container", "LowCardinality(String)"),
        ("tags", "Array(LowCardinality(String))"),
        ("revision", "FixedString(32)"),
        ("body_format", "Enum8('text' = 1, 'markdown' = 2, 'html' = 3)"),
        ("content_sha256", "FixedString(64)"),
        ("size_bytes", "Nullable(UInt64)"),
        ("started_at", "DateTime64(3, 'UTC')"),
    ):
        assert table_kit.admitted(logical, found), (logical, found)
    for logical, found in (
        ("id", "UInt64"),
        ("updated_at", "DateTime64(6)"),
        ("body_format", "Enum8('text' = 1, 'pdf' = 2)"),
        ("acl_anyone", "Nullable(UInt8)"),
        ("size_bytes", "String"),
        ("object_uri", "Array(String)"),
        ("content_sha256", "FixedString(32)"),
    ):
        assert not table_kit.admitted(logical, found), (logical, found)


def test_a_snapshot_count_that_cannot_be_read_says_which() -> None:
    """Fails when an unread count is printed as a value, or the two counts are told
    apart wrongly."""
    assert [
        table_kit.judge_snapshot(*counts).line() for counts in ((None, 3), (3, None), (3, 4))
    ] == [
        "FAIL snapshot_count: the listing's count could not be read",
        "FAIL snapshot_count: count() could not be read",
        "FAIL snapshot_count: the listing's count 3 differs from count() 4",
    ]


def test_a_count_agrees_with_its_rows() -> None:
    """Fails when a line counts one row as rows, or several as one."""
    unique = [{"n": n, "u": u} for n, u in ((4, 3), (4, 2), (1, 1))]
    fresh = [{"missing": m, "stale": s} for m, s in ((1, 1), (2, 0))]
    assert [table_kit.judge_unique([r]).text for r in unique] + [
        table_kit.judge_freshness([r], 60).text for r in fresh
    ] == [
        "1 of 4 current rows repeats an id",
        "2 of 4 current rows repeat an id",
        "no id repeats among 1 row",
        "1 row has no check time and 1 is past 60 s; they are served to nobody",
        "2 rows have no check time and 0 are past 60 s; they are served to nobody",
    ]


# The `columns` PASS of a manifest, whose object columns `object_columns` judges.
_PLAIN_PASSED = "PASS columns: 4 mapped columns besides the object columns have admitted types"
# The checks of a manifest's table that pass before its objects are read.
_MANIFEST_PASSED = [
    "PASS profile: table contract 1, access namespace, deletion_mode snapshot",
    *_PASSED_START,
    _PLAIN_PASSED,
    "PASS object_columns: 4 object columns have admitted types",
    "PASS access_columns: the table has no access column",
    "PASS clock: the newest updated_at is within 300 s of the table server's clock",
]
_ENDPOINT_PASSED = (
    "PASS object_endpoint: objects.example.com resolves to an allowed address, and the "
    "credential file reads"
)


def _manifest(password: Path, key_file: Path, *optional: str) -> dict[str, Any]:
    return object_document(password, objects_block(key_file), *optional)


def _object_row(row_id: str, at: int, key: str, data: bytes, **keys: Any) -> Row:
    """A manifest row naming `data` at `key` in the store's bucket."""
    return Row(
        row_id,
        at,
        body=None,
        object_uri=keys.pop("object_uri", f"s3://team-recordings/{key}"),
        media_type=keys.pop("media_type", "application/pdf"),
        size_bytes=keys.pop("size_bytes", len(data)),
        object_sha256=keys.pop("object_sha256", hashlib.sha256(data).hexdigest()),
        **keys,
    )


def _clean(store: Bucket, count: int) -> list[Row]:
    """`count` rows whose objects the store holds as the rows state them, `row-1` the
    oldest."""
    rows = []
    for n in range(1, count + 1):
        data = f"the deck of week {n}".encode()
        store.put(f"calls/week-{n}.pdf", data)
        rows.append(_object_row(f"row-{n}", START_MS + n, f"calls/week-{n}.pdf", data))
    return rows


def test_a_manifest_whose_rows_match_their_objects_passes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when a manifest whose sampled rows each match the object they name fails a
    check, when its endpoint or its objects are not checked, or when an object is not
    read whole through the signed reads a turn sends."""
    store = Bucket()
    rows = _clean(store, 3)
    held = _manifest(password, credential(tmp_path / "objects.json"))

    code, lines, _ = _check(monkeypatch, capsys, Table(rows), held, store=store)

    assert code == 0
    assert lines == [
        *_MANIFEST_PASSED,
        "PASS unique_id: no id repeats among 3 rows",
        "PASS snapshot_count: the listing's count and count() agree: 3",
        _ENDPOINT_PASSED,
        "PASS object_rows: 3 rows match their objects (54 B read)",
        "table-check: 12 passed, 0 failed",
    ]
    assert [request.url.path for request in store.requests] == [
        f"/team-recordings/calls/week-{n}.pdf" for n in (3, 2, 1)
    ]
    assert store.read == 54 and store.resolved == ["objects.example.com"]


@pytest.mark.parametrize(
    ("optional", "types", "found"),
    [
        (
            (),
            {"size_bytes": "String"},
            [
                _PLAIN_PASSED,
                "FAIL object_columns: size_bytes (size_bytes) is String; admitted: UInt32, "
                "UInt64, Nullable(UInt32), Nullable(UInt64)",
            ],
        ),
        (
            (),
            {"object_uri": None, "media_type": "Array(String)", "object_sha256": "UInt64"},
            [
                _PLAIN_PASSED,
                "FAIL object_columns: object_uri (object_uri) is missing or not granted to the "
                "user",
                "FAIL object_columns: media_type (media_type) is Array(String); admitted: "
                "String, Nullable(String)",
                "FAIL object_columns: content_sha256 (object_sha256) is UInt64; admitted: "
                "String, Nullable(String), FixedString(64)",
            ],
        ),
        (
            ("started_at",),
            {"started_at": "String"},
            [
                _PLAIN_PASSED,
                "FAIL object_columns: started_at (started_at) is String; admitted: DateTime, "
                "DateTime64(3), Nullable(DateTime), Nullable(DateTime64(3))",
            ],
        ),
        (
            (),
            {"title": "UInt8"},
            [
                "FAIL columns: title (title) is UInt8; admitted: String, Nullable(String)",
                "PASS object_columns: 4 object columns have admitted types",
            ],
        ),
    ],
    ids=["size-text", "missing-and-mistyped", "optional-start-text", "text-column-mistyped"],
)
def test_an_object_column_missing_or_of_another_type_fails_object_columns(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
    optional: tuple[str, ...],
    types: dict[str, str | None],
    found: list[str],
) -> None:
    """Fails when an object column the manifest maps, an optional one included, passes
    while the table lacks it or holds it as a type ADMITTED_TYPES does not name for it;
    when its failure is told under `columns`, or another mapped column's under
    `object_columns`; or when a failure stops the checks after it."""
    store = Bucket()
    held = _manifest(password, credential(tmp_path / "objects.json"), *optional)
    table = Table(_clean(store, 1))
    table.described = described_of(held)
    for column, kind in types.items():
        del table.described[column]
        if kind is not None:
            table.described[column] = kind

    code, lines, _ = _check(monkeypatch, capsys, table, held, store=store)

    assert [one for one in lines if one.split(":")[0].endswith("columns")] == [
        *found,
        "PASS access_columns: the table has no access column",
    ]
    # One FAIL line a column, in place of the check's one PASS.
    failed = sum(one.startswith("FAIL") for one in found)
    assert (code, lines[-1]) == (1, f"table-check: 11 passed, {failed} failed")
    assert _ENDPOINT_PASSED in lines and len(store.requests) == 1


def test_a_manifest_the_user_cannot_see_fails_its_columns_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when a manifest whose table shows the user no column fails once for each
    object column besides the one failure that names every mapped column."""
    held = _manifest(password, credential(tmp_path / "objects.json"))
    table = Table([])
    table.described = {}

    _, lines, _ = _check(monkeypatch, capsys, table, held, store=Bucket())

    assert [one for one in lines if one.split(":")[0].endswith("columns")] == [
        "FAIL columns: none of the 8 mapped columns is visible: the table is missing, or the "
        "user holds no SELECT on it",
        "PASS access_columns: the table has no access column",
    ]


def test_a_mismatched_row_among_the_default_sample_fails_one_check(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when the rows checked by default are not the 20 newest; when a row whose
    object's SHA-256 or size differs from it, or whose object is missing, passes; or when
    the failed rows count other than one failed check in place of the passed one of the
    same table whose rows match its objects."""
    store = Bucket()
    rows = _clean(store, 25)
    held = _manifest(password, credential(tmp_path / "objects.json"))

    def checked() -> tuple[int, list[str]]:
        store.requests.clear()
        code, lines, _ = _check(monkeypatch, capsys, Table(rows), held, store=store)
        return code, lines[lines.index(_ENDPOINT_PASSED) + 1 :]

    assert checked() == (
        0,
        [
            "PASS object_rows: 20 rows match their objects (376 B read)",
            "table-check: 12 passed, 0 failed",
        ],
    )
    read = [request.url.path.rsplit("/", 1)[-1] for request in store.requests]
    assert read == [f"week-{n}.pdf" for n in range(25, 5, -1)]

    store.put("calls/week-25.pdf", b"the deck of week 26")

    assert checked() == (
        1,
        [
            "FAIL object_rows: 1 of 20 rows failed",
            "    row-25: sha256 differs",
            "table-check: 11 passed, 1 failed",
        ],
    )

    store.put("calls/week-25.pdf", b"the deck of week 25")
    store.put("calls/week-24.pdf", b"the deck of week 24, revised")
    del store.objects["team-recordings", "calls/week-23.pdf"]

    assert checked() == (
        1,
        [
            "FAIL object_rows: 2 of 20 rows failed",
            "    row-24: size differs",
            "    row-23: missing",
            "table-check: 11 passed, 1 failed",
        ],
    )


def test_rows_that_differ_from_their_objects_fail_once_with_a_line_each(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when a row whose object differs from it, is missing or refused, lies outside
    the profile's buckets or has a broken object column passes; when its line does not
    name the row and why; when a detail line starts with a status, or the failed rows
    count more than one failed check; or when an object outside the buckets is asked
    for."""
    store = Bucket()
    rows = _clean(store, 1)
    store.put("calls/edited.pdf", b"the deck, final draft")
    store.put("calls/locked.pdf", b"a deck the policy refuses")
    store.instead["team-recordings", "calls/locked.pdf"] = httpx.Response(403)
    rows += [
        _object_row("row-2", START_MS + 2, "calls/edited.pdf", b"the deck, first draft"),
        _object_row("row-3", START_MS + 3, "calls/week-1.pdf", b"x", size_bytes=99),
        _object_row("row-4", START_MS + 4, "calls/gone.pdf", b"a deck deleted from the bucket"),
        _object_row("row-5", START_MS + 5, "calls/locked.pdf", b"a deck the policy refuses"),
        _object_row("row-6", START_MS + 6, "", b"x", object_uri="s3://other-bucket/calls/x.pdf"),
        _object_row("row-7", START_MS + 7, "calls/week-1.pdf", b"x", media_type="a deck"),
    ]
    held = _manifest(password, credential(tmp_path / "objects.json"))

    code, lines, _ = _check(monkeypatch, capsys, Table(rows), held, store=store)

    assert code == 1
    assert lines[-9:] == [
        _ENDPOINT_PASSED,
        "FAIL object_rows: 6 of 7 rows failed",
        "    row-7: invalid media_type",
        "    row-6: outside the buckets",
        "    row-5: refused by the bucket",
        "    row-4: missing",
        "    row-3: size differs",
        "    row-2: sha256 differs",
        "table-check: 11 passed, 1 failed",
    ]
    assert not any(line.lstrip().startswith(("PASS", "FAIL", "INFO")) for line in lines[-7:-1])
    assert not any("other-bucket" in request.url.path for request in store.requests)


def test_the_byte_bound_leaves_a_larger_object_unread_and_counts_neither_way(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when an object past `--max-bytes` is read, when a check that read no object
    passes or fails, or when the rows left unread are not named; or when a smaller
    object after it is not read in the bound's room."""
    store = Bucket()
    rows = _clean(store, 2)
    store.put("calls/talk.pdf", b"x" * 4096)
    rows.append(_object_row("row-3", START_MS + 3, "calls/talk.pdf", b"x" * 4096))
    held = _manifest(password, credential(tmp_path / "objects.json"))

    code, lines, _ = _check(monkeypatch, capsys, Table(rows), held, "--max-bytes", "1", store=store)

    assert (code, lines[-2:]) == (
        0,
        [
            "INFO object_rows: 3 rows not fetched: past --max-bytes 1 B",
            "table-check: 11 passed, 0 failed",
        ],
    )
    assert store.requests == []

    code, lines, _ = _check(
        monkeypatch, capsys, Table(rows), held, "--max-bytes", "2048", store=store
    )

    assert (code, lines[-2]) == (
        0,
        "PASS object_rows: 2 rows match their objects (36 B read); 1 row not fetched: past "
        "--max-bytes 2 KiB",
    )
    assert [request.url.path.rsplit("/", 1)[-1] for request in store.requests] == [
        "week-2.pdf",
        "week-1.pdf",
    ]


def test_a_read_refused_before_its_first_byte_spends_none_of_the_byte_bound(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when an object refused at its answer's head, missing from the bucket or
    served at another size than its row states, spends that size of `--max-bytes`: the
    rows after it would be left unread as past the bound, and the check would judge
    none of them."""
    store = Bucket()
    rows = _clean(store, 2)
    store.put("calls/cut.pdf", b"a deck cut short")
    rows += [
        _object_row("row-3", START_MS + 3, "calls/gone.pdf", b"x" * 4096),
        _object_row("row-4", START_MS + 4, "calls/cut.pdf", b"x" * 4096),
    ]
    held = _manifest(password, credential(tmp_path / "objects.json"))

    code, lines, _ = _check(
        monkeypatch, capsys, Table(rows), held, "--max-bytes", "4096", store=store
    )

    assert (code, lines[-4:]) == (
        1,
        [
            "FAIL object_rows: 2 of 4 rows failed",
            "    row-4: size differs",
            "    row-3: missing",
            "table-check: 11 passed, 1 failed",
        ],
    )
    assert len(store.requests) == 4 and store.read == 36


def test_the_rows_checked_are_the_newest_current_or_those_named(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when `--rows` checks fewer than the newest current rows while older ones
    are left, checks a row marked deleted or an older row of its id, reads its sample
    one statement a row, `--row` reads another row than it names, or an id it names that
    is no current row passes."""
    store = Bucket()
    rows = _clean(store, 4)
    rows[3].deleted = 1
    # An older row of the deleted id, which a table not read FINAL still holds.
    rows.append(_object_row("row-4", START_MS, "calls/week-1.pdf", b"the deck of week 1"))
    key_file = credential(tmp_path / "objects.json")
    held = {**_manifest(password, key_file), "deletion_mode": "column", "page_rows": 1}
    held["columns"]["deleted"] = "deleted"

    def checked(*arguments: str) -> tuple[list[str], list[str], Table]:
        table = Table(rows)
        store.requests.clear()
        _, lines, _ = _check(monkeypatch, capsys, table, held, *arguments, store=store)
        return lines, [request.url.path.rsplit("/", 1)[-1] for request in store.requests], table

    lines, read, table = checked("--rows", "1")

    assert lines[-2] == "PASS object_rows: 1 row matches its object (18 B read)"
    assert read == ["week-3.pdf"] and table.kinds().count("walk") == 2

    lines, read, table = checked("--rows", "2")

    assert lines[-2] == "PASS object_rows: 2 rows match their objects (36 B read)"
    assert read == ["week-3.pdf", "week-2.pdf"]
    assert table.kinds().count("walk") == 3 and table.kinds().count("objects") == 1

    lines, read, _ = checked("--rows", "9")

    assert lines[-2] == "PASS object_rows: 3 rows match their objects (54 B read)"
    assert read == ["week-3.pdf", "week-2.pdf", "week-1.pdf"]

    lines, read, _ = checked("--row", "row-1", "--row", "row-4", "--row", "row-9")

    assert lines[-4:-1] == [
        "FAIL object_rows: 2 of 3 rows failed",
        "    row-4: no current row",
        "    row-9: no current row",
    ]
    assert read == ["week-1.pdf"]


def test_a_large_sample_is_read_a_batch_of_rows_a_statement(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when the sampled rows are read one statement a row, or a statement asks for
    more rows than its answer can hold."""
    store = Bucket()
    table = Table(_clean(store, 40))
    held = _manifest(password, credential(tmp_path / "objects.json"))

    code, lines, _ = _check(monkeypatch, capsys, table, held, "--rows", "40", store=store)

    assert (code, lines[-2]) == (0, "PASS object_rows: 40 rows match their objects (751 B read)")
    asked = [sum(name.startswith("id_") for name in values) for values in table.of("objects")]
    assert asked == [table_reader.SAMPLE_BATCH_ROWS, 40 - table_reader.SAMPLE_BATCH_ROWS]
    assert "object" not in table.kinds() and len(store.requests) == 40


@pytest.mark.parametrize("mismatched", [True, False])
def test_rows_left_when_the_time_runs_out_are_counted_beside_those_judged(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
    mismatched: bool,
) -> None:
    """Fails when an object read the check's deadline cuts is judged, when the rows
    judged before it, a failed one among them, are lost to a bare timeout, or when rows
    the time ran out before let the check pass beside rows that matched: the store
    answered slower than a turn plans for."""
    store = Bucket()
    rows = _clean(store, 5)
    if mismatched:
        store.put("calls/week-5.pdf", b"the deck of week 6")
    store.stalled.add(("team-recordings", "calls/week-3.pdf"))
    held = _manifest(password, credential(tmp_path / "objects.json"))

    # The stalled read moves the loop's clock past the checks' time and is cut there,
    # however long the rows before it took.
    code, lines, _ = _check(
        monkeypatch, capsys, Table(rows), held, "--max-bytes", "1024", store=store
    )

    if mismatched:
        found = [
            "FAIL object_rows: 1 of 2 rows failed; 3 rows not fetched: out of time",
            "    row-5: sha256 differs",
        ]
    else:
        found = [
            "FAIL object_rows: 2 rows match their objects (36 B read); 3 rows not fetched: "
            "out of time"
        ]
    assert (code, lines[-2 - len(found) :]) == (
        1,
        [_ENDPOINT_PASSED, *found, "table-check: 11 passed, 1 failed"],
    )
    assert [request.url.path.rsplit("/", 1)[-1] for request in store.requests] == [
        "week-5.pdf",
        "week-4.pdf",
        "week-3.pdf",
    ]


def test_many_small_objects_each_get_the_time_of_their_request(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
) -> None:
    """Fails when the checks' time grows with the bytes they may read but not with the
    rows they read: many small objects, each read after a round trip a turn takes in its
    stride, would run past it and fail the check as rows not fetched."""
    store = Bucket()
    store.round_trip_s = 0.05
    rows = _clean(store, 30)
    held = _manifest(password, credential(tmp_path / "objects.json"))
    # A second for the checks and the bytes: the time of 20 of the store's round trips.
    monkeypatch.setattr(table_check, "CHECK_SECONDS", 1)

    code, lines, _ = _check(
        monkeypatch, capsys, Table(rows), held, "--rows", "30", "--max-bytes", "1024", store=store
    )

    assert (code, lines[-2]) == (0, "PASS object_rows: 30 rows match their objects (561 B read)")
    assert len(store.requests) == 30


@pytest.mark.parametrize("fault", ["credential", "address"])
def test_an_endpoint_no_read_could_reach_fails_and_no_object_is_read(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: Path,
    tmp_path: Path,
    fault: str,
) -> None:
    """Fails when a credential file a turn could not read, or an endpoint whose name
    resolves to a private address the profile does not allow, passes, when the line does
    not say which, or when an object is read after it."""
    store = Bucket()
    rows = _clean(store, 1)
    key_file = credential(tmp_path / "objects.json")
    if fault == "credential":
        key_file.chmod(0o644)
    else:
        store.address = ipaddress.IPv4Address("10.0.0.7")
    held = _manifest(password, key_file)

    code, lines, _ = _check(monkeypatch, capsys, Table(rows), held, store=store)

    text = {
        "credential": "the credential file cannot be read",
        "address": "objects.example.com resolves to no allowed address",
    }[fault]
    assert (code, lines[-2:]) == (
        1,
        [f"FAIL object_endpoint: {text}", "table-check: 10 passed, 1 failed"],
    )
    assert store.requests == []


def test_an_object_line_and_its_details_are_counted_once() -> None:
    """Fails when a detail line of a finding carries a status a count would read, or a
    row's id reaches the terminal unescaped."""
    found = table_kit.judge_object_rows(0, [("row-\x1b[2J", "missing")], 0, 0, 1024)
    assert found.line().splitlines() == [
        "FAIL object_rows: 1 of 1 row failed",
        "    row-\\x1b[2J: missing",
    ]


def test_rows_not_fetched_are_named_and_only_the_byte_bound_counts_neither_way() -> None:
    """Fails when the rows the byte bound or the check's time left are not named, when a
    check the byte bound alone left without a judged row passes or fails, or when rows
    the check's time ran out before do not fail it, whatever it judged first: a turn
    would cut those reads too."""
    found = table_kit.judge_object_rows(0, [], 2, 0, 1024)
    assert (found.status, found.text) == ("INFO", "2 rows not fetched: past --max-bytes 1 KiB")
    found = table_kit.judge_object_rows(1, [], 2, 18, 1024)
    assert (found.status, found.text) == (
        "PASS",
        "1 row matches its object (18 B read); 2 rows not fetched: past --max-bytes 1 KiB",
    )
    found = table_kit.judge_object_rows(0, [], 2, 0, 1024, late=3)
    assert (found.status, found.text, found.details) == (
        "FAIL",
        "2 rows not fetched: past --max-bytes 1 KiB; 3 rows not fetched: out of time",
        (),
    )
    found = table_kit.judge_object_rows(1, [], 0, 18, 1024, late=1)
    assert (found.status, found.text) == (
        "FAIL",
        "1 row matches its object (18 B read); 1 row not fetched: out of time",
    )
    found = table_kit.judge_object_rows(0, [], 0, 0, 1024)
    assert (found.status, found.text) == ("INFO", "the table has no current row to check")
