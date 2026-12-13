"""Each coding tool's session store, read as the tool writes it: where it lives (and the
variable that moves it), how its log is replayed, which project a session belongs to,
what is left out, and that a store in a format nobody knows is skipped by name."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from server.cli._transcripts import (
    CLIENT_IDS,
    claude_code,
    client,
    codex,
    gemini,
    opencode,
    scan_sessions,
    select_sessions,
)
from server.cli._transcripts.model import ScanContext, SessionInfo
from server.identity.app.token_clients import CONFIG_PATHS
from tests.unit.transcript_source_fixtures import (
    clean_client_env,
    gemini_messages,
    iso,
    oc_session,
    project_hash,
    times,
    write_claude_session,
    write_codex_session,
    write_gemini_json,
    write_gemini_jsonl,
    write_gemini_registry,
    write_opencode_db,
    write_opencode_tree,
)


def _ctx(home: Path, **env: str) -> ScanContext:
    return ScanContext(home, env, "linux", [], say=lambda _t: None)


def _texts(info: SessionInfo, ctx: ScanContext) -> list[tuple[str, str]]:
    return [(t.role, t.content) for t in client(info.client).turns(info, ctx)]


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    return clean_client_env(monkeypatch, tmp_path)


TURNS = [("user", "hello"), ("assistant", "hi there")]


def test_claude_code_honours_claude_config_dir(home: Path, tmp_path: Path) -> None:
    write_claude_session(home, "in-home", TURNS)
    moved = tmp_path / "claude-config"
    write_claude_session(home, "moved", TURNS, config_dir=moved, cwd="/work/moved")
    [info] = claude_code.scan(_ctx(home, CLAUDE_CONFIG_DIR=str(moved)))
    assert (info.client, info.session_id, info.project) == ("claude-code", "moved", "/work/moved")
    assert [i.session_id for i in claude_code.scan(_ctx(home))] == ["in-home"]


def test_codex_honours_codex_home(home: Path, tmp_path: Path) -> None:
    write_codex_session(home, "in-home", TURNS)
    moved = tmp_path / "codex-home"
    write_codex_session(home, "moved", TURNS, codex_home=moved, cwd="/work/moved")
    [info] = codex.scan(_ctx(home, CODEX_HOME=str(moved)))
    assert (info.client, info.session_id, info.project) == ("codex", "moved", "/work/moved")
    assert [i.session_id for i in codex.scan(_ctx(home))] == ["in-home"]


def _msg(mid: str, kind: str, content: Any, at: str) -> dict[str, Any]:
    return {"id": mid, "type": kind, "content": content, "timestamp": at}


def test_gemini_jsonl_applies_rewind_patch_and_upsert(home: Path) -> None:
    at = [iso(t) for t in times(9)]
    root = home / ".gemini"
    write_gemini_jsonl(
        root,
        "app",
        "g1",
        [
            _msg("m0", "user", "first", at[0]),
            _msg("m1", "gemini", "draft", at[1]),
            _msg("m1", "gemini", "final answer", at[1]),  # upsert by id
            _msg("m2", "user", "second", at[2]),
            _msg("m3", "gemini", "reply to second", at[3]),
            {"$rewindTo": "m2"},  # drops m2 and everything after it
            _msg("m4", "user", "third", at[4]),
            {"$patch": {"id": "m4", "content": "third, edited"}},
            _msg("m5", "gemini", "removed", at[5]),
            _msg("m6", "gemini", "kept", at[6]),
            {"$patch": {"removeIds": ["m5"]}},
            _msg("m7", "user", "moved last", at[7]),
            {"$patch": {"orderIds": ["m0", "m1", "m4", "m6", "m7"]}},
            {"$set": {"summary": "a chat"}},
        ],
    )
    ctx = _ctx(home)
    [info] = gemini.scan(ctx)
    turns = gemini.turns(info, ctx)
    assert [(t.role, t.content) for t in turns] == [
        ("user", "first"),
        ("assistant", "final answer"),
        ("user", "third, edited"),
        ("assistant", "kept"),
        ("user", "moved last"),
    ]
    assert [t.timestamp for t in turns] == [at[0], at[1], at[4], at[6], at[7]]
    assert [t.native_id for t in turns] == ["m0", "m1", "m4", "m6", "m7"]
    assert (info.first_ts, info.last_ts) == (at[0], at[7])
    assert ctx.skipped == []


def test_gemini_legacy_json_and_jsonl_copy_dedupe_by_session(home: Path) -> None:
    root = home / ".gemini"
    at = times(3)
    write_gemini_json(root, "app", "g1", gemini_messages(TURNS, start=at[0]))
    longer = gemini_messages([*TURNS, ("user", "and then")], start=at[0])
    jsonl = write_gemini_jsonl(root, "app", "g1", longer)
    ctx = _ctx(home)
    assert len(list(gemini.scan(ctx))) == 2  # the store holds both copies
    [info] = scan_sessions(ctx, ["gemini"])
    assert info.path == jsonl and info.session_id == "g1"
    assert _texts(info, ctx)[-1] == ("user", "and then")


def test_gemini_project_from_project_root_registry_or_hash(home: Path) -> None:
    root = home / ".gemini"
    write_gemini_registry(root, "a", "/work/a")
    write_gemini_registry(root, "b", "/work/b", project_root_file=False)
    for folder in "abc":
        write_gemini_json(
            root, folder, f"g-{folder}", gemini_messages(TURNS), project=f"/work/{folder}"
        )
    found = {i.session_id: i for i in scan_sessions(_ctx(home), ["gemini"])}
    assert {sid: i.project for sid, i in found.items()} == {
        "g-a": "/work/a",
        "g-b": "/work/b",
        "g-c": "",  # known only by its hash
    }
    assert found["g-c"].project_hash == project_hash("/work/c")
    sessions = list(found.values())
    assert [i.session_id for i in select_sessions(sessions, under=Path("/work/c"))] == ["g-c"]
    assert [i.session_id for i in select_sessions(sessions, projects=["/work/c"])] == ["g-c"]
    assert select_sessions(sessions, under=Path("/work/c/sub")) == []  # the exact root only
    assert [i.session_id for i in select_sessions(sessions, under=Path("/work/a"))] == ["g-a"]


def test_gemini_skips_subagent_and_ignored_user_lines(home: Path) -> None:
    root = home / ".gemini"
    at = [iso(t) for t in times(8)]
    write_gemini_json(root, "app", "sub", gemini_messages(TURNS), kind="subagent")
    messages = [
        _msg("m0", "user", "/memory show", at[0]),
        _msg("m1", "user", "?", at[1]),
        _msg("m2", "user", "<session_context>cwd</session_context>", at[2]),
        {**_msg("m3", "user", "expanded @file text", at[3]), "displayContent": "read @file"},
        _msg("m4", "info", "Loaded 3 tools", at[4]),
        _msg(
            "m5", "gemini", [{"text": "thinking", "thought": True}, {"text": "the answer"}], at[5]
        ),
        _msg("m6", "error", "quota", at[6]),
        _msg("m7", "gemini", "", at[7]),
    ]
    write_gemini_json(root, "app", "main", messages)
    ctx = _ctx(home)
    [info] = gemini.scan(ctx)
    assert info.session_id == "main" and ctx.skipped == []
    assert _texts(info, ctx) == [("user", "read @file"), ("assistant", "the answer")]


def _oc(home: Path, **env: str) -> tuple[ScanContext, dict[str, SessionInfo]]:
    ctx = _ctx(home, **env)
    return ctx, {i.session_id: i for i in scan_sessions(ctx, ["opencode"])}


def _oc_dir(home: Path) -> Path:
    return home / ".local" / "share" / "opencode"


def test_opencode_v2_parts_and_inline_content(home: Path) -> None:
    turns = [("user", "plan it"), ("assistant", "step one\n\nstep two"), ("user", "go")]
    parts = oc_session("parts", turns)
    write_opencode_db(_oc_dir(home) / "opencode.db", v2=[parts])
    write_opencode_db(
        _oc_dir(home) / "opencode-inline.db",
        v2=[oc_session("inline", turns, directory="/work/other")],
        parts=False,
    )
    ctx, found = _oc(home)
    assert set(found) == {"parts", "inline"}
    for info in found.values():
        got = opencode.turns(info, ctx)
        assert [(t.role, t.content) for t in got] == turns
        assert [t.native_id for t in got] == [f"{info.session_id}-m{i}" for i in range(3)]
    assert found["inline"].project == "/work/other"
    got = opencode.turns(found["parts"], ctx)
    assert [t.timestamp for t in got] == [iso(m.at) for m in parts.messages]
    assert ctx.skipped == []


def test_opencode_prefers_v2_then_v1_then_json_tree(home: Path) -> None:
    data = _oc_dir(home)
    one = [("user", "q")]
    write_opencode_db(
        data / "opencode.db",
        v2=[oc_session("a", [("user", "from v2")])],
        v1=[oc_session("a", [("user", "from v1")]), oc_session("b", [("user", "b from v1")])],
    )
    write_opencode_tree(
        data,
        [
            oc_session("a", [("user", "from tree")]),
            oc_session("b", [("user", "b from tree")]),
            oc_session("c", [("user", "c from tree"), *one]),
        ],
    )
    ctx, found = _oc(home)
    assert {sid: _texts(i, ctx)[0][1] for sid, i in found.items()} == {
        "a": "from v2",
        "b": "b from v1",
        "c": "c from tree",
    }
    assert found["c"].path.suffix == ".json"
    assert ctx.skipped == []


def test_opencode_skips_child_sessions_and_incomplete_assistant(home: Path) -> None:
    data = _oc_dir(home)
    v2 = oc_session("v2", [("user", "ask"), ("assistant", "done"), ("assistant", "writing")])
    v2.messages[2].completed = False
    v1 = oc_session("v1", [("user", "ask"), ("assistant", "short"), ("assistant", "answer")])
    v1.messages[1].summary = True
    write_opencode_db(data / "opencode.db", v2=[v2, oc_session("child-2", TURNS, parent="v2")])
    write_opencode_db(data / "opencode-old.db", v1=[v1, oc_session("child-1", TURNS, parent="v1")])
    write_opencode_tree(data, [oc_session("child-t", TURNS, parent="v1")])
    ctx, found = _oc(home)
    assert set(found) == {"v2", "v1"}
    assert _texts(found["v2"], ctx) == [("user", "ask"), ("assistant", "done")]
    assert _texts(found["v1"], ctx) == [("user", "ask"), ("assistant", "answer")]


def test_opencode_store_that_must_be_copied_is_copied_once_per_run(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every opencode session lives in one store: the scan and each session's turns read
    the one copy of a store that cannot be read in place, and the run deletes it."""
    db = write_opencode_db(
        _oc_dir(home) / "opencode.db",
        v2=[oc_session("a", TURNS), oc_session("b", TURNS, directory="/work/b")],
    )
    (db.parent / "opencode.db-journal").write_bytes(b"")  # a journal left by a crash
    copied: list[str] = []
    real = shutil.copyfile

    def copyfile(src: Path, dst: Path) -> Path:
        out = real(src, dst)
        copied.append(Path(src).name)
        return out

    monkeypatch.setattr(shutil, "copyfile", copyfile)
    said: list[str] = []
    ctx = ScanContext(home, {}, "linux", [], say=said.append)
    try:
        found = {i.session_id: i for i in scan_sessions(ctx, ["opencode"])}
        assert {sid: _texts(info, ctx) for sid, info in found.items()} == {"a": TURNS, "b": TURNS}
    finally:
        ctx.copies.close()
    assert copied == ["opencode.db", "opencode.db-journal"]
    assert len(said) == 1 and said[0].startswith(f"copying {db} (")
    assert list((tmp_path / "tmp").iterdir()) == []


