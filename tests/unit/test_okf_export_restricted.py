"""`loom export`'s summary line counts the rows it left out for carrying per-item items, of
those the caller's check admits, from the `include_per_item` entry of its memory.list
answers, each of which counts over the whole listing, and names no item. It prints no
count for an answer with no entry, a count that failed or is no number, or 0, and no file
of the bundle holds one."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from server.cli import okf as cli_okf
from server.core.per_item_scope import FIELD
from tests.unit.cli_notes import okf_client_over
from tests.unit.okf_fakes import FakeLoom

_LEFT = "rows that drew on items only some readers may open left out as restricted"
# No entry: a server that counts nothing the field leaves out.
_NO_ENTRY = object()


class _Counting:
    """`FakeLoom` behind a server whose every memory.list page counts `left_out`
    (`_NO_ENTRY`: answers no entry)."""

    def __init__(self, left_out: object) -> None:
        self.loom, self.left_out = FakeLoom(), left_out
        self.loom.put("writer-a", "a", value="The queue drains nightly.", status="active")
        self.loom.put("writer-a", "b", value="The index rebuilds weekly.", status="active")
        self.ops: list[str] = []

    async def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        self.ops.append(op)
        answer = await self.loom.post(op, body)
        if op != "memory.list" or self.left_out is _NO_ENTRY:
            return answer
        entry = {
            "field": FIELD,
            "requested": body.get(FIELD),
            "served": {"items": "none", "rows": "none"},
            "setting": None,
            "reason": "left_out",
            "left_out": self.left_out,
        }
        return {**answer, "applied": [entry]}


def _export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: _Counting, *flags: str
) -> None:
    """`loom export` of `dst` from `server`, without its links."""
    okf_client_over(monkeypatch, server, {})
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(
        ["export", "--server-url", "http://loom", "--token", "t", "--org", "acme"]
        + ["--namespace", "dst", "--out", str(tmp_path / "b"), "--no-links", *flags]
    )
    assert int(args.func(args)) == 0


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_the_summary_counts_the_listing_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
) -> None:
    """Fails when the summary line sums the count each memory.list page answers over the
    whole listing, or when a file of the bundle names the count: a bundle reaches readers
    no item's list was checked for."""
    monkeypatch.setattr(cli_okf, "_PAGE", 1)  # one row a page: two pages
    server = _Counting(2)
    _export(tmp_path, monkeypatch, server, *flags)
    summary = capsys.readouterr().out.splitlines()[0]
    assert summary.startswith(("wrote 2 concepts", "would write"))
    assert summary.endswith(f", 2 {_LEFT}")
    assert server.ops.count("memory.list") == 2
    written = [p.read_text() for p in (tmp_path / "b").rglob("*") if p.is_file()]
    assert not any("restricted" in text for text in written)


@pytest.mark.parametrize("flags", [("--limit", "1"), ("--include-tombstoned",)])
def test_a_listing_read_once_counts_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
) -> None:
    """Fails when an export that does not compare its listing with memory.keys (one stopped
    at `--limit`, or one that keeps deleted rows) loses the count its listing answered."""
    server = _Counting(2)
    _export(tmp_path, monkeypatch, server, *flags)
    assert "memory.keys" not in server.ops
    assert capsys.readouterr().out.splitlines()[0].endswith(f", 2 {_LEFT}")


@pytest.mark.parametrize(
    "left_out", [_NO_ENTRY, None, 0, True], ids=["no-entry", "failed", "none", "not-a-number"]
)
def test_no_count_is_printed_without_a_whole_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    left_out: object,
) -> None:
    """Fails when the summary line names restricted rows for a server that counts none, a
    count that failed or is no number (a partial count would read as exact), or a count
    of 0."""
    _export(tmp_path, monkeypatch, _Counting(left_out))
    assert "restricted" not in capsys.readouterr().out
