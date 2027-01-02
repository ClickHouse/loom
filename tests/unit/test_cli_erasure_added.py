"""`loom erasure speaker preview --add-rows`: the identifier search's file sent as pages,
20 a call, the first with the preview and the rest to its record; every page of the
added rows listed and printed with its label's words and the lines that name the person;
`--skip-document` leaving an added row out by NS/KEY, and a document the preview lists
too out of its selection; the search printed after the preview; a server a release
behind, which previews afresh without the rows, refused; and `erase` naming the
follow-up of a repository document whose text it kept.

A defect these fail on: a page past the 20 a call takes sent anyway, an added row's
listing cut at its first page, a hash from a call before the last that added pages, a
later call's `degraded` note dropped, a saved preview's note of rows a grant left out
dropped by `--from-preview`, an added memory's token sent as a document, a document the
preview lists that the search also found left in its selection, or its token refused
once the search no longer adds it, an org-wide preview's selection naming a namespace no
answer showed it searches, or keeping a document its answer covers that a token leaves
out, a leave-out of a row a later preview no longer adds
kept in the saved request, a leave-out typed for a row the preview lists under another
namespace dropped unsaid, a fresh preview from an older server taken as one with the
rows added, a kept head's line printed without how it writes the person, an erased
synced row printed without the source that holds it upstream, or a kept repository
document's follow-up lost with the deleted preview file."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom import cli, cli_erasure, cli_erasure_saga
from loom.erasure import search_commands, speaker_request_from_preview

from tests.unit.test_cli_erasure import _answer, _block, _doc, _Wire

MEMORY = "8f0c1d2e-3a4b-4c5d-8e6f-7a8b9c0d1e2f"


def _rows_file(tmp_path: Path, n_docs: int = 2) -> Path:
    lines = [{"namespace": "eng", "source_uri": f"drive://d/{i}"} for i in range(n_docs)]
    path = tmp_path / "rows.json"
    path.write_text(
        json.dumps({"lines": lines}, indent=2) + json.dumps({"entries": [{"memory_id": MEMORY}]})
    )
    return path


def _row(key: str, **kw: Any) -> dict[str, Any]:
    return {
        "namespace": "eng",
        "key": key,
        "kind": "document",
        "label": "erased_whole",
        "words": "erased whole, every author's text",
        "lines": [{"line": 2, "text": "owner: ana@acme.com", "kind": "identifier"}],
        "lines_gone": 0,
        "gone_line": "",
        **kw,
    }


def _args(tmp_path: Path, *argv: str) -> Any:
    return cli.build_parser().parse_args(["erasure", "speaker", "preview", *argv])


def test_a_token_leaves_out_the_added_row_and_the_document_it_names(tmp_path: Path) -> None:
    found = [("eng", "drive://d/0"), ("eng", "drive://d/1"), ("ops", "wiki://ops/a")]
    rows = tmp_path / "rows.json"
    rows.write_text(
        json.dumps({"lines": [{"namespace": ns, "source_uri": uri} for ns, uri in found]})
        + json.dumps({"entries": [{"memory_id": MEMORY}]})
    )
    skips = ["eng/drive://d/1", "ops/wiki://ops/a", f"eng/{MEMORY}", "eng/zoom://1/rest"]
    argv = ["--namespace", "eng", "--email", "ana@acme.com", "--add-rows", str(rows)]
    args = _args(tmp_path, *argv, *(a for t in skips for a in ("--skip-document", t)))
    body = cli_erasure.build_request(args)
    assert body["added_rows"] == [
        {"namespace": "eng", "documents": ["drive://d/0", "drive://d/1"]},
        {"namespace": "ops", "documents": ["wiki://ops/a"]},
        {"memories": [MEMORY]},
    ]
    assert body["added_left_out"] == ["eng/drive://d/1", "ops/wiki://ops/a", f"eng/{MEMORY}"]
    # An added document of a namespace the preview searches may be one it lists too, as
    # covered by its selection; the selection names no other namespace, and a memory id
    # names no document.
    assert body["selection"] == {"eng": {"drive://d/1": [], "zoom://1/rest": []}}


def test_a_listed_document_the_search_also_found_is_left_out_of_both_lists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests.unit.test_cli_curator import _wired

    listed, unmatched = "drive://d/0", "drive://d/1"
    # The preview lists both documents, the selection leaving each out; the first is also
    # added, as covered by the selection, and the second's text no longer names the
    # person on a line, so it is not added again.
    skipped = [_doc(uri, selected_names=[]) for uri in (listed, unmatched)]
    answer = {**_answer(_block(documents=skipped)), "preview_id": "p-1"}
    answer["added_rows"] = [_row(listed, label="covered_by_selection")]
    answer["added_unrecorded"] = [
        {"namespace": "eng", "key": unmatched, "reason": "no_match", "words": "w"}
    ]
    wire = _wired(monkeypatch, tmp_path, _Wire((200, answer)))
    save = tmp_path / "ana.json"
    skips = ["--skip-document", f"eng/{listed}", "--skip-document", f"eng/{unmatched}"]
    argv = ["erasure", "speaker", "preview", "--namespace", "eng", "--email", "ana@acme.com"]
    rows = _rows_file(tmp_path)
    assert cli.main([*argv, "--add-rows", str(rows), *skips, "--save", str(save)]) == 0
    sent = wire.calls[0][1]
    assert sent["selection"] == {"eng": {listed: [], unmatched: []}}
    saved = json.loads(save.read_text())["request"]
    assert saved["selection"] == {"eng": {listed: [], unmatched: []}}
    assert saved["added_left_out"] == [f"eng/{listed}"]


def test_an_org_wide_preview_names_only_namespaces_it_answered_in_its_selection(
    tmp_path: Path,
) -> None:
    """Under ["*"] a selection naming a namespace the preview does not search is refused,
    and only an answer shows which it searches: before one, an added document's token is
    a leave-out of its added row alone; with a saved answer, a document of a namespace it
    answered is left out of the selection too."""
    rows = tmp_path / "rows.json"
    found = [("eng", "drive://d/0"), ("wiki", "notes/a.md")]
    rows.write_text(json.dumps({"lines": [{"namespace": ns, "source_uri": u} for ns, u in found]}))
    tokens = [f"{ns}/{uri}" for ns, uri in found]
    skips = [a for t in tokens for a in ("--skip-document", t)]
    argv = ["--all-namespaces", "--email", "ana@acme.com", "--add-rows", str(rows), *skips]
    body = cli_erasure.build_request(_args(tmp_path, *argv))
    assert (body["selection"], body["added_left_out"]) == ({}, tokens)
    saved = tmp_path / "ana.json"
    request = {"namespaces": ["*"], "identifiers": {"emails": ["ana@acme.com"]}}
    saved.write_text(
        json.dumps({"v": cli_erasure.SAVE_VERSION, "request": request, "answer": _answer(_block())})
    )
    argv = ["--from-preview", str(saved), "--add-rows", str(rows), *skips]
    body = cli_erasure.build_request(_args(tmp_path, *argv))
    assert (body["selection"], body["added_left_out"]) == ({"eng": {"drive://d/0": []}}, tokens)


def test_an_org_wide_preview_runs_again_to_leave_out_a_document_it_covers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests.unit.test_cli_curator import _wired

    covered = "drive://d/0"
    first = {**_answer(_block(documents=[_doc(covered)])), "preview_id": "p-1"}
    first["added_rows"] = [_row(covered, label="covered_by_selection")]
    again = {**_answer(_block(documents=[_doc(covered, selected_names=[])])), "preview_id": "p-2"}
    again["added_rows"] = first["added_rows"]
    wire = _wired(monkeypatch, tmp_path, _Wire((200, first), (200, again)))
    save = tmp_path / "ana.json"
    argv = ["erasure", "speaker", "preview", "--all-namespaces", "--email", "ana@acme.com"]
    rows = _rows_file(tmp_path, n_docs=1)
    skip = ["--skip-document", f"eng/{covered}"]
    assert cli.main([*argv, "--add-rows", str(rows), *skip, "--save", str(save)]) == 0
    (_, sent), (_, sent_again) = wire.calls
    assert not sent.get("selection")
    assert sent_again["selection"] == {"eng": {covered: []}}
    saved = json.loads(save.read_text())
    assert saved["answer"]["preview_id"] == "p-2"
    assert saved["request"]["selection"] == {"eng": {covered: []}}
    assert saved["request"]["added_left_out"] == [f"eng/{covered}"]


def test_pages_go_20_a_call_and_every_listed_page_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.unit.test_cli_curator import _wired

    monkeypatch.setattr(cli_erasure, "MAX_ADDED_PAGES", 1)
    first = _answer(_block(documents=[_doc("zoom://1/rest")]), preview_id="p-1")
    first["search_forms"] = ["ana@acme.com"]
    first["added_rows"] = [_row("drive://d/0")]
    second = {**_answer(), "preview_id": "p-1", "added_rows": [_row("drive://d/0")]}
    second["added_next"] = {"op": cli_erasure.OP, "arguments": {"added_cursor": "c2"}}
    second["preview_sha256"] = "f" * 64
    # A call that only lists a page answers no hash: the adding call's covers every row.
    third = {**_answer(), "preview_id": "p-1", "added_rows": [_row(MEMORY, kind="memory")]}
    third["preview_sha256"] = ""
    third["added_rows_total"] = 2
    # Each call's notes reach the person, a note two calls give printed once.
    unchecked = "erasure: added_rows_unchecked (a grant could not be read)"
    second["degraded"] = [unchecked]
    third["degraded"] = [unchecked, "knowledge: copies_unverified"]
    wire = _wired(monkeypatch, tmp_path, _Wire((200, first), (200, second), (200, third)))
    rows = _rows_file(tmp_path, n_docs=1)
    save = tmp_path / "ana.json"
    code = cli.main(
        [
            "erasure",
            "speaker",
            "preview",
            "--namespace",
            "eng",
            "--email",
            "ana@acme.com",
            "--add-rows",
            str(rows),
            "--save",
            str(save),
        ]
    )
    out, err = capsys.readouterr()
    assert code == 0
    assert err.splitlines() == [f"degraded: {unchecked}", "degraded: knowledge: copies_unverified"]
    sent = [body for _op, body in wire.calls]
    assert sent[0]["added_rows"] == [{"namespace": "eng", "documents": ["drive://d/0"]}]
    assert (sent[1]["preview_id"], sent[1]["added_rows"]) == ("p-1", [{"memories": [MEMORY]}])
    assert (sent[2]["preview_id"], sent[2]["added_cursor"]) == ("p-1", "c2")
    saved = json.loads(save.read_text())["answer"]
    assert [r["key"] for r in saved["added_rows"]] == ["drive://d/0", MEMORY]
    assert saved["preview_sha256"] == "f" * 64
    assert "Rows added from the identifier search (2; leave one out" in out
    assert "    line 2: owner: ana@acme.com" in out
    assert f"eng/{MEMORY}" in out
    head = "Search for rows this preview cannot find:\n"
    assert head + search_commands(["ana@acme.com"]) in out + "\n"


def _preview_with_rows(tmp_path: Path, save: Path) -> int:
    return cli.main(
        [
            "erasure",
            "speaker",
            "preview",
            "--namespace",
            "eng",
            "--email",
            "ana@acme.com",
            "--add-rows",
            str(_rows_file(tmp_path, n_docs=1)),
            "--save",
            str(save),
        ]
    )


def test_preview_again_drops_the_leave_out_of_a_row_it_no_longer_adds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests.unit.test_cli_curator import _wired

    gone, kept = "drive://d/0", "drive://d/1"
    first = {**_answer(_block()), "preview_id": "p-1", "added_rows": [_row(gone), _row(kept)]}
    # By the next preview the row no longer names the person: it is not added again, and
    # a request that left it out would be refused as naming a row the preview did not add.
    unrecorded = {"namespace": "eng", "key": gone, "reason": "no_match", "words": "w"}
    again = {**first, "preview_id": "p-2", "added_rows": [_row(kept)]}
    again["added_unrecorded"] = [unrecorded]
    _wired(monkeypatch, tmp_path, _Wire((200, first), (200, again)))
    save = tmp_path / "ana.json"
    argv = ["erasure", "speaker", "preview", "--namespace", "eng", "--email", "ana@acme.com"]
    skips = ["--skip-document", f"eng/{gone}", "--skip-document", f"eng/{kept}"]
    rows = _rows_file(tmp_path)
    assert cli.main([*argv, "--add-rows", str(rows), *skips, "--save", str(save)]) == 0
    saved = json.loads(save.read_text())["request"]
    assert saved["added_left_out"] == [f"eng/{gone}", f"eng/{kept}"]
    argv = ["erasure", "speaker", "preview", "--from-preview", str(save), "--save", str(save)]
    assert cli.main(argv) == 0
    assert json.loads(save.read_text())["request"]["added_left_out"] == [f"eng/{kept}"]


def test_preview_again_repeats_the_note_of_rows_a_grant_left_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.unit.test_cli_curator import _wired

    # The saved list left out a row behind a grant that could not be read: no page carries
    # it, so the new answer repeats the note, and a note of the old search is not repeated.
    unchecked = "erasure: added_rows_unchecked (a grant could not be read)"
    first = {**_answer(_block()), "preview_id": "p-1", "added_rows": [_row("drive://d/0")]}
    first["added_rows_total"] = 2
    first["degraded"] = [unchecked, "knowledge: copies_unverified"]
    again = {**_answer(_block()), "preview_id": "p-2", "added_rows": [_row("drive://d/0")]}
    wire = _wired(monkeypatch, tmp_path, _Wire((200, first), (200, again)))
    save = tmp_path / "ana.json"
    assert _preview_with_rows(tmp_path, save) == 0
    capsys.readouterr()
    argv = ["erasure", "speaker", "preview", "--from-preview", str(save), "--save", str(save)]
    assert cli.main(argv) == 0
    assert wire.calls[-1][1]["added_rows"] == [{"namespace": "eng", "documents": ["drive://d/0"]}]
    assert capsys.readouterr().err.splitlines() == [f"degraded: {unchecked}"]
    assert json.loads(save.read_text())["answer"]["degraded"] == [unchecked]


def test_a_typed_leave_out_of_no_added_row_is_refused_with_nothing_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.unit.test_cli_curator import _wired

    # The memory.list answer names no namespace: the server lists the memory under the one
    # that holds it, not the one the token gave.
    first = {**_answer(_block()), "preview_id": "p-1"}
    first["added_rows"] = [_row("drive://d/0"), _row(MEMORY, kind="memory", namespace="ops")]
    _wired(monkeypatch, tmp_path, _Wire((200, first)))
    save = tmp_path / "ana.json"
    argv = ["erasure", "speaker", "preview", "--namespace", "eng", "--email", "ana@acme.com"]
    rows = _rows_file(tmp_path, n_docs=1)
    skips = ["--skip-document", "eng/drive://d/0", "--skip-document", f"eng/{MEMORY}"]
    assert cli.main([*argv, "--add-rows", str(rows), *skips, "--save", str(save)]) == 2
    err = capsys.readouterr().err
    assert (
        f"--skip-document eng/{MEMORY} names no row this preview added; it added ops/{MEMORY}"
        in err
    )
    assert "eng/drive://d/0" not in err
    assert not save.exists()


def test_a_server_that_ignores_the_added_rows_is_refused_with_nothing_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.unit.test_cli_curator import _wired

    fresh = _answer(_block(documents=[_doc("zoom://1/rest")]))
    fresh["ignored_args"] = ["added_rows"]
    _wired(monkeypatch, tmp_path, _Wire((200, fresh)))
    save = tmp_path / "ana.json"
    assert _preview_with_rows(tmp_path, save) == 1
    err = capsys.readouterr().err
    assert "not applied by this server: added_rows" in err
    assert not save.exists()


def test_a_continuation_an_older_server_answers_afresh_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.unit.test_cli_curator import _wired

    monkeypatch.setattr(cli_erasure, "MAX_ADDED_PAGES", 1)
    first = {**_answer(_block()), "preview_id": "p-1", "added_rows": [_row("drive://d/0")]}
    fresh = {**_answer(_block()), "ignored_args": ["preview_id", "added_rows"]}
    _wired(monkeypatch, tmp_path, _Wire((200, first), (200, fresh)))
    save = tmp_path / "ana.json"
    assert _preview_with_rows(tmp_path, save) == 1
    assert "not applied by this server: preview_id, added_rows" in capsys.readouterr().err
    assert not save.exists()


def test_a_kept_heads_line_says_how_it_writes_the_person() -> None:
    answer = {
        **_answer(_block()),
        "added_rows": [
            _row("repo-doc:r1:A.md", label="head_kept", repo_file=True),
            _row(
                "drive://d/0",
                lines=[{"line": 4, "text": "Ana Ruiz wrote", "kind": "display_name"}],
            ),
        ],
        "added_rows_total": 2,
    }
    lines = cli_erasure._added_lines(answer, 50)
    assert "    line 2 (identifier): owner: ana@acme.com" in lines
    assert "    line 4: Ana Ruiz wrote" in lines


def test_a_row_whose_lines_are_gone_prints_the_line_the_server_words() -> None:
    gone = "no line that matched is still in its current text"
    answer = {
        **_answer(_block()),
        "added_rows": [_row("drive://d/0", lines=[], lines_gone=1, gone_line=gone)],
        "added_rows_total": 1,
    }
    assert cli_erasure._added_lines(answer, 50)[-1] == f"    {gone}"


def test_the_request_carries_every_leave_out_and_none_when_there_is_none() -> None:
    answer = {**_answer(_block()), "preview_id": "p-1", "added_left_out": ["eng/a"]}
    saved = {
        "request": {"identifiers": {"emails": ["ana@acme.com"]}, "added_left_out": ["eng/b"]},
        "answer": answer,
    }
    body = speaker_request_from_preview(saved, requester="ops@acme.com", added_left_out=["e/c"])
    assert json.loads(body["scope_value"])["added_left_out"] == ["eng/a", "eng/b", "e/c"]
    saved = {"request": {"identifiers": {"emails": ["ana@acme.com"]}}, "answer": _answer(_block())}
    body = speaker_request_from_preview(saved, requester="ops@acme.com")
    assert "added_left_out" not in json.loads(body["scope_value"])


def test_a_kept_repository_head_is_named_with_its_follow_up() -> None:
    saved = {
        "request": {"added_left_out": ["eng/repo-doc:r1:B.md"]},
        "answer": {
            "added_rows": [
                {"namespace": "eng", "key": "repo-doc:r1:B.md", "label": "head_kept"},
                {"namespace": "eng", "key": "drive://d/0", "label": "erased_whole"},
            ]
        },
    }
    assert not cli_erasure_saga._keeps_a_head(saved)
    saved["answer"]["added_rows"].append(
        {"namespace": "eng", "key": "repo-doc:r1:A.md", "label": "head_kept"}
    )
    assert cli_erasure_saga._keeps_a_head(saved)


def test_the_receipt_lists_the_added_rows_and_their_namespaces() -> None:
    status = {
        "added_rows_total": 2,
        "added_erased": {"document": 1, "memory": 0},
        "added_rows": [
            {
                "namespace": "eng",
                "key": "drive://d/0",
                "outcome": "erased",
                "words": "erased with every version",
                "source": "drive",
            },
            {
                "namespace": "ops",
                "key": "repo-doc:r1:A.md",
                "outcome": "head_kept",
                "words": "current text kept, versions below it purged",
                "follow_up": "F",
            },
        ],
        "added_namespaces": ["ops"],
        "added_namespaces_label": "reached only for the rows added here",
    }
    lines = cli_erasure_saga._added_lines(status)
    assert lines[0].startswith("Rows added from the identifier search: 2")
    # The server's words for each outcome, as the dashboard shows them.
    assert lines[1] == "  erased with every version · eng/drive://d/0 · held upstream by drive"
    assert lines[2].startswith("  current text kept, versions below it purged · ops/")
    assert lines[3] == "    F"
    assert lines[-1] == (
        "Namespaces reached for added rows: ops (reached only for the rows added here)"
    )
    assert cli_erasure_saga._added_lines({}) == []
    # Rows the reader reads past the receipt's list are counted.
    lines = cli_erasure_saga._added_lines({**status, "added_rows_total": 1502})
    assert lines[4] == "  1,500 more not listed: a receipt lists 500 at most, only rows you read"
    # Counts the receipt withholds leave its rows listed, uncounted.
    lines = cli_erasure_saga._added_lines(
        {**status, "added_rows_total": None, "added_erased": None}
    )
    assert lines[0] == "Rows added from the identifier search: not counted"
    assert lines[1:4] == cli_erasure_saga._added_lines(status)[1:4]
    assert not any("more not listed" in line for line in lines)
