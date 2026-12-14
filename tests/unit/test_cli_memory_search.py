"""`loom memory-search` sends the org the token is for (authz compares the
body's org with it), not a hard-coded `dev`."""

from __future__ import annotations

import argparse
import base64
import json
from typing import Any

import pytest

from server.cli import shell
from tests.unit.login_session import empty_home, refreshes, sign_in


def _jwt(claims: dict[str, Any]) -> str:
    seg = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{seg}.sig"


@pytest.mark.parametrize(
    ("org_flag", "token", "want"),
    [
        ("", _jwt({"org": "acme"}), "acme"),
        ("other", _jwt({"org": "acme"}), "other"),
        ("", "", "dev"),
    ],
)
def test_the_body_org_follows_flag_then_token_then_dev(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, org_flag: str, token: str, want: str
) -> None:
    import httpx

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    sent: list[dict[str, Any]] = []

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        sent.append(json)
        return httpx.Response(200, json={"results": []})

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    args = argparse.Namespace(
        server_url="http://x",
        token=token or None,
        org=org_flag,
        namespace="n",
        agent="cli",
        user_id="-",
        query="q",
        top_k=3,
        search_mode="bm25_hybrid",
        namespace_scope=None,
        reviewed_only=False,
        json_agent=False,
    )
    assert shell._cmd_memory_search(args) == 0
    assert sent[0]["org"] == want


