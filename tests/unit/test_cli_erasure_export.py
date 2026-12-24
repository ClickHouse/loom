"""`loom erasure export` and `loom erasure speaker export` follow every section's next page
into `<out>.partial` and give it its name only once the last page is written; a refused
page, or one a server answered without the cursor, leaves no file."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from server.cli.login import SDK_COMMANDS
from tests.unit.test_cli_curator import _wired

ROOT = Path(__file__).resolve().parents[2]
PREVIEW = ROOT / "tests" / "unit" / "fixtures" / "erasure" / "preview_saved.json"


def _next(cursor: str) -> dict[str, Any]:
    return {"op": "erasure.export", "arguments": {"scope_type": "user_id", "cursor": cursor}}


def _section(rows: list[Any], cursor: str = "") -> dict[str, Any]:
    return {"rows": rows, "count": len(rows), "truncated": bool(cursor),
            "next": _next(cursor) if cursor else None}  # fmt: skip


FIRST = {
    "exported_at": "2026-11-02T10:00:00",
    "as_of": "2026-11-02T10:00:00",
    "org": "acme",
    "scope_type": "user_id",
    "scope_value": "u-42",
    "requester": "r",
    "counts": {"memory": 2, "audit_log": 1, "read_receipts": 0},
    "memory": _section([{"k": 1}, {"k": 2}], "m2"),
    "audit_log": _section([{"a": 1}], "a2"),
    "read_receipts": _section([]),
}
PAGES = {
    "m2": {"counts": {"memory": 2}, "memory": _section([{"k": 3}, {"k": 4}], "m3")},
    "m3": {"counts": {"memory": 1}, "memory": _section([{"k": 5}])},
    "a2": {"counts": {"audit_log": 1}, "audit_log": _section([{"a": 2}])},
}


class _Server:
    """Answers the first page, then each continuation by its cursor; `seen` runs on every
    call before it is answered."""

    def __init__(self, first: dict[str, Any], pages: dict[str, Any]) -> None:
        self.first, self.pages = first, pages
        self.calls: list[dict[str, Any]] = []
        self.seen: Callable[[dict[str, Any]], tuple[int, Any] | None] = lambda body: None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.calls.append(body)
        if (given := self.seen(body)) is not None:
            return httpx.Response(given[0], json=given[1])
        cursor = body.get("cursor")
        return httpx.Response(200, json=self.pages[cursor] if cursor else self.first)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    return _wired(monkeypatch, tmp_path, _Server(FIRST, PAGES))


def _export(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["erasure", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_the_export_follows_every_page_into_one_private_file(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Each section's rows in one array, its pages in order; the file is written as
    `<out>.partial` while pages are read and takes its name after the last."""
    out = tmp_path / "u-42.json"
    partial_seen: list[bool] = []

    def seen(body: dict[str, Any]) -> None:
        partial_seen.append(Path(f"{out}.partial").exists())

    server.seen = seen  # type: ignore[assignment]
    argv = ["export", "--user-id", "u-42", "--requester", "r", "--section-limit", "2"]
    code, printed, err = _export(capsys, *argv, "--out", str(out))
    assert (code, err) == (0, "")
    assert [c.get("cursor") for c in server.calls] == [None, "m2", "m3", "a2"]
    # Each continuation names the cursor of the call before, across sections.
    assert [c.get("last_cursor") for c in server.calls] == [None, None, "m2", "m3"]
    assert server.calls[0]["section_limit"] == 2 and server.calls[1]["org"] == "dev"
    assert partial_seen == [False, True, True, True] and not Path(f"{out}.partial").exists()
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    held = json.loads(out.read_text())
    assert held["memory"] == [{"k": n} for n in range(1, 6)]
    assert held["audit_log"] == [{"a": 1}, {"a": 2}] and held["read_receipts"] == []
    assert held["counts"] == {"memory": 5, "audit_log": 2, "read_receipts": 0}
    assert held["as_of"] == FIRST["as_of"] and held["scope_value"] == "u-42"
    assert printed.splitlines() == [
        f"Exported to {out} in 4 pages: memory 5, audit log 2, read receipts 0"
    ]


def test_json_prints_the_path_its_size_and_the_rows_of_each_section(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = tmp_path / "u-42.json"
    code, printed, _ = _export(
        capsys, "export", "--user-id", "u-42", "--requester", "r", "--out", str(out), "--json"
    )
    assert code == 0
    assert json.loads(printed) == {
        "path": str(out),
        "bytes": out.stat().st_size,
        "sections": {"memory": 5, "audit_log": 2, "read_receipts": 0},
    }


def test_a_refused_page_leaves_no_file_and_names_the_page(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = tmp_path / "u-42.json"
    refused = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "not an admin"}}
    server.seen = lambda body: (403, refused) if body.get("cursor") == "m3" else None
    code, _, err = _export(
        capsys, "export", "--user-id", "u-42", "--requester", "r", "--out", str(out)
    )
    assert code == 1
    assert err == (
        "loom erasure: page 3 (memory): AUTH_INSUFFICIENT: not an admin; nothing was written\n"
    )
    assert not out.exists() and not Path(f"{out}.partial").exists()


