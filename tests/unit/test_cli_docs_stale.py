"""`loom docs stale` over a scripted server: the header from the check states as served
with the local trunk's lead and the refresh hint for writers, the counts by trust class,
each mark's block, the confirm line that a shell splits back into the words it was
built from and that confirms its own row from anywhere, who is offered it, the saved
listing, and exit 2 for an unknown repository and for a server that cannot list."""

from __future__ import annotations

import json
import shlex
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from loom.cli_docs import CLI_TEXT

from tests.unit.docs_cli import BASE_URL, ScriptedServer, Wire, checkout, docs, token, wiring

COMMIT = "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0"
NOTE = '"<why it still holds>"'


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    return wiring(monkeypatch, tmp_path)


def mark(
    section: str = "Token validation",
    *,
    trust: str = "possibly_stale",
    commit: str = COMMIT,
    author: str = "dana",
    note: str = "validate() changed in a1b2c3d4e5f6; fix the file and commit",
    mark_id: str = "m1",
    changed_at: str = "2026-12-01T10:00:00Z",
    **more: Any,
) -> dict[str, Any]:
    return {
        "mark_id": mark_id,
        "cause": "code",
        "section": section,
        "section_path": [section] if section else [],
        "state": "changed",
        "change_readable": True,
        "latest_commit": commit,
        "latest_commit_author": author,
        "changed_at": changed_at,
        "parts": [{"key": "k", "state": "changed", "change_kind": "signature", "closed": None}],
        "note": note,
        "trust": trust,
        "cannot_check_note": "",
        **more,
    }


def repo_doc(path: str, *marks: dict[str, Any]) -> dict[str, Any]:
    owner = {"kind": "repository", "repo": "r1", "repo_name": "widgets", "repo_path": path}
    return {
        "namespace": "widgets",
        "source_uri": f"repo-doc:r1:{path}",
        "text_owner": owner,
        "marks": list(marks),
    }


def doc(uri: str, *marks: dict[str, Any], namespace: str = "team") -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "text_owner": {"kind": "loom"},
        "marks": list(marks),
    }


def check(note: str = "Loom has checked widgets up to a1b2c3d4e5f6", **more: Any) -> dict[str, Any]:
    return {
        "repo": "r1",
        "state": "checked",
        "reason": "",
        "name": "acme/widgets",
        "code_namespace": "widgets",
        "checked_commit": COMMIT,
        "documents_off": False,
        "note": note,
        **more,
    }


def page(*rows: dict[str, Any], checked: list[dict[str, Any]] | None = None, **more: Any) -> dict:
    return {"rows": list(rows), "checked": checked or [], "next_cursor": None, **more}


def trunk_row(my_role: str = "writer") -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "widgets",
        "primary_namespace": "widgets",
        "repo": "acme/widgets",
        "repo_key": "github.com/acme/widgets",
        "readable": True,
        "my_role": my_role,
        "documents": {"enabled": True, "paths": ["**/*.md"], "repo_id": "r1"},
    }


def _act_lines(out: str) -> list[str]:
    return [ln.strip() for ln in out.splitlines() if ln.strip().startswith("loom docs confirm")]


def test_rows_print_note_author_and_confirm_line(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(
        ScriptedServer(
            knowledge_list=[page(repo_doc("docs/specs/auth.md", mark()), checked=[check()])],
            code_repos=[{"repos": [trunk_row("viewer")]}],
        )
    )
    code, out, err = docs(capsys, "stale", "--repo", "widgets")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "Loom has checked widgets up to a1b2c3d4e5f6",
        "1 possibly stale sections",
        "1. docs/specs/auth.md › Token validation",
        "   validate() changed in a1b2c3d4e5f6; fix the file and commit",
        "   by dana",
        "   confirming this needs writer on widgets; ask a writer of it, or an admin of it to "
        "grant you writer",
    ]
    assert server.sent("knowledge.list") == [
        {
            "org": "acme",
            "namespace": "local",
            "agent": "loom-cli",
            "user_id": "-",
            "session_id": "-",
            "run_id": "-",
            "stale": True,
            "order": "stale_since",
            "limit": 100,
            "repo": "widgets",
        }
    ]