@pytest.mark.parametrize(("org_flag", "want"), [("", "acme"), ("other", "other")])
def test_ingest_transcript_sends_a_valid_conversation_append(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, org_flag: str, want: str
) -> None:
    """`loom ingest-transcript`: every turn's body carries the org
    ConversationAppendInput requires (else each append 422s) — the flag, then
    the token's org, as memory-search resolves it."""
    import urllib.request

    from server.knowledge.api.models_conversations import ConversationAppendInput

    src = tmp_path / "chat.json"
    src.write_text(json.dumps([{"role": "user", "content": "hi"}]))
    sent: list[dict[str, Any]] = []

    class _Resp:
        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def read(self) -> bytes:
            return b"{}"

    def _urlopen(req: Any, timeout: float = 0) -> _Resp:
        sent.append(json.loads(req.data))
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    args = argparse.Namespace(
        server_url="http://x",
        token=_jwt({"org": "acme"}),
        org=org_flag,
        namespace="n",
        agent="ingest-cli",
        thread_id="t1",
        file=str(src),
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(args) == 0
    assert [b["org"] for b in sent] == [want]
    ConversationAppendInput.model_validate(sent[0])


def test_ingest_transcript_read_timeout_is_one_line_and_exit_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    import urllib.request

    src = tmp_path / "chat.json"
    src.write_text(json.dumps([{"role": "user", "content": "hi"}]))

    def _urlopen(req: Any, timeout: float = 0) -> Any:
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    args = argparse.Namespace(
        server_url="http://x",
        token="t",
        file=str(src),
        namespace="n",
        org="o",
        agent="a",
        thread_id="th",
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(args) == 1
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "TimeoutError" in err[0] and "0 turn(s)" in err[0]


def _search_args(**more: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "server_url": "http://x",
        "token": "t",
        "org": "o",
        "namespace": "n",
        "agent": "cli",
        "user_id": "-",
        "query": "secret query text",
        "top_k": 3,
        "search_mode": "bm25_hybrid",
        "namespace_scope": None,
        "reviewed_only": False,
        "json_agent": False,
    }
    return argparse.Namespace(**{**base, **more})


def _answering(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> list[dict[str, Any]]:
    """`memory.search` answers `answer`; the bodies sent."""
    import httpx

    sent: list[dict[str, Any]] = []

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        sent.append(json)
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    return sent


def _taken_up_hit(namespace: str, key: str, author: str, excerpt: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "memory_key": key,
        "author": author,
        "content_excerpt": excerpt,
        "similarity": 0.5,
        "source": "fact",
    }


def test_namespace_scope_is_sent_and_the_hits_print_under_their_namespace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the flag is not sent, when a taken-up hit is printed among the home
    hits or without its namespace and writer, when a home search with no hit returns
    before the taken-up hits print, or when a stored control character reaches the
    terminal."""
    home = {"memory_key": "mine", "content_excerpt": "my note", "similarity": 0.9}
    taken = [
        _taken_up_hit("team-a", "rules/lint", "human:ada@example.com", "Run make\nlint.\x1b[2J"),
        _taken_up_hit("team-b", "rules/test", "", "Run the tests."),
        _taken_up_hit("team-a", "rules/push", "agent:bot", "Push once."),
    ]
    sent = _answering(monkeypatch, {"results": [home], "taken_up_results": taken})
    assert shell._cmd_memory_search(_search_args(namespace_scope="taken_up")) == 0
    assert sent[0]["namespace_scope"] == "taken_up"
    assert capsys.readouterr().out.splitlines() == [
        "  1 hit(s) for 'secret query text':",
        "   1. mine  (sim=0.900)",
        "      my note",
        "  From team-a (taken up):",
        "   1. rules/lint  (sim=0.500)  by human:ada@example.com",
        "      Run make lint. [2J",
        "   2. rules/push  (sim=0.500)  by agent:bot",
        "      Push once.",
        "  From team-b (taken up):",
        "   1. rules/test  (sim=0.500)",
        "      Run the tests.",
    ]

    _answering(monkeypatch, {"results": [], "taken_up_results": taken[1:2]})
    assert shell._cmd_memory_search(_search_args(namespace_scope="taken_up")) == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        "  (no hits in n)",
        "  From team-b (taken up):",
    ]


def test_no_flag_sends_no_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command sends a scope the caller did not choose, which would
    override the deployment's default, or prints a group for an answer with none."""
    sent = _answering(monkeypatch, {"results": []})
    assert shell._cmd_memory_search(_search_args()) == 0
    assert "namespace_scope" not in sent[0]
    assert capsys.readouterr().out == "  (no hits)\n"
    parsed = _parser().parse_args(["memory-search", "--namespace", "n", "--query", "q"])
    assert parsed.namespace_scope is None
    with pytest.raises(SystemExit):
        _parser().parse_args(
            ["memory-search", "--namespace", "n", "--query", "q", "--namespace-scope", "every"]
        )


def test_json_agent_carries_taken_up_results(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the envelope leaves the taken-up hits out, gives them another shape
    than `results`, drops the writer, or has no list for an answer with none."""
    taken = [_taken_up_hit("team-a", "rules/lint", "human:ada@example.com", "Run make lint.")]
    _answering(monkeypatch, {"results": [], "taken_up_results": taken})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["results"] == []
    assert envelope["taken_up_results"] == [
        {
            "memory_key": "rules/lint",
            "content": "Run make lint.",
            "similarity": 0.5,
            "source": "fact",
            "temporal_anchor": "",
            "namespace": "team-a",
            "author": "human:ada@example.com",
        }
    ]
    _answering(monkeypatch, {"results": []})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    assert json.loads(capsys.readouterr().out)["taken_up_results"] == []


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    shell._add_shell_client_parsers(parser.add_subparsers(dest="command"))
    return parser


@pytest.mark.parametrize(
    ("answer", "want"),
    [
        # a refused connection: one line naming the server, no traceback
        (None, "no answer from http://x (ConnectError)"),
        # a proxy's login page on a 200
        ((200, b"<html>sign in</html>"), "did not answer a JSON object"),
        # an error envelope: its code and message, never the raw body (which echoes the query)
        (
            (422, b'{"detail": {"code": "BAD", "message": "no", "echo": "secret query text"}}'),
            "returned HTTP 422 BAD: no",
        ),
    ],
)
def test_memory_search_failures_are_one_line_without_the_body(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: tuple[int, bytes] | None,
    want: str,
) -> None:
    import httpx

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        if answer is None:
            raise httpx.ConnectError("refused")
        return httpx.Response(answer[0], content=answer[1])

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    assert shell._cmd_memory_search(_search_args()) == 1
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and want in err[0]
    assert "secret query text" not in err[0]


def test_reviewed_only_is_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the flag does not reach the request, when it leaves the body tier to a
    namespace default the filter refuses, or when a search without it sends either field."""
    hit = {"memory_key": "reviewed", "content_excerpt": "checked", "similarity": 0.9}
    sent = _answering(monkeypatch, {"results": [hit]})
    assert shell._cmd_memory_search(_search_args(reviewed_only=True)) == 0
    assert sent[0]["reviewed_only"] is True
    assert sent[0]["bodies"] == "full"
    assert "reviewed" in capsys.readouterr().out
    assert shell._cmd_memory_search(_search_args()) == 0
    assert "reviewed_only" not in sent[1]
    assert "bodies" not in sent[1]


@pytest.mark.parametrize("json_agent", [False, True])
def test_an_ignored_reviewed_only_prints_no_hit_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], json_agent: bool
) -> None:
    """A server that does not know the field answers unfiltered hits and names the field
    in `ignored_args`. Fails when the command prints one of them or exits 0."""
    hit = {"memory_key": "unreviewed", "content_excerpt": "nobody checked", "similarity": 0.9}
    _answering(monkeypatch, {"results": [hit], "ignored_args": ["reviewed_only"]})
    args = _search_args(reviewed_only=True, json_agent=json_agent)
    assert shell._cmd_memory_search(args) == 1
    printed = capsys.readouterr()
    assert printed.err.strip() == "this server did not apply --reviewed-only"
    assert "unreviewed" not in printed.out and "nobody checked" not in printed.out
    if json_agent:
        envelope = json.loads(printed.out)
        assert envelope["error"] == "this server did not apply --reviewed-only"
        assert envelope["results"] == []
    else:
        assert printed.out == ""


def _disputed_hit() -> dict[str, Any]:
    """A definition hit as `memory.search` serves it with another claim of its name."""
    return {
        "memory_key": "definition/a",
        "content_excerpt": "thirty days",
        "similarity": 0.9,
        "use_guidance": {
            "next_step": "clarify_dispute",
            "dispute": "unresolved",
            "definition_dispute": {
                "state": "suspected",
                "names": ["active user"],
                "applies_to": {},
                "others": [
                    {
                        "memory_key": "definition/b",
                        "memory_id": "m-2",
                        "version": 3,
                        "content_sha256": "b" * 64,
                        "actor": "agent:b",
                        "term": "Active User",
                        "applies_to": {},
                        "body": "ninety\ndays\x1b[2J " + "x" * 300,
                    },
                    {
                        "memory_key": "definition/c",
                        "memory_id": "m-3",
                        "version": 1,
                        "content_sha256": "c" * 64,
                        "actor": "",
                        "term": "active user",
                        "applies_to": {},
                        "body": None,
                    },
                ],
                "incomplete": False,
            },
        },
    }


def test_the_human_output_prints_the_dispute_items(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a disputed definition is printed alone, when another claim is printed
    without its writer or the lead, when its body spans lines, passes 160 characters or
    carries a control character to the terminal, or when the read that lists every
    claim is named on no item or on more than the first."""
    lead = (
        'DISPUTED with definition/a (name "active%20user"): none is preferred, so show '
        "both or ask which applies."
    )
    _answering(monkeypatch, {"results": [_disputed_hit()]})
    assert shell._cmd_memory_search(_search_args()) == 0
    body = ("ninety days [2J " + "x" * 300)[:160]
    assert capsys.readouterr().out.splitlines() == [
        "  1 hit(s) for 'secret query text':",
        "   1. definition/a  (sim=0.900)",
        "      thirty days",
        f"      - [definition/b by=agent:b] {lead} {body}"
        " (every claim: memory.definitions.disputes)",
        f"      - [definition/c by=unknown] {lead} (text not shown)",
    ]
    # A claim that is itself a hit is printed once: its excerpt starts with the lead.
    other = {"memory_key": "definition/b", "content_excerpt": "ninety days", "similarity": 0.8}
    _answering(monkeypatch, {"results": [_disputed_hit(), other]})
    assert shell._cmd_memory_search(_search_args()) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed[3:] == [
        f"      - [definition/c by=unknown] {lead} (text not shown)"
        " (every claim: memory.definitions.disputes)",
        "   2. definition/b  (sim=0.800)",
        f"      {lead} ninety days",
    ]


def test_the_human_output_says_when_a_dispute_may_not_show_every_definition(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an incomplete dispute object prints its listed definitions and
    nothing says that it may not show them all, when the note is printed more than
    once for the definitions that share a key or anywhere but after the last of them
    printed, when it is printed and no line names the read that lists every claim, and
    when a complete dispute prints it."""
    note = " (disputed: the definitions of this name may not all be shown in full)"

    def printed(results: list[dict[str, Any]]) -> list[str]:
        _answering(monkeypatch, {"results": results})
        assert shell._cmd_memory_search(_search_args()) == 0
        return capsys.readouterr().out.splitlines()

    def cut_hit() -> dict[str, Any]:
        hit = _disputed_hit()
        hit["use_guidance"]["definition_dispute"]["incomplete"] = True
        return hit

    whole = printed([_disputed_hit()])
    assert note not in "\n".join(whole)
    # The last item is the name's last printed definition.
    assert printed([cut_hit()]) == [*whole[:-1], whole[-1] + note]
    # A claim that is a hit after the definition is the last printed one.
    other = {"memory_key": "definition/b", "content_excerpt": "ninety days", "similarity": 0.8}
    whole = printed([_disputed_hit(), other])
    assert whole[-1].endswith(" ninety days")
    assert printed([cut_hit(), other]) == [*whole[:-1], whole[-1] + note]
    # Every listed definition is a hit: no item is printed, so the last hit's excerpt
    # ends with the read no line named yet, then the note.
    third = {"memory_key": "definition/c", "content_excerpt": "sixty days", "similarity": 0.7}
    whole = printed([_disputed_hit(), other, third])
    read = " (every claim: memory.definitions.disputes)"
    assert read not in "\n".join(whole) and whole[-1].endswith(" sixty days")
    assert printed([cut_hit(), other, third]) == [*whole[:-1], whole[-1] + read + note]


def test_json_agent_carries_use_guidance(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the envelope drops a hit's use guidance or changes it, or adds the
    key to a hit that was served none."""
    hit = _disputed_hit()
    plain = {"memory_key": "mine", "content_excerpt": "my note", "similarity": 0.5}
    _answering(monkeypatch, {"results": [hit, plain]})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    first, second = json.loads(capsys.readouterr().out)["results"]
    assert first["use_guidance"] == hit["use_guidance"]
    assert "use_guidance" not in second


# A PR the memory names as unfinished, merged since: the memory is out of date.
_MERGED = {
    "ref": "#4127",
    "kind": "pr",
    "state": "merged",
    "at": "2026-12-09T10:00:00Z",
    "cue": "in_progress",
    "writer": "human:ada@example.com",
}


def test_the_human_output_labels_undecided_and_out_of_date_hits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an undecided or out-of-date hit prints as a plain rule: without its
    label opening its excerpt's line, so the cut at 160 characters can drop it, or
    without the legend line that opens its section; when a hit with no label gets one;
    or when the taken-up legend does not say that `by` names whose session saved a line."""
    from server.memory.domain.served_label import (
        OUT_OF_DATE_PART,
        RULE_PART,
        SAID_PART,
        UNDECIDED_PART,
        WRITER_CLAUSE,
    )

    floated = "Use tabs. " + "x" * 200
    home = [
        {
            "memory_key": "pref/tabs",
            "content_excerpt": floated,
            "similarity": 0.9,
            "stage": "undecided",
            "said_by": "assistant",
        },
        {
            "memory_key": "todo/merge",
            "content_excerpt": "Finish #4127.",
            "similarity": 0.8,
            "event": _MERGED,
        },
        {"memory_key": "mine", "content_excerpt": "my note", "similarity": 0.7, "stage": "decided"},
    ]
    taken = {
        **_taken_up_hit("team-a", "rules/lint", "human:ada@example.com", "Lint first."),
        "stage": "undecided",
        "said_by": "assistant",
    }
    _answering(monkeypatch, {"results": home, "taken_up_results": [taken]})
    assert shell._cmd_memory_search(_search_args(namespace_scope="taken_up")) == 0
    assert capsys.readouterr().out.splitlines() == [
        "  3 hit(s) for 'secret query text':",
        f"  {UNDECIDED_PART}; {SAID_PART}; {RULE_PART}; {OUT_OF_DATE_PART}.",
        "   1. pref/tabs  (sim=0.900)",
        f"      (undecided, said=assistant) {floated[:160]}",
        "   2. todo/merge  (sim=0.800)",
        "      (out of date: PR #4127 merged 2026-12-09) Finish #4127.",
        "   3. mine  (sim=0.700)",
        "      my note",
        f"  {UNDECIDED_PART}; {SAID_PART}{WRITER_CLAUSE}; {RULE_PART}.",
        "  From team-a (taken up):",
        "   1. rules/lint  (sim=0.500)  by human:ada@example.com",
        "      (undecided, said=assistant) Lint first.",
    ]


def test_json_agent_carries_the_stage_of_an_undecided_hit_and_the_event_of_an_out_of_date_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the envelope drops an undecided hit's stage or speaker, or an out-of-date
    hit's event (its PR, day and writer), on a home or a taken-up hit, or when it adds
    them to a decided hit, as the MCP result keeps them only on an undecided one."""
    undecided = {
        "memory_key": "pref/tabs",
        "content_excerpt": "Use tabs.",
        "similarity": 0.9,
        "stage": "undecided",
        "said_by": "assistant",
    }
    decided = {**undecided, "memory_key": "pref/spaces", "stage": "decided", "said_by": "user"}
    stale = {"memory_key": "todo/merge", "content_excerpt": "Finish #4127.", "event": _MERGED}
    taken = {**_taken_up_hit("team-a", "rules/lint", "", "Lint first."), "stage": "undecided"}
    _answering(monkeypatch, {"results": [undecided, decided, stale], "taken_up_results": [taken]})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    envelope = json.loads(capsys.readouterr().out)
    first, second, third = envelope["results"]
    assert (first["stage"], first["said_by"]) == ("undecided", "assistant")
    assert "stage" not in second and "said_by" not in second and "event" not in second
    assert third["event"] == _MERGED and "stage" not in third
    [taken_up] = envelope["taken_up_results"]
    assert (taken_up["stage"], taken_up["said_by"]) == ("undecided", "")


def _bearers(monkeypatch: pytest.MonkeyPatch, accepts: str, hit: dict[str, Any]) -> list[str]:
    """`memory.search` answers `hit` to the bearer `accepts` and 401 to any other; the
    `Authorization` header of each request."""
    import httpx

    seen: list[str] = []

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        seen.append(headers.get("Authorization", ""))
        if seen[-1] != f"Bearer {accepts}":
            refusal = {"detail": {"code": "AUTH_INVALID", "message": "expired"}}
            return httpx.Response(401, json=refusal)
        return httpx.Response(200, json={"results": [hit]})

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    return seen


def test_a_sessions_401_is_refreshed_and_the_hits_print(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a search signed by a `loom login` session whose access token expired
    ends with the 401, or is sent more than once after the refresh."""
    stale = _jwt({"org": "acme"})
    sign_in(empty_home(monkeypatch, tmp_path), default=("http://x", stale))
    asked = refreshes(monkeypatch, "T2")
    hit = {"memory_key": "kept", "content_excerpt": "found", "similarity": 0.9}
    seen = _bearers(monkeypatch, "T2", hit)
    assert shell._cmd_memory_search(_search_args(server_url=None, token=None, org="")) == 0
    assert "kept" in capsys.readouterr().out
    assert seen == [f"Bearer {stale}", "Bearer T2"] and len(asked) == 1


def test_a_tokenless_401_says_to_sign_in(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_home(monkeypatch, tmp_path)
    seen = _bearers(monkeypatch, "T2", {})
    assert shell._cmd_memory_search(_search_args(token=None)) == 1
    assert capsys.readouterr().err.splitlines() == [
        "  ✗ memory.search returned HTTP 401 AUTH_INVALID: expired",
        "not signed in; run `loom login`",
    ]
    # A refused token is the server's line alone, and is not sent again.
    assert shell._cmd_memory_search(_search_args(token="minted")) == 1
    assert len(capsys.readouterr().err.splitlines()) == 1
    assert seen == ["", "Bearer minted"]