def test_an_expired_page_discards_the_file_and_says_so(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = tmp_path / "u-42.json"
    detail = {"code": "VALIDATION", "message": "expired", "reason": "page_expired"}
    server.seen = lambda body: (422, {"detail": detail}) if body.get("cursor") == "m2" else None
    code, _, err = _export(
        capsys, "export", "--user-id", "u-42", "--requester", "r", "--out", str(out)
    )
    assert code == 1
    assert err == (
        "loom erasure: page 2 (memory): This export's pages expired before it finished, so "
        "the file was incomplete and has been discarded.\n"
    )
    assert not out.exists() and not Path(f"{out}.partial").exists()


def test_a_first_page_cut_with_no_next_page_leaves_no_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A server a release behind cuts a section at the limit and names no next page:
    following it would leave rows out, so nothing is written."""
    cut = {**FIRST, "memory": {"rows": [{"k": 1}], "count": 1, "truncated": True}}
    server = _wired(monkeypatch, tmp_path, _Server(cut, PAGES))
    out = tmp_path / "u-42.json"
    code, _, err = _export(
        capsys, "export", "--user-id", "u-42", "--requester", "r", "--out", str(out)
    )
    assert code == 1
    assert err.splitlines() == [
        "loom erasure export: not applied by this server: cursor; try again after the upgrade",
        "loom erasure: page 2 (memory): nothing was written",
    ]
    assert len(server.calls) == 1
    assert not out.exists() and not Path(f"{out}.partial").exists()


def test_a_first_page_with_no_as_of_leaves_no_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A server a release behind pages no section and holds no read receipts: its first
    page is not written as a whole export even when it cut nothing."""
    older = {k: v for k, v in FIRST.items() if k not in ("as_of", "read_receipts")}
    older |= {"memory": _section([{"k": 1}]), "audit_log": _section([{"a": 1}])}
    server = _wired(monkeypatch, tmp_path, _Server(older, PAGES))
    out = tmp_path / "u-42.json"
    code, _, err = _export(
        capsys, "export", "--user-id", "u-42", "--requester", "r", "--out", str(out)
    )
    assert code == 1
    assert err.splitlines() == [
        "loom erasure export: not applied by this server: cursor; try again after the upgrade",
        "loom erasure: page 1: nothing was written",
    ]
    assert len(server.calls) == 1
    assert not out.exists() and not Path(f"{out}.partial").exists()


def test_a_file_made_at_the_name_meanwhile_is_kept(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = tmp_path / "u-42.json"

    def seen(body: dict[str, Any]) -> None:
        if body.get("cursor") == "a2":
            out.write_text("mine")

    server.seen = seen  # type: ignore[assignment]
    code, _, err = _export(
        capsys, "export", "--user-id", "u-42", "--requester", "r", "--out", str(out)
    )
    assert (code, err) == (1, f"loom erasure: {out} exists: nothing was written\n")
    assert out.read_text() == "mine" and not Path(f"{out}.partial").exists()


def test_a_page_answered_without_the_cursor_leaves_no_file(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A server a release behind ignores the cursor and answers the first page again:
    nothing of it is written, and the line names the field."""
    out = tmp_path / "u-42.json"
    again = {**FIRST, "ignored_args": ["cursor"]}
    server.seen = lambda body: (200, again) if body.get("cursor") == "a2" else None
    code, _, err = _export(
        capsys, "export", "--user-id", "u-42", "--requester", "r", "--out", str(out)
    )
    assert code == 1
    assert err.splitlines() == [
        "loom erasure export: not applied by this server: cursor; try again after the upgrade",
        "loom erasure: page 4 (audit log): nothing was written",
    ]
    assert not out.exists() and not Path(f"{out}.partial").exists()


@pytest.mark.parametrize("left", ["out", "partial", "link"])
def test_an_export_refuses_a_name_that_exists_and_sends_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path, left: str
) -> None:
    """Fails when an export overwrites a file, writes through a link, or reuses a partial
    file another run left."""
    out = tmp_path / "u-42.json"
    target = tmp_path / "elsewhere.json"
    taken = Path(f"{out}.partial") if left == "partial" else out
    if left == "link":
        out.symlink_to(target)
    else:
        taken.write_text("{}")
    code, _, err = _export(
        capsys, "export", "--user-id", "u-42", "--requester", "r", "--out", str(out)
    )
    assert (code, err) == (2, f"loom erasure: {taken} exists: name a new file\n")
    assert server.calls == [] and not target.exists()


def test_an_export_refuses_a_section_limit_out_of_range(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    argv = ["export", "--namespace", "eng", "--out", str(tmp_path / "x.json")]
    code, _, err = _export(capsys, *argv, "--section-limit", "0")
    assert (code, err) == (2, "loom erasure: --section-limit takes 1 to 100000\n")
    assert server.calls == []


def test_a_person_export_sends_the_request_the_saved_preview_builds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    first = {
        **{k: FIRST[k] for k in ("exported_at", "as_of", "org", "requester")},
        "scope_type": "speaker",
        "scope_value": "{}",
        "counts": {"items": 1},
        "items": _section([{"source_uri": "doc-1"}], "i2"),
        "unchecked": [],
    }
    pages = {"i2": {"counts": {"items": 1}, "items": _section([{"source_uri": "doc-2"}])}}
    server = _wired(monkeypatch, tmp_path, _Server(first, pages))
    out = tmp_path / "ana-export.json"
    argv = ["speaker", "export", "--preview-file", str(PREVIEW), "--requester", "r"]
    code, _, err = _export(capsys, *argv, "--out", str(out))
    assert (code, err) == (0, "")
    sent = server.calls[0]
    assert (sent["scope_type"], sent["requester"]) == ("speaker", "r")
    scope = json.loads(sent["scope_value"])
    assert scope["preview_id"] == "6f1c0f8e-2b4a-4c1e-9a57-0d3e5b7c9a10"
    assert scope["namespaces"] == ["eng"] and scope["identifiers"]["emails"] == ["ana@acme.com"]
    held = json.loads(out.read_text())
    assert [r["source_uri"] for r in held["items"]] == ["doc-1", "doc-2"]
    assert held["unchecked"] == [] and held["counts"] == {"items": 2}


def test_loom_help_names_the_export() -> None:
    assert "export what Loom holds for a user, namespaces or a preview" in SDK_COMMANDS["erasure"]