def test_each_printed_confirm_line_runs_against_its_row(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Each line is split by a shell as printed; its words are the argv it was built from,
    and run from a checkout of another repository holding a file at the same path, under
    a token whose first namespace is not the row's, they confirm the listed row."""
    rows = [
        repo_doc("docs/specs/auth.md", mark("`verifyToken`")),
        doc("guides/set up.md", mark("Paths under $HOME"), namespace="team-b"),
        doc("faq.md", mark('The "fast" path'), mark("Don't retry", mark_id="m2")),
        doc("notes.md", mark(""), mark("--dry-run", mark_id="m3")),
    ]
    wired(ScriptedServer(knowledge_list=[page(*rows)]))
    code, out, _ = docs(capsys, "stale", "--namespace", "team")
    assert code == 0
    seen = ["--seen", COMMIT[:12], "--note", "<why it still holds>"]
    expected = [
        ["docs/specs/auth.md", "--repo", "widgets", "--section", "`verifyToken`", *seen],
        ["knowledge:team-b/guides/set up.md", "--section", "Paths under $HOME", *seen],
        ["knowledge:team/faq.md", "--section", 'The "fast" path', *seen],
        ["knowledge:team/faq.md", "--section", "Don't retry", *seen],
        ["knowledge:team/notes.md", "--document", *seen],
        ["knowledge:team/notes.md", "--section=--dry-run", *seen],
    ]
    printed = _act_lines(out)
    assert [_shell_words(ln) for ln in printed] == [
        ["loom", "docs", "confirm", *w] for w in expected
    ]

    elsewhere = tmp_path / "other"
    checkout(elsewhere, "https://github.com/other/repo.git", {"docs/specs/auth.md": "# Other\n"})
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("LOOM_API_KEY", token("scratch"))
    targets = [
        ("widgets", "repo-doc:r1:docs/specs/auth.md", "`verifyToken`"),
        ("team-b", "guides/set up.md", "Paths under $HOME"),
        ("team", "faq.md", 'The "fast" path'),
        ("team", "faq.md", "Don't retry"),
        ("team", "notes.md", ""),
        ("team", "notes.md", "--dry-run"),
    ]
    for words, (namespace, uri, section) in zip(expected, targets, strict=True):
        server = wired(
            ScriptedServer(
                code_repos=[{"repos": [trunk_row()]}],
                knowledge_get=[{"found": True, "revision": 4, "text_owner": {"kind": "loom"}}],
                knowledge_update_metadata=[_cleared(section)],
            )
        )
        assert docs(capsys, "confirm", *words)[0] == 0, words
        (body,) = server.sent("knowledge.update_metadata")
        assert (body["namespace"], body["source_uri"]) == (namespace, uri)
        assert body["confirm"] == [{"section": section, "seen_commit": COMMIT[:12]}]
        assert body["expected_revision"] == 4


def _shell_words(command: str) -> list[str]:
    """The words a POSIX shell splits `command` into."""
    if shutil.which("bash") is None:
        return shlex.split(command)
    done = subprocess.run(
        ["bash", "-c", f"printf '%s\\0' {command}"], check=True, capture_output=True, text=True
    )
    return done.stdout.split("\0")[:-1]


def _cleared(section: str) -> dict[str, Any]:
    ref = {"mark_id": "m", "section": section, "cause": "code", "parts": []}
    result = {"index": 0, "section": section, "mark_id": "m", "result": "cleared"}
    return {"outcome": "updated", "marks_cleared": [ref], "confirm_results": [result]}


def test_viewer_gets_needs_writer_line(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer row of namespace.list_mine replaces the confirm line; a claim-only row, no
    row and a failed read leave the role unknown and keep it; so does an admin claim."""
    rows = [
        doc("a.md", mark()),
        doc("b.md", mark(), namespace="jwt-ns"),
        doc("c.md", mark(), namespace="new"),
    ]
    mine = {
        "rows": [
            {"namespace": "team", "role": "viewer", "status": "active"},
            {"namespace": "jwt-ns", "role": "jwt", "status": "active"},
            {"namespace": "new", "role": "writer", "status": "pending"},
        ]
    }
    wired(ScriptedServer(knowledge_list=[page(*rows)], namespace_list_mine=[mine]))
    out = docs(capsys, "stale", "--namespace", "team")[1]
    assert "confirming this needs writer on team;" in out
    assert [ln.split()[3] for ln in _act_lines(out)] == [
        "knowledge:jwt-ns/b.md",
        "knowledge:new/c.md",
    ]

    wired(ScriptedServer(knowledge_list=[page(*rows)], namespace_list_mine=[(500, {})]))
    assert len(_act_lines(docs(capsys, "stale", "--namespace", "team")[1])) == 3

    monkeypatch.setenv("LOOM_API_KEY", token("team", roles=("org_admin",)))
    wired(ScriptedServer(knowledge_list=[page(*rows)], namespace_list_mine=[mine]))
    assert len(_act_lines(docs(capsys, "stale", "--namespace", "team")[1])) == 3


def test_unknown_repo_exits_2(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    unknown = check(
        "nope: not checked: unknown to this server, or you cannot read it",
        repo="nope",
        state="not_checked",
        reason="unknown",
        name="",
        code_namespace="",
    )
    wired(ScriptedServer(knowledge_list=[page(checked=[unknown])]))
    assert docs(capsys, "stale", "--repo", "nope") == (
        2,
        "nope: not checked: unknown to this server, or you cannot read it\n",
        "",
    )


def test_refresh_hint_only_for_writers(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    for role, hinted in (("writer", True), ("admin", True), ("viewer", False), ("", False)):
        wired(
            ScriptedServer(
                knowledge_list=[page(checked=[check()])], code_repos=[{"repos": [trunk_row(role)]}]
            )
        )
        first = docs(capsys, "stale", "--repo", "widgets")[1].splitlines()[0]
        assert first.endswith(" (--refresh checks now)") is hinted, role


def test_refused_refresh_still_lists(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    refused = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "needs writer on widgets"}}
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [trunk_row("viewer")]}],
            code_refresh=[(403, refused)],
            knowledge_list=[page(repo_doc("docs/a.md", mark()), checked=[check()])],
        )
    )
    code, out, err = docs(capsys, "stale", "--repo", "widgets", "--refresh")
    assert code == 0
    assert err == (
        "loom docs stale: could not refresh widgets (needs writer on widgets); listing what "
        "Loom last checked\n"
    )
    assert "1. docs/a.md › Token validation" in out
    (refresh,) = server.sent("code.refresh")
    assert (refresh["namespace"], refresh["wait"]) == ("widgets", True)


def test_unreadable_mark_prints_cannot_check_note(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    unread = mark(
        commit="",
        author="",
        change_readable=False,
        note="The code this section names changed",
        cannot_check_note="Only someone who can read billing can check this; ask a steward who can",
    )
    wired(ScriptedServer(knowledge_list=[page(doc("a.md", unread))]))
    out = docs(capsys, "stale", "--namespace", "team")[1]
    assert out.splitlines()[1:] == [
        "1. [a.md] Token validation",
        "   The code this section names changed",
        "   Only someone who can read billing can check this; ask a steward who can",
    ]


def test_counts_by_trust_class(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    marks = [
        mark("A", trust="possibly_stale"),
        mark("B", trust="code_moved", mark_id="m2"),
        mark("C", trust="code_moved", mark_id="m3"),
        mark("D", trust="back", mark_id="m4"),
    ]
    wired(ScriptedServer(knowledge_list=[page(doc("a.md", *marks))]))
    out = docs(capsys, "stale", "--namespace", "team")[1].splitlines()
    assert out[0] == "1 possibly stale sections · 2 code moved · 1 back to anchored text"
    assert out[1] == "1. [a.md] A"
    assert "3. [a.md] C [code moved]" in out and "4. [a.md] D [code back to anchored text]" in out
    wired(ScriptedServer(knowledge_list=[page(doc("a.md", mark(trust="code_changed_body")))]))
    out = docs(capsys, "stale", "--namespace", "team")[1].splitlines()
    assert out[:2] == ["1 code changed (body)", "1. [a.md] Token validation [code changed (body)]"]


def test_a_possibly_stale_row_is_never_labelled(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row is possibly stale unless labelled, also once the catalogue words that
    class for another command."""
    monkeypatch.setitem(CLI_TEXT, "cli.label.possibly_stale", "[possibly stale]")
    wired(ScriptedServer(knowledge_list=[page(doc("a.md", mark()))]))
    assert docs(capsys, "stale", "--namespace", "team")[1].splitlines()[1] == (
        "1. [a.md] Token validation"
    )


def test_default_repo_is_the_checkouts_origin(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The checkout's origin names the repository listed; the header adds how far the
    local trunk is past the commit checked."""
    commits = checkout(
        tmp_path / "widgets", "git@github.com:acme/widgets.git", {"a": "1", "b": "2", "c": "3"}
    )
    monkeypatch.chdir(tmp_path / "widgets")
    server = wired(
        ScriptedServer(
            code_repos=[{"repos": [trunk_row("viewer")]}],
            knowledge_list=[page(checked=[check(checked_commit=commits[0])])],
        )
    )
    code, out, _ = docs(capsys, "stale")
    assert code == 0
    assert out == "Loom has checked widgets up to a1b2c3d4e5f6, your main is 2 commits ahead\n"
    assert server.sent("code.repos")[0]["repo"] == "git@github.com:acme/widgets.git"
    assert server.sent("knowledge.list")[0]["repo"] == "widgets"

    # A checked commit that is not one is never handed to git, which could read it as an
    # option (`--output` writes a file).
    written = tmp_path / "written"
    wired(
        ScriptedServer(
            code_repos=[{"repos": [trunk_row("viewer")]}],
            knowledge_list=[page(checked=[check(checked_commit=f"--output={written}")])],
        )
    )
    assert docs(capsys, "stale")[1] == "Loom has checked widgets up to a1b2c3d4e5f6\n"
    assert not written.exists()

    # A checkout of a repository this server does not index lists the namespace.
    server = wired(ScriptedServer(code_repos=[{"repos": []}], knowledge_list=[page()]))
    assert docs(capsys, "stale") == (0, "", "")
    assert "repo" not in server.sent("knowledge.list")[0]


def test_server_refusal_exits_2(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    refused = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "no grant", "reason": "denied"}}
    wired(ScriptedServer(knowledge_list=[(403, refused)]))
    assert docs(capsys, "stale", "--namespace", "team") == (
        2,
        "",
        "loom docs stale: no grant (denied)\n",
    )


def test_by_commit_groups(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    other = "b" * 40
    rows = [
        doc("a.md", mark("A"), mark("B", commit=other, author="lee", mark_id="m2")),
        doc("b.md", mark("C", mark_id="m3")),
    ]
    wired(ScriptedServer(knowledge_list=[page(*rows)]))
    out = docs(capsys, "stale", "--namespace", "team", "--by-commit")[1].splitlines()
    heads = [ln for ln in out if not ln.startswith(" ")]
    assert heads == [
        "3 possibly stale sections",
        "a1b2c3d4e5f6 (dana): 2 sections",
        "1. [a.md] A",
        "2. [b.md] C",
        "bbbbbbbbbbbb (lee): 1 sections",
        "3. [a.md] B",
    ]


def test_listing_saved_for_row(
    wired: Wire, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rows = [doc("a.md", mark("A")), repo_doc("docs/b.md", mark("B", mark_id="m2"))]
    wired(ScriptedServer(knowledge_list=[page(*rows)]))
    assert docs(capsys, "stale", "--namespace", "team")[0] == 0
    saved = tmp_path / "docs-stale.json"
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    listing = json.loads(saved.read_text())
    assert (listing["server"], listing["org"]) == (BASE_URL, "acme")
    assert listing["rows"] == [
        {
            "n": 1,
            "namespace": "team",
            "source_uri": "a.md",
            "location": "[a.md] A",
            "section": "A",
            "cause": "code",
            "trust": "possibly_stale",
            "mark_id": "m1",
            "seen_commit": COMMIT,
            "changed_at": "2026-12-01T10:00:00Z",
        },
        {
            "n": 2,
            "namespace": "widgets",
            "source_uri": "repo-doc:r1:docs/b.md",
            "location": "docs/b.md › B",
            "section": "B",
            "cause": "code",
            "trust": "possibly_stale",
            "mark_id": "m2",
            "seen_commit": COMMIT,
            "changed_at": "2026-12-01T10:00:00Z",
        },
    ]
    # A listing of nothing replaces it: no row of an older listing is confirmed.
    wired(ScriptedServer(knowledge_list=[page()]))
    docs(capsys, "stale", "--namespace", "team")
    assert json.loads(saved.read_text())["rows"] == []
    # A listing printed as JSON is not numbered: it removes the saved one.
    wired(ScriptedServer(knowledge_list=[page(*rows), page(*rows)]))
    docs(capsys, "stale", "--namespace", "team")
    assert docs(capsys, "stale", "--namespace", "team", "--json")[0] == 0
    assert not saved.exists()


def test_ignored_stale_exits_2(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    older = {"rows": [], "next_cursor": None, "ignored_args": ["stale", "order", "repo"]}
    wired(ScriptedServer(knowledge_list=[older]))
    assert docs(capsys, "stale", "--repo", "widgets") == (
        2,
        "",
        "this server does not support repo, stale; nothing was listed\n",
    )


def test_order_422_exits_2(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    error = {"loc": ["body", "order"], "msg": "Input should be 'ingested' or 'recent'"}
    refused = {
        "detail": {
            "code": "VALIDATION_FAILED",
            "message": "Input validation failed",
            "errors": [error],
        }
    }
    wired(ScriptedServer(knowledge_list=[(422, refused)]))
    assert docs(capsys, "stale", "--namespace", "team") == (
        2,
        "",
        "this server does not support order; nothing was listed\n",
    )


def test_documents_off_prints_line_not_empty_list(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    off = check(
        "widgets: repository documents are off, so its Markdown files are not checked "
        "(loom docs enable --repo widgets)",
        documents_off=True,
    )
    wired(ScriptedServer(knowledge_list=[page(checked=[off])]))
    assert docs(capsys, "stale", "--repo", "widgets") == (0, off["note"] + "\n", "")


def test_header_from_checked_notes_and_pages_up_to_the_limit(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    first = page(doc("a.md", mark()), checked=[check()], next_cursor="c1")
    second = page(doc("b.md", mark()), checked=[check(), check("billing: checks fail", repo="r2")])
    server = wired(ScriptedServer(knowledge_list=[first, second]))
    out = docs(capsys, "stale", "--namespace", "team", "--limit", "2")[1].splitlines()
    assert out[:3] == [
        "Loom has checked widgets up to a1b2c3d4e5f6",
        "billing: checks fail",
        "2 possibly stale sections",
    ]
    assert [(b["limit"], b.get("cursor")) for b in server.sent("knowledge.list")] == [
        (2, None),
        (1, "c1"),
    ]


def test_mine_lists_only_yours_and_says_why_it_is_empty(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    note = "Nothing in team is yours to act on"
    server = wired(ScriptedServer(knowledge_list=[page(mine_note=note)]))
    assert docs(capsys, "stale", "--namespace", "team", "--mine") == (0, note + "\n", "")
    assert server.sent("knowledge.list")[0]["mine"] is True


def test_repo_and_namespace_together_is_a_usage_error(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer())
    assert docs(capsys, "stale", "--repo", "widgets", "--namespace", "team") == (
        2,
        "",
        "loom docs stale: name --repo or --namespace, not both\n",
    )
    assert server.bodies == {}


def test_json_prints_the_rows_and_check_states(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no confirm line to word, the caller's roles are not read."""
    rows = [doc("a.md", mark())]
    server = wired(ScriptedServer(knowledge_list=[page(*rows, checked=[check()])]))
    code, out, _ = docs(capsys, "stale", "--namespace", "team", "--json")
    assert (code, json.loads(out)) == (0, {"rows": rows, "checked": [check()], "mine_note": ""})
    assert server.sent("namespace.list_mine") == []
