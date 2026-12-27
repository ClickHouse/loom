"""`loom export`'s summary line counts the items the rows it left out for carrying per-item
items drew on, from the `include_per_item` entry of the memory.keys answer, the one read
of the whole namespace, and names no item. It prints no count when that read did not run,
was cut short, answered none or counted none, and no file of the bundle holds one."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from server.cli import okf as cli_okf
from server.core.per_item_scope import FIELD
from tests.unit.cli_notes import okf_client_over
from tests.unit.okf_fakes import FakeLoom

_LEFT = "item(s) only some readers may open left out as restricted"
# No entry: a server that counts nothing the field leaves out.
_NO_ENTRY = object()
# What each memory.list page counts, which is never the namespace's count.
_PAGE_LEFT_OUT = 3


def _applied(body: dict[str, Any], left_out: object) -> dict[str, Any]:
    """The `applied` of an answer to `body` whose read counted `left_out`."""
    entry = {
        "field": FIELD,
        "requested": body.get(FIELD),
        "served": {"items": "none", "rows": "none"},
        "setting": None,
        "reason": "left_out",
        "left_out": left_out,
    }
    return {"applied": [entry]}


class _Counting:
    """`FakeLoom` behind a server whose memory.keys answer counts `left_out` (`_NO_ENTRY`:
    answers no entry), and whose memory.list pages each count `_PAGE_LEFT_OUT`."""

    def __init__(self, left_out: object, *, cut: bool = False) -> None:
        self.loom, self.left_out, self.cut = FakeLoom(), left_out, cut
        self.loom.put("writer-a", "a", value="The queue drains nightly.", status="active")
        self.loom.put("writer-a", "b", value="The index rebuilds weekly.", status="active")
        self.ops: list[str] = []

    async def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        self.ops.append(op)
        answer = await self.loom.post(op, body)
        if op == "memory.list":
            return {**answer, **_applied(body, _PAGE_LEFT_OUT)}
        if op == "memory.keys" and self.left_out is not _NO_ENTRY:
            return {**answer, **_applied(body, self.left_out), "truncated": self.cut}
        return answer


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
def test_the_summary_takes_the_count_memory_keys_answers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
) -> None:
    """Fails when the summary line takes a memory.list page's count, or a sum of them, in
    place of the memory.keys answer's, or when a file of the bundle names the count: a
    bundle reaches readers no item's list was checked for."""
    monkeypatch.setattr(cli_okf, "_PAGE", 1)  # one row a page: two pages
    server = _Counting(2)
    _export(tmp_path, monkeypatch, server, *flags)
    summary = capsys.readouterr().out.splitlines()[0]
    assert summary.startswith(("wrote 2 concepts", "would write"))
    assert summary.endswith(f", rows that drew on 2 {_LEFT}")
    assert server.ops.count("memory.list") == 2
    written = [p.read_text() for p in (tmp_path / "b").rglob("*") if p.is_file()]
    assert not any("restricted" in text for text in written)


@pytest.mark.parametrize("flags", [("--limit", "1"), ("--include-tombstoned",)])
def test_no_count_is_printed_when_memory_keys_did_not_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
) -> None:
    """Fails when an export that does not read memory.keys (one stopped at `--limit`, or
    one that keeps deleted rows) prints a count from its memory.list pages."""
    server = _Counting(2)
    _export(tmp_path, monkeypatch, server, *flags)
    assert "memory.keys" not in server.ops
    assert "restricted" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("left_out", "cut"),
    [(_NO_ENTRY, False), (None, False), (0, False), (True, False), (2, True)],
    ids=["no-entry", "failed", "none", "not-a-number", "cut-short"],
)
def test_no_count_is_printed_without_a_whole_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    left_out: object,
    cut: bool,
) -> None:
    """Fails when the summary line names restricted rows for a server that counts none, a
    count that failed or is no number (a partial count would read as exact), an answer
    cut short, or a count of 0."""
    _export(tmp_path, monkeypatch, _Counting(left_out, cut=cut))
    assert "restricted" not in capsys.readouterr().out
