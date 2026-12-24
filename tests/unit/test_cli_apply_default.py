"""Write commands that rewrite stored rows are dry runs unless given --apply."""

from __future__ import annotations

import argparse
from unittest.mock import AsyncMock

import pytest

from server.cli import app, dispatch
from server.cli._apply import APPLY_HINT, add_apply_flags, dry_run_hint

# (argv without the write switch) for every --apply-gated command
GATED: list[list[str]] = [
    ["reconcile-status", "--org", "o", "--namespace", "n"],
    ["period-digest", "--org", "o", "--namespace", "n"],
    ["rechunk", "--org", "o", "--namespace", "n"],
    ["tracker-embed-reset", "--org", "o", "--namespace", "n"],
    ["code", "compact"],
    ["code", "answers-purge", "--all"],
    ["code", "describe-reset", "--org", "o", "--namespace", "n"],
    ["integrity-repair"],
    ["sensitivity-sweep", "--org", "o"],
    ["demote-activity-narration", "--org", "o", "--namespace", "n"],
    ["namespaces-adopt", "--org", "o", "--owner", "u"],
]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for add in app._SUBCOMMAND_BUILDERS:
        add(sub)
    return parser


@pytest.mark.parametrize("argv", GATED, ids=lambda a: " ".join(a[:2]))
def test_default_is_a_dry_run_and_apply_writes(argv: list[str]) -> None:
    p = _parser()
    assert p.parse_args(argv).dry_run is True
    assert p.parse_args([*argv, "--dry-run"]).dry_run is True
    assert p.parse_args([*argv, "--apply"]).dry_run is False
    with pytest.raises(SystemExit):
        p.parse_args([*argv, "--apply", "--dry-run"])


def test_a_successful_dry_run_ends_with_the_apply_hint() -> None:
    p = argparse.ArgumentParser()
    add_apply_flags(p, writes="write")
    assert dry_run_hint(p.parse_args([]), 0) == APPLY_HINT
    assert dry_run_hint(p.parse_args([]), 1) is None
    assert dry_run_hint(p.parse_args(["--apply"]), 0) is None
    # a command without the switch never gets the hint
    assert dry_run_hint(argparse.Namespace(dry_run=True), 0) is None


def test_dispatch_prints_the_hint_on_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    p = argparse.ArgumentParser()
    add_apply_flags(p, writes="write")
    args = p.parse_args([])
    args.cmd = "demo-cmd"
    args.func = lambda a: print('{"ok": true}') or 0
    assert dispatch._dispatch(args) == 0
    out = capsys.readouterr()
    assert out.out == '{"ok": true}\n' and APPLY_HINT in out.err


def test_answers_purge_dry_run_samples_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio

    from server.cli import code_maintenance

    rows = [{"llm_model": "m", "question": f"q{i}"} for i in range(12)]
    written: list[object] = []

    class _CH:
        connected = False

        async def connect(self) -> None: ...

        async def disconnect(self) -> None: ...

        async def query_all(self, sql: str, params: object = None) -> list[dict[str, str]]:
            return rows

    class _Repo:
        _ch = _CH()

        async def insert_rows(self, table: str, out: list[object]) -> None:
            written.extend(out)

        @staticmethod
        def tombstone_of(table: str, r: dict[str, str]) -> dict[str, str]:
            return r

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    # An org-declaring run checks its deployment first; this fake ClickHouse records none.
    monkeypatch.setattr("server.core.pg_profile.check_configured", AsyncMock(return_value=None))
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Repo)
    args = _parser().parse_args(
        ["code", "answers-purge", "--all", "--org", "o", "--namespace", "n"]
    )
    assert asyncio.run(code_maintenance._answers_purge(args)) == 0
    out = capsys.readouterr().out
    assert "would tombstone 12" in out and "q9" in out and "q10" not in out and "2 more" in out
    assert written == []
    args = _parser().parse_args(
        ["code", "answers-purge", "--all", "--org", "o", "--namespace", "n", "--apply"]
    )
    assert asyncio.run(code_maintenance._answers_purge(args)) == 0
    assert len(written) == 12


