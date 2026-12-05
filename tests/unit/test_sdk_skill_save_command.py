"""`loom skill save`, and the draft flags of `list` and `show`, against the handlers.

Without `--apply` the command only reads. With it, the `expected_revision` sent is the
one given on the command line, 0 when none is. These tests fail when a run without
`--apply` saves, when `--apply` fills `expected_revision` from a read, when a conflict or
a refusal exits 0, or when the text of a draft is printed without the line that says it
was not reviewed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_skill

from server.identity.api.models_skills import (
    SkillCheckInput,
    SkillGetInput,
    SkillListInput,
    SkillSaveInput,
)
from server.identity.app.skill_save import handle_skill_save
from server.identity.app.skills import handle_skill_check, handle_skill_get, handle_skill_list
from server.identity.domain import skill_drafts
from tests.unit import skill_store
from tests.unit.principals import acting_as, principal
from tests.unit.skill_store import Skills

HANDLERS = {
    "skill.check": (SkillCheckInput, handle_skill_check),
    "skill.list": (SkillListInput, handle_skill_list),
    "skill.get": (SkillGetInput, handle_skill_get),
    "skill.save": (SkillSaveInput, handle_skill_save),
}
ALICE = principal(
    "writer", org="dev", namespaces=("team",), subject="alice@example.com", service_account=False
)
SKILL_MD = "---\nname: deploy-notes\ndescription: How this team deploys.\n---\n\n{body}\n"


class _Server:
    """A deployment that serves the skill ops to a writer of the namespace `team`."""

    def __init__(self, store: Skills) -> None:
        self.store = store
        self.serves = set(HANDLERS)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op = request.url.path.removeprefix("/v1/")
        if op == "ops.capabilities":
            ops = [{"name": n, "required_role": "VIEWER"} for n in sorted(self.serves)]
            return httpx.Response(
                200, json={"build_commit": "abc1234", "schema_version": "1", "ops": ops}
            )
        self.calls.append((op, body))
        model, handler = HANDLERS[op]
        with acting_as(ALICE):
            answer = await handler(model(**body))
        return httpx.Response(200, content=answer.model_dump_json())

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    wire = _Server(skill_store.install(monkeypatch))
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-pipeline-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wire)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return wire


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    root = tmp_path / "deploy-notes"
    root.mkdir()
    (root / "SKILL.md").write_text(SKILL_MD.format(body="Roll back with the last tag."))
    (root / "reference.md").write_text("# Reference\n")
    return root


def _save(folder: Path, *flags: str) -> int:
    return cli.main(["skill", "save", str(folder), "--namespace", "team", *flags])


def test_without_apply_a_new_skill_is_checked_and_nothing_is_saved(
    server: _Server, folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _save(folder) == 0
    out = capsys.readouterr().out
    assert "ok: the package rules pass" in out
    assert "next revision: 1 (a new skill)\nreplaces: nothing\n" in out
    assert out.endswith(
        f"nothing was saved. To save this folder as a draft:\n"
        f"  loom skill save {folder} --namespace team --apply\n"
    )
    assert server.ops() == ["skill.check", "skill.list"]
    assert server.store.rows == []


def test_without_apply_the_revision_a_save_would_replace_is_named(
    server: _Server, folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _save(folder, "--apply") == 0
    (folder / "SKILL.md").write_text(SKILL_MD.format(body="A second cut."))
    server.calls.clear()
    capsys.readouterr()
    assert _save(folder) == 0
    out = capsys.readouterr().out
    saved_at = server.store.rows[0]["at"].isoformat()
    assert "next revision: 2\n" in out
    assert f"replaces: revision 1 (draft), saved by human:alice@example.com at {saved_at}\n" in out
    assert out.endswith("--namespace team --apply --expected-revision 1\n")
    # Reads only, each under the namespace named.
    assert server.ops() == ["skill.check", "skill.list", "skill.get"]
    assert {sent["namespace"] for _, sent in server.calls} == {"team"}
    assert len(server.store.rows) == 1


def test_the_plan_finds_the_skill_among_every_skill_a_namespace_may_hold(
    server: _Server, folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The listing keeps each skill whose name or description holds the name, so the
    skill itself can be the last of them."""
    for i in range(skill_drafts.SKILLS_MAX - 1):
        row = {"org": "dev", "namespace": "team", "description": "Read before deploy-notes."}
        server.store.add(f"a-{i:03}", 1, "save", 1, "a" * 64, **row)
    assert _save(folder, "--apply") == 0
    capsys.readouterr()
    assert _save(folder) == 0
    out = capsys.readouterr().out
    assert "next revision: 2\n" in out
    assert out.endswith("--namespace team --apply --expected-revision 1\n")