def test_opencode_db_path_honours_opencode_db_and_xdg(home: Path, tmp_path: Path) -> None:
    write_opencode_db(_oc_dir(home) / "opencode.db", v2=[oc_session("default", TURNS)])
    write_opencode_db(_oc_dir(home) / "named.db", v2=[oc_session("relative", TURNS)])
    absolute = write_opencode_db(tmp_path / "x" / "abs.db", v2=[oc_session("absolute", TURNS)])
    xdg = tmp_path / "xdg"
    write_opencode_db(xdg / "opencode" / "opencode-dev.db", v2=[oc_session("xdg", TURNS)])
    assert set(_oc(home)[1]) == {"default"}
    assert set(_oc(home, OPENCODE_DB="named.db")[1]) == {"relative"}
    assert set(_oc(home, OPENCODE_DB=str(absolute))[1]) == {"absolute"}
    assert set(_oc(home, XDG_DATA_HOME=str(xdg))[1]) == {"xdg"}
    assert set(_oc(home, OPENCODE_DB="missing.db")[1]) == set()


def _unknown_gemini(home: Path) -> Path:
    path = home / ".gemini" / "tmp" / "app" / "chats" / "session-x.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"turns": []}), encoding="utf-8")
    return path


def _unknown_opencode(home: Path) -> Path:
    path = _oc_dir(home) / "opencode.db"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE session_v2 (id TEXT, name TEXT)")
        conn.execute("CREATE TABLE session_message (id TEXT)")
    return path