class _DescribeResetEmbedder:
    """The fake n-gram embedder's vector math without its customer gate."""

    def __init__(self) -> None:
        from server.embedding.fake import FakeNGramEmbedder

        self._real = FakeNGramEmbedder(dim=8)

    model_name = "fake-ngram-8"
    dim = 8

    async def embed(self, text: str) -> list[float]:
        return self._real._embed_raw(text)


def _describe_reset_row(
    *,
    chunk_id: str,
    org: str = "o",
    namespace: str = "n",
    source: str = "llm",
    description: str = "[fake-synthesis: fake-echo-1] one line",
    tombstoned: bool = False,
) -> dict[str, object]:
    """A live `code_chunks` row as ingest wrote it, description included."""
    from datetime import UTC, datetime

    from server.code.domain.extract.context_text import build_context_text
    from server.code.store.index.rows import build_row

    content = "void push(Entry e) {}\n"
    return build_row(
        "code_chunks",
        org=org,
        namespace=namespace,
        embedding_model="fake-ngram-8",
        path="src/Queue.cpp",
        chunk_id=chunk_id,
        scope="DB::Queue::push",
        kind="function",
        content=content,
        context_text=build_context_text(
            path="src/Queue.cpp",
            scope="DB::Queue::push",
            signature="(Entry e)",
            description=description,
            content=content,
            calls=["DB::Queue::flush"],
            callers=["DB::Handler::run"],
        ),
        context_description=description,
        context_source=source,
        embedding=[0.0] * 8,
        embedding_dim=8,
        tombstoned_at=datetime(2026, 1, 1, tzinfo=UTC) if tombstoned else None,
    )


class _DescribeResetStore:
    """Live `code_chunks` rows with the reset's read and write semantics: the
    query matches the command's WHERE clause, an insert supersedes the live
    row of its key."""

    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = list(rows)
        self.written: list[dict[str, object]] = []

    async def query_all(
        self, sql: str, params: dict[str, object] | None = None
    ) -> list[dict[str, object]]:
        p = params or {}
        return [
            r
            for r in self.rows
            if r.get("org") == p.get("org")
            and r.get("namespace") == p.get("ns")
            and r.get("embedding_model") == p.get("model")
            and r.get("context_source") == "llm"
            and str(r.get("context_description") or "").startswith(str(p.get("prefix")))
            and r.get("tombstoned_at") is None
        ]

    async def insert_rows(self, table: str, out: list[dict[str, object]]) -> None:
        # ReplacingMergeTree FINAL semantics: the highest version of a key is
        # the row reads return, whichever write landed last.
        self.written.extend(out)
        for row in out:
            newer = [
                r
                for r in self.rows
                if r["chunk_id"] == row["chunk_id"]
                and int(r["version"] or 0) > int(row["version"] or 0)
            ]
            self.rows = [r for r in self.rows if r["chunk_id"] != row["chunk_id"]] + (
                newer or [row]
            )


def _run_describe_reset(
    monkeypatch: pytest.MonkeyPatch,
    store: _DescribeResetStore,
    argv: list[str],
    embedder: object | None = None,
) -> int:
    import asyncio

    from server.cli import code_maintenance

    class _CH:
        connected = False

        async def connect(self) -> None: ...

        async def disconnect(self) -> None: ...

    class _Repo:
        _ch = store

        insert_rows = store.insert_rows

        @staticmethod
        def moved_of(
            table: str, live_row: dict[str, object], **updates: object
        ) -> dict[str, object]:
            from server.code.store.index.base import CodeRepoBase

            return CodeRepoBase.moved_of(table, live_row, **updates)

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    # An org-declaring run checks its deployment first; this fake ClickHouse records none.
    monkeypatch.setattr("server.core.pg_profile.check_configured", AsyncMock(return_value=None))
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Repo)
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder",
        lambda: embedder if embedder is not None else _DescribeResetEmbedder(),
    )
    args = _parser().parse_args(argv)
    return asyncio.run(code_maintenance._describe_reset(args))


