"""`loom skill list` and `loom skill show`, run against the registered handlers.

The commands print what `skill.list` and `skill.get` answer. These tests fail when
`--json` prints anything but the op's answer, when `show` prints the text before the
notice or leaves out what the notice says of the namespace token, when a missing skill
exits 0, or when a character of an answer reaches the terminal as a control sequence.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_skill

from server.core.paths import AGENT_GUIDE_DIR, SERVED_SKILLS_DIR
from server.identity.api.models_skills import SkillGetInput, SkillListInput
from server.identity.app.skills import handle_skill_get, handle_skill_list
from server.identity.domain.skill_format import NAMESPACE_TOKEN, content_sha256
from tests.unit import skill_store
from tests.unit.principals import acting_as, principal

HANDLERS = {
    "skill.list": (SkillListInput, handle_skill_list),
    "skill.get": (SkillGetInput, handle_skill_get),
}
GUIDE = (AGENT_GUIDE_DIR / "SKILL.md").read_text(encoding="utf-8")
GUIDE_REFERENCE = (AGENT_GUIDE_DIR / "reference.md").read_text(encoding="utf-8")


class _Server:
    """A deployment that serves `ops.capabilities` and the registered catalog ops."""

    def __init__(self) -> None:
        self.serves = True
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # An answer to give in place of the handler's, by op.
        self.answers: dict[str, dict[str, Any]] = {}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op = request.url.path.removeprefix("/v1/")
        if op == "ops.capabilities":
            ops = [{"name": n, "required_role": "VIEWER"} for n in HANDLERS] if self.serves else []
            return httpx.Response(
                200, json={"build_commit": "abc1234", "schema_version": "1", "ops": ops}
            )
        self.calls.append((op, body))
        if op in self.answers:
            return httpx.Response(200, json=self.answers[op])
        model, handler = HANDLERS[op]
        return httpx.Response(200, json=(await handler(model(**body))).model_dump())


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    wire = _Server()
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


def _answer(op: str, **fields: Any) -> dict[str, Any]:
    model, handler = HANDLERS[op]
    return asyncio.run(handler(model(org="dev", namespace="team", **fields))).model_dump()


# ---------------------------------------------------------------- list


def test_list_json_prints_the_ops_answer(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "list", "--namespace", "team", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == _answer("skill.list")
    ((op, sent),) = server.calls
    assert (op, sent["org"], sent["namespace"]) == ("skill.list", "dev", "team")
    # A flag that is not given is not sent, so the op's defaults decide.
    assert not {"kind", "query", "limit", "cursor", "count_only"} & set(sent)


def test_list_sends_the_kind_and_the_query(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["skill", "list", "--kind", "builtin", "--query", "GREP", "--json"]
    assert cli.main(argv) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == _answer("skill.list", kind="builtin", query="GREP")
    assert [s["name"] for s in printed["skills"]] == ["loom-code"]
    ((_, sent),) = server.calls
    assert (sent["kind"], sent["query"], sent["namespace"]) == ("builtin", "GREP", "local")


def test_list_prints_one_line_a_skill_and_the_total(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[:2] for line in lines[:3]] == [
        ["builtin", "loom"],
        ["builtin", "loom-code"],
        ["builtin", "loom-memory"],
    ]
    assert "Use before you grep" in lines[1] and lines[3:] == ["3 skills"]
    # No namespace holds a skill: an empty list is an answer, not a failure.
    assert cli.main(["skill", "list", "--kind", "team"]) == 0
    assert capsys.readouterr().out == "0 skills\n"


def test_list_names_a_namespaces_skill_as_show_takes_it_and_says_when_rows_remain() -> None:
    answer = {
        "skills": [
            {"namespace": "team", "name": "deploy-notes", "kind": "team", "description": "d"},
            {"namespace": "", "name": "loom", "kind": "builtin", "description": "g"},
        ],
        "total": 5,
        "next_cursor": "c",
    }
    lines = cli_skill.render_list(answer).splitlines()
    assert lines[0].split() == ["team", "team/deploy-notes", "d"]
    assert lines[1].split() == ["builtin", "loom", "g"] and lines[2] == "2 of 5 skills"


def test_list_names_the_namespaces_not_listed_and_how_to_take_one_up() -> None:
    """Fails when the namespaces whose skills no session of the caller is listed are
    not printed, the command that takes one up is missing, or an answer without the
    field prints either."""
    answer = {"skills": [], "total": 0, "namespaces_not_listed": ["team-b", "team-c"]}
    assert cli_skill.render_list(answer).splitlines() == [
        "0 skills",
        "Not listed to your sessions: team-b, team-c",
        "  You can read these namespaces and have not taken them up. To take one up:",
        "  loom call namespace.mark_seen --namespace <namespace>",
    ]
    for quiet in ({"skills": [], "total": 0}, {"skills": [], "namespaces_not_listed": []}):
        assert cli_skill.render_list(quiet) == "0 skills"


def test_check_and_show_print_the_listing_line_the_server_answers() -> None:
    """Fails when `check` or `show` prints a line other than the answer's, counts the
    description characters wrongly, or says nothing of a skill that is not listed."""
    long = "x" * 150
    listed = {
        "ok": True,
        "name": "deploy-notes",
        "description": f"Deploys.\n{long}",
        "listing_line": "- team/deploy-notes: Deploys. " + "x" * 87,
    }
    report = cli_skill.render(listed, [], "abc1234").splitlines()
    assert report[:2] == [
        "listing    - team/deploy-notes: Deploys. " + "x" * 87,
        "           96 of 159 description characters reach a session's listing",
    ]
    short = {**listed, "description": "Deploys.", "listing_line": "- team/deploy-notes: Deploys."}
    assert cli_skill.render(short, [], "")[:200].splitlines()[1] == (
        "           8 of 8 description characters reach a session's listing"
    )
    hidden = {**listed, "listing_line": ""}
    assert cli_skill.render(hidden, [], "").splitlines()[0] == (
        "listing    Not listed: reached by name only"
    )
    # A refused folder has no name, and an older server answers no such field.
    for quiet in ({"ok": False, "listing_line": ""}, {"ok": True, "name": "n", "description": "d"}):
        assert "listing" not in cli_skill.render(quiet, [], "")
    shown = {"kind": "team", "revision": 2, "notice": "Revision 2 is published.", **short}
    assert cli_skill.render_show(shown).splitlines()[:3] == [
        "Revision 2 is published.",
        "listing    - team/deploy-notes: Deploys.",
        "           8 of 8 description characters reach a session's listing",
    ]
    assert cli_skill.render_show({**shown, "listing_line": ""}).splitlines()[1] == (
        "listing    Not listed: reached by name only"
    )
    # A built-in is in no session's listing, and says nothing of it.
    builtin = {"kind": "builtin", "notice": "Built in.", "description": "d", "listing_line": ""}
    assert cli_skill.render_show(builtin) == "Built in."


# ---------------------------------------------------------------- show


def test_show_prints_the_notice_first_then_skill_md_then_the_file_list(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "show", "loom", "--builtin"]) == 0
    out = capsys.readouterr().out
    answer = _answer("skill.get", name="loom", kind="builtin")
    assert out.startswith(answer["notice"] + "\n\n---\nname: loom\n")
    assert out.index(answer["notice"]) < out.index(GUIDE.rstrip("\n")) < out.index("\nfiles:\n")
    (file,) = answer["files"]
    assert f"  reference.md  {file['bytes']} bytes  sha256 {file['sha256']}\n" in out
    # Without --files the text of a file is neither asked for nor printed.
    assert "==> reference.md <==" not in out
    ((op, sent),) = server.calls
    assert (op, sent["name"], sent["kind"], sent["include_files"]) == (
        "skill.get",
        "loom",
        "builtin",
        False,
    )


def test_show_prints_what_the_namespace_token_names_before_the_text_that_holds_it(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    text = f"---\nname: runbook\ndescription: d\n---\n\nSave the tag to {NAMESPACE_TOKEN}.\n"
    sha = content_sha256([("SKILL.md", text)])
    store = skill_store.install(monkeypatch)
    store.add("runbook", 1, "save", 1, sha, org="dev", namespace="team", content=text)
    store.add("runbook", 2, "publish", 1, sha, org="dev", namespace="team")
    # What the server answers a reader of the namespace who may not write to it.
    with acting_as(principal("viewer", org="dev", namespaces=("team",))):
        answer = asyncio.run(
            handle_skill_get(SkillGetInput(org="dev", namespace="team", name="runbook"))
        )
    server.answers["skill.get"] = answer.model_dump(mode="json")
    assert cli.main(["skill", "show", "team/runbook"]) == 0
    out = capsys.readouterr().out
    # The notice's one line, then the text with the token as stored.
    assert out == f"{answer.notice}\n\n{text}"
    assert f"`{NAMESPACE_TOKEN}` in its text names `team`" in answer.notice
    assert "may not write to it" in answer.notice and "\n" not in answer.notice


def test_show_with_files_prints_each_files_text_after_the_list(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "show", "loom", "--builtin", "--files"]) == 0
    out = capsys.readouterr().out
    assert out.index("\nfiles:\n") < out.index("==> reference.md <==\n")
    assert out.endswith(GUIDE_REFERENCE.rstrip("\n") + "\n")
    assert server.calls[0][1]["include_files"] is True


def test_show_json_prints_the_ops_answer(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "show", "loom-memory", "--builtin", "--files", "--json"]) == 0
    expected = _answer("skill.get", name="loom-memory", kind="builtin", include_files=True)
    assert json.loads(capsys.readouterr().out) == expected
    assert expected["files"][0]["text"] == (
        SERVED_SKILLS_DIR / "loom-memory" / "reference.md"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("argv", "namespace", "kind"),
    [
        (["no-such-skill", "--builtin"], "local", "builtin"),
        # A namespace's skill is read under its own namespace; none holds one.
        (["team/deploy-notes"], "team", "team"),
        (["team/loom"], "team", "team"),
    ],
)
def test_show_of_a_missing_skill_says_so_and_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: list[str], namespace: str, kind: str
) -> None:
    assert cli.main(["skill", "show", *argv]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err == "loom skill show: no such skill\n"
    ((_, sent),) = server.calls
    assert (sent["namespace"], sent["kind"]) == (namespace, kind)
    assert sent["name"] == argv[0].rpartition("/")[2]
    # --json prints the answer, and the exit code still says the skill is missing.
    assert cli.main(["skill", "show", *argv, "--json"]) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out)["found"] is False and "no such skill" in printed.err


@pytest.mark.parametrize("argv", [["loom"], ["team/deploy-notes", "--builtin"]])
def test_show_refuses_a_name_that_does_not_say_which_kind_it_reads(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    assert cli.main(["skill", "show", *argv]) == 2
    assert "<namespace>/<name>" in capsys.readouterr().err
    assert server.calls == []


def test_an_answer_cannot_carry_terminal_escapes_into_the_output(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    hide = "\x1b[8m"
    server.answers["skill.get"] = {
        "found": True,
        "notice": f"notice{hide}",
        "content": f"line one\n\tline{hide} two\r\n",
        "files": [{"path": f"a{hide}.md", "bytes": 1, "sha256": "0" * 64, "text": f"x{hide}\ny"}],
    }
    assert cli.main(["skill", "show", "loom", "--builtin", "--files"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\r" not in out
    # A line feed and a tab of the text are kept; every other control is printed escaped.
    assert "notice\\x1b[8m\n\nline one\n\tline\\x1b[8m two\\r\n" in out
    assert "  a\\x1b[8m.md  1 bytes" in out and "==> a\\x1b[8m.md <==\nx\\x1b[8m\ny\n" in out
    server.answers["skill.list"] = {
        "skills": [{"namespace": "", "name": "n", "kind": "builtin", "description": f"d{hide}\nx"}],
        "total": 1,
    }
    assert cli.main(["skill", "list"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "d\\x1b[8m\\nx\n1 skills\n" in out


# ---------------------------------------------------------------- both


@pytest.mark.parametrize(
    ("argv", "op"),
    [(["list"], "skill.list"), (["show", "loom", "--builtin"], "skill.get")],
)
def test_a_server_without_the_op_exits_2_and_says_so(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: list[str], op: str
) -> None:
    server.serves = False
    assert cli.main(["skill", *argv]) == 2
    printed = capsys.readouterr()
    assert f"loom skill {argv[0]}: this server does not serve {op}" in printed.err
    assert printed.out == "" and server.calls == []


def test_the_actions_are_listed_and_their_help_sends_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv, said in (
        (["skill", "--help"], "loom skill show loom --builtin"),
        (["skill", "list", "--help"], "--kind {team,builtin,all}"),
        (["skill", "show", "--help"], "no such skill"),
    ):
        with pytest.raises(SystemExit) as asked:
            cli.main(argv)
        assert asked.value.code == 0
        assert said in capsys.readouterr().out
    with pytest.raises(SystemExit) as refused:
        cli.main(["skill", "list", "--kind", "plugin"])
    assert refused.value.code == 2
    assert server.calls == []