def _unknown_opencode_parts(home: Path) -> Path:
    """A 2.x store whose `session_part` has columns the turn read does not know."""
    path = write_opencode_db(
        _oc_dir(home) / "opencode.db", v2=[oc_session("s", TURNS)], parts=False
    )
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE session_part (id TEXT, body TEXT)")
    return path


@pytest.mark.parametrize(
    ("client_id", "write", "reason"),
    [
        ("gemini", _unknown_gemini, "unknown Gemini CLI session format"),
        ("opencode", _unknown_opencode, "unknown opencode database format"),
        ("opencode", _unknown_opencode_parts, "unknown opencode database format"),
    ],
)
def test_unknown_format_is_skipped_naming_the_file(
    home: Path, client_id: str, write: Any, reason: str
) -> None:
    path = write(home)
    write_claude_session(home, "fine", TURNS)
    ctx = _ctx(home)
    found = scan_sessions(ctx, [client_id, "claude-code"])
    assert [i.session_id for i in found] == ["fine"]
    assert [(s.path, s.reason) for s in ctx.skipped] == [(path, reason)]


def test_a_root_that_cannot_be_entered_skips_only_its_client(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a client's root raising on stat (Python 3.12's `is_dir` re-raises
    EACCES) ends the scan: the other clients are still read and the root is named."""
    write_claude_session(home, "fine", TURNS)
    write_codex_session(home, "x1", TURNS)
    codex_root = home / ".codex" / "sessions"
    is_dir = Path.is_dir

    def refusing(self: Path) -> bool:
        if self == codex_root:
            raise PermissionError(13, "Permission denied", str(self))
        return is_dir(self)

    monkeypatch.setattr(Path, "is_dir", refusing)
    ctx = _ctx(home)
    found = scan_sessions(ctx, ["codex", "claude-code"])
    assert [i.session_id for i in found] == ["fine"]
    assert [(s.path, s.reason) for s in ctx.skipped] == [
        (codex_root, "cannot read: PermissionError")
    ]


def test_client_ids_are_install_ids_or_copilot_cli() -> None:
    """The ids `--client` takes and `metadata.source` carries are the ids `loom install`
    and the token clients already use, so one tool has one name."""
    assert CLIENT_IDS == ("claude-code", "codex", "gemini", "opencode")
    assert all(c in CONFIG_PATHS or c == "copilot-cli" for c in CLIENT_IDS)
    assert len({client(c).label for c in CLIENT_IDS}) == len(CLIENT_IDS)
    assert {c for c in CLIENT_IDS if client(c).plugin} == {"claude-code", "codex"}