def test_describe_reset_dry_run_samples_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _DescribeResetStore(
        [
            _describe_reset_row(chunk_id=f"c{i}", description=f"[fake-synthesis: fake] q{i}")
            for i in range(12)
        ]
    )
    assert (
        _run_describe_reset(
            monkeypatch, store, ["code", "describe-reset", "--org", "o", "--namespace", "n"]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "would reset 12 chunks" in out and "q9" in out and "q10" not in out and "2 more" in out
    assert store.written == []
    assert (
        _run_describe_reset(
            monkeypatch,
            store,
            ["code", "describe-reset", "--org", "o", "--namespace", "n", "--apply"],
        )
        == 0
    )
    assert len(store.written) == 12


def test_describe_reset_apply_resets_only_fake_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.code.domain.extract.context_text import build_context_text
    from server.embedding.fake import FakeNGramEmbedder

    fake = _describe_reset_row(chunk_id="fake")
    real = _describe_reset_row(chunk_id="real", description="Summarises the queue.")
    structural = _describe_reset_row(chunk_id="struct", source="structural", description="")
    other_ns = _describe_reset_row(chunk_id="other", namespace="other")
    tombstoned = _describe_reset_row(chunk_id="dead", tombstoned=True)
    store = _DescribeResetStore([fake, real, structural, other_ns, tombstoned])
    assert (
        _run_describe_reset(
            monkeypatch,
            store,
            ["code", "describe-reset", "--org", "o", "--namespace", "n", "--apply"],
        )
        == 0
    )
    assert "reset 1 chunks" in capsys.readouterr().out
    assert len(store.written) == 1
    (reset,) = store.written
    content = "void push(Entry e) {}\n"
    expected_text = build_context_text(
        path="src/Queue.cpp",
        scope="DB::Queue::push",
        signature="(Entry e)",
        content=content,
        calls=["DB::Queue::flush"],
        callers=["DB::Handler::run"],
    )
    assert reset["context_description"] == ""
    assert reset["context_source"] == "structural"
    assert reset["context_text"] == expected_text
    assert reset["embedding"] == FakeNGramEmbedder(dim=8)._embed_raw(expected_text)
    assert reset["embedding_dim"] == 8
    assert reset["chunk_id"] == "fake" and reset["version"] > int(fake["version"] or 0)
    assert [r["chunk_id"] for r in store.rows] == ["real", "struct", "other", "dead", "fake"]
    assert store.rows[0] is real and store.rows[1] is structural
    assert store.rows[2] is other_ns and store.rows[3] is tombstoned
    assert (
        _run_describe_reset(
            monkeypatch,
            store,
            ["code", "describe-reset", "--org", "o", "--namespace", "n", "--apply"],
        )
        == 0
    )
    assert "no live chunks with a fake description matched" in capsys.readouterr().out
    assert len(store.written) == 1


def test_describe_reset_tombstone_during_embedding_stays_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ingestion tombstones the selected chunk while the reset's embedding
    call is in flight; the reset write must not make it searchable again."""
    from server.code.store.index.base import CodeRepoBase

    live = _describe_reset_row(chunk_id="gone")
    store = _DescribeResetStore([live])

    class _TombstoningEmbedder(_DescribeResetEmbedder):
        async def embed(self, text: str) -> list[float]:
            tombstone = CodeRepoBase.tombstone_of("code_chunks", live)
            await store.insert_rows("code_chunks", [tombstone])
            return await super().embed(text)

    assert (
        _run_describe_reset(
            monkeypatch,
            store,
            ["code", "describe-reset", "--org", "o", "--namespace", "n", "--apply"],
            embedder=_TombstoningEmbedder(),
        )
        == 0
    )
    (final,) = [r for r in store.rows if r["chunk_id"] == "gone"]
    assert final["tombstoned_at"] is not None