def test_apply_sends_zero_when_no_revision_is_given_and_prints_the_conflict(
    server: _Server, folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _save(folder, "--apply") == 0
    first = capsys.readouterr().out
    sha = server.store.rows[0]["content_sha256"]
    assert first == f"saved team/deploy-notes revision 1 as a draft (content_sha256 {sha})\n"
    (folder / "SKILL.md").write_text(SKILL_MD.format(body="A second cut."))
    server.calls.clear()
    # The skill holds revision 1. No read fills the number in: the save conflicts.
    assert _save(folder, "--apply") == 1
    out = capsys.readouterr().out
    assert out == (
        f"conflict: team/deploy-notes is at revision 1 (content_sha256 {sha}), and this "
        "save was made from revision 0. Nothing was saved.\n"
    )
    ((op, sent),) = server.calls
    assert (op, sent["expected_revision"]) == ("skill.save", 0)
    assert len(server.store.rows) == 1


def test_apply_sends_the_revision_the_note_and_the_source_given(
    server: _Server, folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _save(folder, "--apply") == 0
    (folder / "SKILL.md").write_text(SKILL_MD.format(body="A second cut."))
    server.calls.clear()
    capsys.readouterr()
    flags = ["--apply", "--expected-revision", "1", "--note", "second cut"]
    flags += ["--source-repo", "https://example.test/team/skills", "--source-commit", "c0ffee"]
    assert _save(folder, *flags, "--json") == 0
    answer = json.loads(capsys.readouterr().out)
    assert (answer["written"], answer["revision"], answer["revision_state"]) == (True, 2, "draft")
    ((_, sent),) = server.calls
    assert (sent["expected_revision"], sent["note"]) == (1, "second cut")
    assert sent["source"] == {"repo": "https://example.test/team/skills", "commit": "c0ffee"}
    assert [f["path"] for f in sent["files"]] == ["SKILL.md", "reference.md"]
    assert server.store.rows[-1]["note"] == "second cut"


def test_apply_of_the_latest_revisions_files_says_unchanged_and_exits_0(
    server: _Server, folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _save(folder, "--apply") == 0
    capsys.readouterr()
    assert _save(folder, "--apply") == 0
    assert capsys.readouterr().out == (
        "unchanged: revision 1 of team/deploy-notes already holds these files. Nothing was saved.\n"
    )
    assert len(server.store.rows) == 1


@pytest.mark.parametrize("flags", [(), ("--apply",)], ids=["plan", "apply"])
def test_a_refused_folder_exits_1_and_saves_nothing(
    server: _Server, folder: Path, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    (folder / "run.sh").write_text("echo hi\n")
    assert _save(folder, *flags) == 1
    out = capsys.readouterr().out
    assert "file_type" in out and "refused: 1 rules broken" in out
    assert "next revision" not in out
    assert server.ops() == (["skill.save"] if flags else ["skill.check"])
    assert server.store.rows == []


def test_a_folder_that_cannot_be_read_exits_2_and_sends_nothing(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _save(tmp_path / "no-such-folder", "--apply") == 2
    assert "nothing was sent" in capsys.readouterr().err
    assert server.calls == []


@pytest.mark.parametrize(
    ("flags", "missing"),
    [(("--apply",), "skill.save"), ((), "skill.check"), ((), "skill.list")],
)
def test_a_server_without_an_op_the_action_needs_exits_2(
    server: _Server,
    folder: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    missing: str,
) -> None:
    server.serves.discard(missing)
    assert _save(folder, *flags) == 2
    assert f"loom skill save: this server does not serve {missing}" in capsys.readouterr().err
    assert server.store.rows == []


def test_save_needs_a_namespace(server: _Server, folder: Path) -> None:
    with pytest.raises(SystemExit) as refused:
        cli.main(["skill", "save", str(folder)])
    assert refused.value.code == 2 and server.calls == []


def test_list_sends_the_state_and_the_draft_filter_and_marks_a_team_row(
    server: _Server, folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _save(folder, "--apply") == 0
    server.calls.clear()
    capsys.readouterr()
    argv = ["skill", "list", "--namespace", "team", "--kind", "team"]
    assert cli.main([*argv, "--state", "all", "--open-drafts"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split()[:2] == ["team", "team/deploy-notes"]
    assert lines[0].endswith("How this team deploys.  [unpublished, draft revision 1]")
    assert lines[1:] == ["1 skills"]
    ((_, sent),) = server.calls
    assert (sent["state"], sent["open_draft_only"]) == ("all", True)
    # Neither flag given: neither field sent, so the op's defaults decide.
    server.calls.clear()
    assert cli.main(argv) == 0
    assert capsys.readouterr().out == "0 skills\n"
    assert not {"state", "open_draft_only"} & set(server.calls[0][1])


def test_show_of_a_draft_says_the_text_was_not_reviewed_before_it_prints_it(
    server: _Server, folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _save(folder, "--apply", "--note", "first cut") == 0
    server.calls.clear()
    capsys.readouterr()
    assert cli.main(["skill", "show", "team/deploy-notes", "--revision", "1", "--history"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Revision 1 is a draft: not reviewed.")
    assert out.index(cli_skill._UNSERVED) < out.index("Roll back with the last tag.")
    assert "\nfiles:\n  reference.md  12 bytes" in out
    saved_at = server.store.rows[0]["at"].isoformat()
    assert out.endswith(
        f"history:\n  {saved_at}  save     revision 1  human:alice@example.com  first cut\n"
    )
    ((_, sent),) = server.calls
    assert (sent["revision"], sent["history"]) == (1, True)
    # With no revision named and nothing published, the state and the open draft.
    assert cli.main(["skill", "show", "team/deploy-notes"]) == 0
    assert capsys.readouterr().out == (
        "unpublished: no revision is published.\n"
        "Revision 1 is an open draft: --revision shows it.\n"
    )
    assert not {"revision", "history"} & set(server.calls[-1][1])
