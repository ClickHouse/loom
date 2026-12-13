"""`loom proposals` (the Python SDK's command): `list` prints a namespace's pending
proposals, `show` prints one key's proposals whole with the hash of that read, and
`accept` and `reject` decide the keys named on the command line or in a batch file, each
with the hash given for it.

These tests fail when a key is sent without a hash, when a run without `--apply`
decides or prints anything but JSON on stdout under `--json`, when a key left undecided
exits 0 or loses its code, when a batch sends a key its file does not name, more than
one call or the keys out of file order, when a batch with a malformed line sends its
good lines, when a line is cut inside a key, when `show` prints the listed hash in
place of the hash of the full read, when the listing prints a hash for a row the
server lists none for, and when the advice, one of its reasons, a contradicted row or the
state of the suite's checks is missing from `list` or `show`, misplaced, derived by the
command or printed with a control character unescaped, and when the counts of a
proposal's citations, a cited document or the server's note is missing, misplaced, or
printed for a proposal whose answer carries no check. They fail when `show` names as
contradicted a row a keep replaces or one the server did not flag, leaves out what a
keep replaces or the proposal's label, or prints the server's legend other than once
above labelled proposals. They fail too when a listing that goes on does not name its
cursor, when `--all` stops before the queue ends or reads a page twice, and when an
answer that ignored the cursor is printed or exits 0.

`review-policy` prints a namespace's review rule with who it covers, and with a value
the `namespace.register` row that sets it. Its tests fail when a run without `--apply`
writes, when the row lacks the stored owner or tags, when a stored word is printed as
another, when a refusal exits 0 or loses the server's words, and when the help does not
say who is covered.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from annotated_types import MaxLen
from loom import cli, cli_proposals
from pydantic import ValidationError

from server.cli.login import SDK_COMMANDS
from server.identity.api.models import NamespaceGetOutput, NamespaceRegisterInput
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetByIdOutput
from server.memory.api.models_proposals import (
    CitedDocument,
    MemoryProposal,
    MemoryProposalDecideInput,
    MemoryProposalDecideOutput,
    MemoryProposalDecision,
    MemoryProposalsInput,
    MemoryProposalsOutput,
    ProposalAdviceReason,
    ProposalChecks,
    ProposalCitationCheck,
    ReplacedMemory,
)
from tests.unit.clock_fake import ManualClock
from tests.unit.test_cli_curator import _wired

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC).timestamp()
LISTED = "a1" * 32
READ = "b2" * 32
HINT = "dry run: nothing was sent; re-run with --apply to send it"
STATUS = {"accept": "active", "reject": "rejected"}
# The graded line of a proposal no graded run relied on, as a current server lists it.
_GRADED_NONE = "  graded runs     0 pass, 0 fail (runs that started after this text was written)"


def _proposal(key: str, **more: Any) -> dict[str, Any]:
    fields = {
        "memory_id": f"id-of-{key}",
        "content_sha256": LISTED,
        "actor": "process:release-bot",
        "created_at": "2027-01-12 09:00:00.000",
        **more,
    }
    return MemoryProposal(memory_key=key, **fields).model_dump()


class _Server:
    """A deployment's three proposal operations. It lists `pending`, serves a row whole
    by id from `rows`, and decides every key sent with a hash except those in
    `undecided`, which map to the code and reason it answers. Each body is kept and
    read through the operation's input model, and each answer is its output model's. A
    decision the input model refuses is answered 422 with the model's errors. A listing
    that leaves proposals answers a cursor, `after-<n>`, and reads on from it. After
    `current` listings a replica a release behind answers: it does not know `cursor`, so
    it names a cursor sent in `ignored_args`, lists its first page and answers none.
    Every listing answers `legend`."""

    def __init__(
        self,
        pending: list[dict[str, Any]] | None = None,
        rows: dict[str, dict[str, Any]] | None = None,
        undecided: dict[str, tuple[str, str]] | None = None,
        refusal: dict[str, Any] | None = None,
        current: int | None = None,
        legend: str = "",
    ) -> None:
        self.current = current
        self.legend = legend
        self.pending = pending or []
        self.rows = rows or {}
        self.undecided = undecided or {}
        self.refusal = refusal
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def sent(self, op: str) -> list[dict[str, Any]]:
        return [body for name, body in self.calls if name == op]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        self.calls.append((op, body))
        if self.refusal:
            return httpx.Response(403, json=self.refusal)
        if op == "memory.proposals":
            asked = MemoryProposalsInput.model_validate(body)
            keys = asked.memory_keys
            listed = [p for p in self.pending if not keys or p["memory_key"] in keys]
            behind = self.current is not None and len(self.sent(op)) > self.current
            if asked.cursor and not behind:
                listed = listed[int(asked.cursor.removeprefix("after-")) :]
            read = len(self.pending) - len(listed) + asked.limit
            answer = MemoryProposalsOutput(
                proposals=[MemoryProposal(**p) for p in listed[: asked.limit]],
                total=len(listed),
                next_cursor=f"after-{read}" if len(listed) > asked.limit and not behind else "",
                legend=self.legend,
            )
            ignored = {"ignored_args": ["cursor"]} if behind and "cursor" in body else {}
            return httpx.Response(200, json=answer.model_dump(mode="json") | ignored)
        if op == "memory.get_by_id":
            read = MemoryGetByIdInput.model_validate(body)
            row = MemoryGetByIdOutput(**self.rows.get(read.memory_id, {"found": False}))
            return httpx.Response(200, json=row.model_dump(mode="json"))
        assert op == "memory.proposal_decide", op
        try:
            decision = MemoryProposalDecideInput.model_validate(body)
        except ValidationError as e:
            refused = {
                "code": "VALIDATION_FAILED",
                "message": "Input validation failed",
                "errors": json.loads(e.json(include_url=False)),
            }
            return httpx.Response(422, json={"detail": refused})
        results = []
        for key in decision.memory_keys:
            code, reason = self.undecided.get(key, ("", ""))
            if key not in decision.approved_sha256:
                code, reason = "hash_required", "send the content hash of the text you read"
            results.append(
                MemoryProposalDecision(
                    memory_key=key,
                    decided=not code,
                    status="proposed" if code else STATUS[decision.decision],
                    reason=reason,
                    code=code,
                )
            )
        answer_ = MemoryProposalDecideOutput(
            decided=sum(r.decided for r in results), results=results
        )
        return httpx.Response(200, json=answer_.model_dump(mode="json"))


def _checks(state: str, **more: Any) -> dict[str, Any]:
    """The checks of the suite `refunds` at revision 3 in `state`, no case run."""
    counts = {"passed": 0, "failed": 0, "unavailable": 0}
    fields = {"suite": "refunds", "revision": 3, "state": state, **counts, **more}
    return ProposalChecks(**fields).model_dump()


def _reasons(*titles: str) -> list[dict[str, Any]]:
    return [
        ProposalAdviceReason(code=f"code_{n}", title=title).model_dump()
        for n, title in enumerate(titles)
    ]


def _read(key: str) -> dict[str, Any]:
    """A proposal's row as `memory.get_by_id` serves it whole."""
    return {
        "found": True,
        "namespace": "team",
        "memory_key": key,
        "value": "Deploys run on Tuesday mornings before ten",
        "content_sha256": READ,
    }


def _head(out: str) -> list[str]:
    """The lines `show` prints above a proposal's text."""
    return out.partition("\n\n")[0].split("\n")


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["proposals", *args, "--namespace", "team", "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_the_command_is_in_both_command_lists() -> None:
    assert "proposals" in cli.COMMANDS and "proposals" in SDK_COMMANDS


@pytest.mark.parametrize("decision", ["accept", "reject"])
def test_a_decision_without_a_hash_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    decision: str,
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    code, out, err = _run(capsys, decision, "deploy_window", "--apply")
    assert (code, out) == (2, "") and "--sha256" in err
    # A batch whose second line names no hash sends neither line.
    batch = tmp_path / "batch.jsonl"
    batch.write_text(
        json.dumps({"key": "deploy_window", "sha256": READ}) + '\n{"key": "standup_time"}\n'
    )
    code, out, err = _run(capsys, decision, "--from", str(batch), "--apply")
    assert (code, out) == (2, "") and "line 2" in err
    for bad in ('["deploy_window"]', "not json", '{"key": "", "sha256": "x"}'):
        batch.write_text(bad + "\n")
        assert _run(capsys, decision, "--from", str(batch), "--apply")[0] == 2
    # A key named twice has two hashes or one too many lines: neither is sent.
    batch.write_text("".join(json.dumps({"key": "k", "sha256": h}) + "\n" for h in (READ, LISTED)))
    assert _run(capsys, decision, "--from", str(batch), "--apply")[0] == 2
    # A key and a file together name two sources of keys.
    code, _, _ = _run(capsys, decision, "k", "--sha256", READ, "--from", str(batch), "--apply")
    assert code == 2
    assert server.calls == []
    # With its hash the key is sent: the key, the decision and the hash given, no other.
    code, out, err = _run(capsys, decision, "deploy_window", "--sha256", READ, "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"{decision}: 1 of 1 decided",
        f"  {STATUS[decision]}: deploy_window",
        "",
    ]
    [(op, body)] = server.calls
    assert op == "memory.proposal_decide"
    assert (body["memory_keys"], body["decision"]) == (["deploy_window"], decision)
    assert body["approved_sha256"] == {"deploy_window": READ}
    assert (body["org"], body["namespace"]) == ("acme", "team") and "reason" not in body


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_a_decision_without_apply_prints_what_it_would_send_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    code, out, err = _run(capsys, "reject", "deploy_window", "--sha256", READ, *flags)
    assert (code, err) == (0, "")
    assert out.split("\n") == [f"would reject deploy_window  {READ}", HINT, ""]
    # `--json` leaves the operation's arguments alone on stdout: the hint is on stderr.
    named = ("deploy_window", "--sha256", READ, "--reason", "Out of date.")
    code, out, err = _run(capsys, "reject", *named, "--json", *flags)
    assert (code, err) == (0, HINT + "\n")
    assert json.loads(out) == {
        "memory_keys": ["deploy_window"],
        "decision": "reject",
        "approved_sha256": {"deploy_window": READ},
        "reason": "Out of date.",
    }
    assert server.calls == []
    # Naming both flags is refused, for a command line that lacks nothing else.
    both = ("--namespace", "team", "--sha256", READ, "--apply", "--dry-run")
    with pytest.raises(SystemExit) as refused:
        cli.main(["proposals", "reject", "k", *both])
    assert refused.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_an_undecided_key_exits_1_and_prints_its_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = ("changed", "the text changed since it was read; read it again")
    server = _wired(monkeypatch, tmp_path, _Server(undecided={"standup\ntime": changed}))
    batch = tmp_path / "batch.jsonl"
    batch.write_text(
        "".join(
            json.dumps({"key": key, "sha256": READ}) + "\n"
            for key in ("deploy_window", "standup\ntime")
        )
    )
    code, out, err = _run(capsys, "accept", "--from", str(batch), "--apply")
    assert (code, err) == (1, "")
    assert out.split("\n") == [
        "accept: 1 of 2 decided",
        "  active: deploy_window",
        # A key is its writer's text: a line break in it stays on the key's line.
        "  changed (the text changed since it was read; read it again): standup\\ntime",
        "",
    ]
    # `--json` prints the operation's answer, and the exit status is the same.
    code, out, err = _run(capsys, "accept", "--from", str(batch), "--apply", "--json")
    assert (code, err) == (1, "")
    left = MemoryProposalDecision(
        memory_key="standup\ntime",
        decided=False,
        status="proposed",
        reason=changed[1],
        code=changed[0],
    )
    done = MemoryProposalDecision(memory_key="deploy_window", decided=True, status="active")
    answer = MemoryProposalDecideOutput(decided=1, results=[done, left])
    assert json.loads(out) == answer.model_dump(mode="json")
    assert len(server.sent("memory.proposal_decide")) == 2


def test_a_batch_file_sends_the_named_keys_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Three proposals are pending; the file names two of them.
    pending = [_proposal(key) for key in ("deploy_window", "standup_time", "pager_rota")]
    server = _wired(monkeypatch, tmp_path, _Server(pending=pending))
    lines = [
        json.dumps({"key": "pager_rota", "sha256": READ, "note": "any other field is unread"}),
        "",
        json.dumps({"key": "deploy_window", "sha256": LISTED}),
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(lines) + "\n"))
    code, out, err = _run(capsys, "reject", "--from", "-", "--reason", "Out of date.", "--apply")
    assert (code, err) == (0, "")
    assert out.startswith("reject: 2 of 2 decided\n")
    # One call, which is the decision: the command lists nothing to build a batch.
    [(op, body)] = server.calls
    assert op == "memory.proposal_decide"
    assert body["memory_keys"] == ["pager_rota", "deploy_window"]
    assert body["approved_sha256"] == {"pager_rota": READ, "deploy_window": LISTED}
    assert (body["decision"], body["reason"]) == ("reject", "Out of date.")


def test_a_batch_is_one_call_which_the_server_refuses_whole_above_the_operations_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (cap,) = (
        m.max_length
        for m in MemoryProposalDecideInput.model_fields["memory_keys"].metadata
        if isinstance(m, MaxLen)
    )
    keys = [f"key-{n:04d}" for n in range(cap + 1)]
    server = _wired(monkeypatch, tmp_path, _Server())
    batch = tmp_path / "batch.jsonl"
    batch.write_text("".join(json.dumps({"key": k, "sha256": READ}) + "\n" for k in keys))
    code, out, err = _run(capsys, "reject", "--from", str(batch), "--apply")
    # The one call names every key of the file, so the refusal leaves none decided.
    [body] = server.sent("memory.proposal_decide")
    assert body["memory_keys"] == keys
    assert (code, out) == (1, "")
    assert err.startswith("loom proposals: ") and "\n  memory_keys: " in err
    # A file the operation takes is one call too, its keys in file order.
    batch.write_text("".join(json.dumps({"key": k, "sha256": READ}) + "\n" for k in keys[:cap]))
    code, out, err = _run(capsys, "reject", "--from", str(batch), "--apply")
    assert (code, err) == (0, "") and out.startswith(f"reject: {cap} of {cap} decided\n")
    _, body = server.sent("memory.proposal_decide")
    assert body["memory_keys"] == keys[:cap] and list(body["approved_sha256"]) == keys[:cap]


def test_a_batch_line_ends_at_a_line_feed_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # JSON takes these three unescaped inside a string, and `str.splitlines` ends a
    # line at each of them.
    keys = ["deploy\u2028window", "standup\u2029time", "pager\x85rota"]
    server = _wired(monkeypatch, tmp_path, _Server())
    lines = [json.dumps({"key": key, "sha256": READ}, ensure_ascii=False) for key in keys]
    # A line that ends in a carriage return and a line feed is the same line.
    monkeypatch.setattr("sys.stdin", io.StringIO("\r\n".join(lines) + "\r\n"))
    code, out, err = _run(capsys, "accept", "--from", "-", "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "accept: 3 of 3 decided",
        "  active: deploy\\u2028window",
        "  active: standup\\u2029time",
        "  active: pager\\x85rota",
        "",
    ]
    [body] = server.sent("memory.proposal_decide")
    assert body["memory_keys"] == keys and body["approved_sha256"] == dict.fromkeys(keys, READ)


def test_list_prints_no_hash_for_a_sensitive_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    pending = [
        _proposal("deploy_window", graded_passes=2, graded_fails=1),
        # The listing serves neither the text nor the hash of a row marked `high`.
        _proposal(
            "pager_secret",
            content_sha256="",
            sensitivity="high",
            actor="human:alice@example.com",
            created_at="2027-01-15 07:30:00.000",
        ),
    ]
    server = _wired(monkeypatch, tmp_path, _Server(pending=pending))
    code, out, err = _run(capsys, "list")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"deploy_window  process:release-bot      3d  2 pass, 1 fail  -  -  -  -  {LISTED}",
        # The line of a row with no listed hash ends at its source column.
        "pager_secret   human:alice@example.com  4h  0 pass, 0 fail  -  -  -  -",
        "2 pending",
        "",
    ]
    # No id stands in for the hash the server did not list.
    assert "id-of-" not in out
    [(op, body)] = server.calls
    assert op == "memory.proposals"
    assert not {"memory_keys", "order", "limit"} & set(body)
    # The filters are the operation's own fields, and `--json` prints its answer.
    code, out, _ = _run(
        capsys, "list", "--key", "pager_secret", "--key", "absent", "--order", "oldest"
    )
    assert out.split("\n")[-2] == "1 pending"
    code, out, _ = _run(capsys, "list", "--limit", "1", "--json")
    assert code == 0
    assert [p["memory_key"] for p in json.loads(out)["proposals"]] == ["deploy_window"]
    _, filtered, limited = server.sent("memory.proposals")
    assert (filtered["memory_keys"], filtered["order"]) == (["pager_secret", "absent"], "oldest")
    assert limited["limit"] == 1 and "order" not in limited
    code, out, _ = _run(capsys, "list", "--limit", "1")
    assert out.split("\n")[-3] == "1 of 2 pending"


_MORE = "More: --cursor {} lists the next page, --all lists every page."


def _queue(n: int) -> list[dict[str, Any]]:
    return [_proposal(f"key_{i:04d}") for i in range(n)]


def _keys(out: str) -> list[str]:
    """The key of each proposal line of a printed listing."""
    return [line.split()[0] for line in out.split("\n") if line.startswith("key_")]


def test_list_prints_the_cursor_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a listing that goes on does not end with the line that names its
    cursor, when a listing that ends prints one, when `--cursor` is not sent as the
    operation's field, or when `--json` drops `next_cursor`."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    server = _wired(monkeypatch, tmp_path, _Server(pending=_queue(5)))
    code, out, err = _run(capsys, "list", "--limit", "2")
    assert (code, err) == (0, "")
    assert _keys(out) == ["key_0000", "key_0001"]
    assert out.split("\n")[-3:] == ["2 of 5 pending", _MORE.format("after-2"), ""]
    # The default listing sends no cursor: a server that does not know the field is
    # never told of one.
    assert "cursor" not in server.sent("memory.proposals")[0]

    code, out, _ = _run(capsys, "list", "--limit", "2", "--cursor", "after-2", "--order", "newest")
    assert _keys(out) == ["key_0002", "key_0003"]
    assert out.split("\n")[-3:] == ["2 of 3 pending", _MORE.format("after-4"), ""]
    sent = server.sent("memory.proposals")[-1]
    assert (sent["limit"], sent["cursor"], sent["order"]) == (2, "after-2", "newest")
    # The last page ends at its count.
    code, out, _ = _run(capsys, "list", "--limit", "2", "--cursor", "after-4")
    assert out.split("\n")[-3:] == [out.split("\n")[0], "1 pending", ""]
    assert "More:" not in out
    code, out, _ = _run(capsys, "list", "--limit", "2", "--json")
    assert json.loads(out)["next_cursor"] == "after-2"


def test_list_all_pages_until_no_cursor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--all` stops while an answer still carries a cursor, sends a cursor
    twice, prints a listing a page, or does not start from the `--cursor` given."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    server = _wired(monkeypatch, tmp_path, _Server(pending=_queue(7)))
    code, out, err = _run(capsys, "list", "--all", "--limit", "3")
    assert (code, err) == (0, "")
    assert _keys(out) == [f"key_{i:04d}" for i in range(7)]
    # One listing: one count, the whole queue's, and no cursor line.
    assert out.split("\n")[-2:] == ["7 pending", ""] and out.count("pending") == 1
    assert [body.get("cursor") for body in server.sent("memory.proposals")] == [
        None,
        "after-3",
        "after-6",
    ]

    server.calls.clear()
    code, out, _ = _run(capsys, "list", "--all", "--limit", "3", "--cursor", "after-3")
    assert _keys(out) == [f"key_{i:04d}" for i in range(3, 7)]
    assert out.split("\n")[-2] == "4 pending"
    assert [body["cursor"] for body in server.sent("memory.proposals")] == ["after-3", "after-6"]

    # An empty queue is one call and the empty listing.
    server.pending = []
    server.calls.clear()
    assert _run(capsys, "list", "--all") == (0, "No pending proposals.\n", "")
    assert len(server.calls) == 1


def test_all_with_json_prints_one_answer_a_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--all --json` prints anything but each page's answer on its own line,
    in the order read."""
    _wired(monkeypatch, tmp_path, _Server(pending=_queue(5)))
    code, out, err = _run(capsys, "list", "--all", "--limit", "2", "--json")
    assert (code, err) == (0, "")
    pages = [json.loads(line) for line in out.split("\n") if line]
    assert out.count("\n") == 3 and len(pages) == 3
    assert [[p["memory_key"] for p in page["proposals"]] for page in pages] == [
        ["key_0000", "key_0001"],
        ["key_0002", "key_0003"],
        ["key_0004"],
    ]
    assert [page["next_cursor"] for page in pages] == ["after-2", "after-4", ""]


def test_limit_is_the_page_size_under_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--all` sends another page size than `--limit`, or without `--limit`
    another than 500, the operation's largest page."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    server = _wired(monkeypatch, tmp_path, _Server(pending=_queue(501)))
    code, out, _ = _run(capsys, "list", "--all")
    assert code == 0 and out.split("\n")[-2] == "501 pending"
    assert [body["limit"] for body in server.sent("memory.proposals")] == [500, 500]
    [limit] = MemoryProposalsInput.model_fields["limit"].metadata[1:]
    assert limit.le == cli_proposals._ALL_PAGE

    server.calls.clear()
    _run(capsys, "list", "--all", "--limit", "200")
    assert [body["limit"] for body in server.sent("memory.proposals")] == [200, 200, 200]
    # Without `--all` the command sends no limit of its own.
    server.calls.clear()
    _run(capsys, "list")
    assert "limit" not in server.sent("memory.proposals")[0]


def test_an_older_replica_stops_the_paging_with_a_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an answer that names the cursor in `ignored_args`, a first page read
    again, is printed or counted, when the paging goes on after it, or when the command
    exits 0 for a list that is cut."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    notice = "loom proposals list: a server a release behind ignored the cursor; the list is cut"
    # Two pages from this build, then a replica a release behind answers the third call.
    server = _wired(monkeypatch, tmp_path, _Server(pending=_queue(7), current=2))
    code, out, err = _run(capsys, "list", "--all", "--limit", "2")
    assert code == 1
    assert err == f"{notice} after 4 proposals\n"
    # The four proposals read before it, each once, and no count of a whole queue.
    assert _keys(out) == [f"key_{i:04d}" for i in range(4)] and "pending" not in out
    assert len(server.sent("memory.proposals")) == 3

    server.current = 1
    server.calls.clear()
    code, out, err = _run(capsys, "list", "--all", "--limit", "2", "--json")
    assert (code, err) == (1, f"{notice} after 2 proposals\n")
    [page] = [json.loads(line) for line in out.split("\n") if line]
    assert [p["memory_key"] for p in page["proposals"]] == ["key_0000", "key_0001"]

    # One page asked by its cursor: nothing is printed.
    server.current = 0
    for more in ((), ("--json",)):
        assert _run(capsys, "list", "--cursor", "after-2", *more) == (
            1,
            "",
            f"{notice} after 0 proposals\n",
        )
    # That replica's first page, asked with no cursor, is a listing like any other.
    code, out, err = _run(capsys, "list", "--limit", "2")
    assert (code, err) == (0, "") and out.split("\n")[-2] == "2 of 7 pending"


def test_list_json_carries_the_citation_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--json` drops the citation check the operation answered, or the
    printed listing lacks its counts."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    check = {
        "checked": True,
        "reason": "",
        "verdict_counts": {"found": 1, "not_in_cited_revision": 1, "unchecked": 0},
        "reason_counts": {"partial_word": 1},
        "note": "what the verdicts mean",
        "documents": [
            {
                "namespace": "ops",
                "key": "handbook/returns.md",
                "revision": 3,
                "verdict": "found",
                "reason": "",
                "missed": 1,
            }
        ],
    }
    pending = [_proposal("returns_window", citation_check=check), _proposal("deploy_window")]
    _wired(monkeypatch, tmp_path, _Server(pending=pending))
    code, out, err = _run(capsys, "list", "--json")
    assert (code, err) == (0, "")
    listed = {p["memory_key"]: p["citation_check"] for p in json.loads(out)["proposals"]}
    assert listed == {"returns_window": check, "deploy_window": None}
    code, out, _ = _run(capsys, "list")
    assert out.split("\n")[:2] == [
        "returns_window  process:release-bot  3d  0 pass, 0 fail  -  "
        f"1 found, 1 not_in_cited_revision  -  -  {LISTED}",
        "deploy_window   process:release-bot  3d  0 pass, 0 fail  -  "
        f"-                                 -  -  {LISTED}",
    ]


def test_no_pending_proposal_prints_so_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server())
    assert _run(capsys, "list") == (0, "No pending proposals.\n", "")


def test_show_prints_the_whole_value_and_the_hash_of_that_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    text = "Deploys run on Tuesday mornings.\n" + "Never on a Friday. " * 40 + "\x1b[2Jend"
    rows = {
        "id-of-deploy_window": {
            "found": True,
            "memory_id": "id-of-deploy_window",
            "memory_key": "deploy_window",
            "value": text,
            "content_sha256": READ,
        },
        "id-of-other": {"found": True, "value": {"day": "Tuesday", "until": None}},
    }
    pending = [
        _proposal("deploy_window", graded_passes=2, value_preview=text[:400]),
        _proposal("standup_time", memory_id="id-of-other"),
    ]
    server = _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    code, out, err = _run(capsys, "show", "deploy_window")
    assert (code, err) == (0, "")
    head, _, value = out.partition("\n\n")
    assert head.split("\n") == [
        "deploy_window",
        "  proposer        process:release-bot",
        "  proposed        2027-01-12 09:00:00.000 (3d ago)",
        "  graded runs     2 pass, 0 fail (runs that started after this text was written)",
        "  advice          -",
        "  checks          -",
        # The hash of the full read, which an acceptance sends: not the listed one.
        f"  content_sha256  {READ}",
    ]
    assert LISTED not in out
    # The value is whole, past the listing's preview, and a control character is drawn.
    assert value == text.replace("\x1b", "\\x1b") + "\n"
    listed, read = server.calls
    assert listed[0] == "memory.proposals" and listed[1]["memory_keys"] == ["deploy_window"]
    assert read[0] == "memory.get_by_id" and read[1]["memory_id"] == "id-of-deploy_window"
    # A value that is not text is printed as JSON.
    _, out, _ = _run(capsys, "show", "standup_time")
    assert json.loads(out.partition("\n\n")[2]) == {"day": "Tuesday", "until": None}


def test_show_lists_the_other_keys_and_the_total(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `show` prints no same-text line after the source line, leaves a key
    out, prints a total the listed keys already show, or drops the total when the
    server counted more keys than it listed."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    five = [f"refund_window_{i}" for i in range(1, 6)]
    pending = [
        _proposal(
            "pair",
            source=_source("manual", "not_recorded", source_class="asserted"),
            same_text_keys=["refund_window", "refunds/window\n  advice          accept"],
            same_text_total=2,
        ),
        _proposal("many", same_text_keys=five, same_text_total=7),
    ]
    rows = {f"id-of-{p['memory_key']}": _read(p["memory_key"]) for p in pending}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    _, out, _ = _run(capsys, "show", "pair")
    assert _head(out)[3:6] == [
        "  source          not recorded; class asserted",
        # A key is printed on one line, whatever it holds.
        "  same text       also proposed under refund_window, "
        "refunds/window\\n  advice          accept",
        "  graded runs     0 pass, 0 fail (runs that started after this text was written)",
    ]
    _, out, _ = _run(capsys, "show", "many")
    assert _head(out)[3] == f"  same text       also proposed under {', '.join(five)} (7 keys)"


def test_show_prints_no_same_text_line_without_the_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `show` prints a same-text line for an answer without the field, as a
    server a release behind sends, or for a row no other key shares its text with."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    older = _proposal("older_server")
    del older["same_text_keys"], older["same_text_total"]
    pending = [older, _proposal("alone", same_text_keys=[], same_text_total=0)]
    rows = {f"id-of-{p['memory_key']}": _read(p["memory_key"]) for p in pending}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    for key in ("older_server", "alone"):
        _, out, _ = _run(capsys, "show", key)
        assert "same text" not in out
        assert _head(out)[3] == _GRADED_NONE


def test_show_picks_the_sentence_by_the_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `show` says the runs are of this text for an answer without
    `graded_set_aside`, as a server a release behind sends, says they are of the key for
    one with it, or prints a set-aside line for a row with no run set aside."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    pending = [
        _proposal("unchanged", graded_passes=2, graded_set_aside=0),
        _proposal("edited", graded_passes=2, graded_set_aside=3),
        _proposal("edited_once", graded_fails=1, graded_set_aside=1),
    ]
    rows = {f"id-of-{p['memory_key']}": _read(p["memory_key"]) for p in pending}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    after = "(runs that started after this text was written)"
    wanted = {
        "unchanged": [f"  graded runs     2 pass, 0 fail {after}", "  advice          -"],
        "edited": [
            f"  graded runs     2 pass, 0 fail {after}",
            "  set aside       3 graded runs that started before this text",
        ],
        "edited_once": [
            f"  graded runs     0 pass, 1 fail {after}",
            "  set aside       1 graded run that started before this text",
        ],
    }
    for key, lines in wanted.items():
        _, out, _ = _run(capsys, "show", key)
        assert _head(out)[3:5] == lines, key
    # A row as a server a release behind lists it: the counts are of the key.
    older = _proposal("older_server", graded_passes=2)
    del older["graded_set_aside"]
    assert _head(cli_proposals.render_show(older, _read("older_server")))[3:5] == [
        "  graded runs     2 pass, 0 fail (runs that relied on this key, not on this exact text)",
        "  advice          -",
    ]
    # `list` prints the counts alone, whatever the answer carries.
    _, out, _ = _run(capsys, "list")
    assert "set aside" not in out and "this text" not in out


def _source(kind: str, state: str, *refs: str, source_class: str = "extracted") -> dict[str, Any]:
    return {"source_class": source_class, "kind": kind, "refs": list(refs), "state": state}


def test_show_prints_the_source_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `show` prints no source line under the time proposed, a reference
    the server did not send, another word than the server's state, a class for a row
    with none, or a line for an answer with no `source`."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    sources = {
        "from_chat": _source("conversation", "readable", "thr-standup"),
        "from_two": _source("contrast", "readable", "s-bad", "s-good", source_class="derived"),
        "gone": _source("run", "unavailable"),
        "nothing_kept": _source("observed", "none", source_class=""),
        "unread": _source("learning", ""),
        "typed": _source("manual", "not_recorded", source_class="asserted"),
        "typed_bare": _source("manual", "not_recorded", source_class=""),
        # A reference is printed on one line, whatever it holds.
        "forged": _source("document", "readable", "docs/a.md\n  advice          accept"),
    }
    pending = [_proposal(key, source=source) for key, source in sources.items()]
    pending.append(_proposal("older_server"))
    rows = {f"id-of-{p['memory_key']}": _read(p["memory_key"]) for p in pending}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    printed = {}
    for key in [*sources, "older_server"]:
        _, out, _ = _run(capsys, "show", key)
        head = _head(out)
        assert head[2] == "  proposed        2027-01-12 09:00:00.000 (3d ago)"
        printed[key] = head[3]
    assert printed == {
        "from_chat": "  source          conversation thr-standup (readable); class extracted",
        "from_two": "  source          contrast s-bad, s-good (readable); class derived",
        "gone": "  source          run (unavailable); class extracted",
        "nothing_kept": "  source          observed (none)",
        "unread": "  source          learning (not checked); class extracted",
        "typed": "  source          not recorded; class asserted",
        "typed_bare": "  source          not recorded",
        "forged": "  source          document docs/a.md\\n  advice          accept (readable)"
        "; class extracted",
        # No `source` in the answer: the next line is the graded runs.
        "older_server": _GRADED_NONE,
    }


def test_list_marks_an_unavailable_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the listing does not mark a proposal whose source cannot be read
    between the checks and the hash, or marks any other state or a row with no
    `source`."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    pending = [
        _proposal("gone", source=_source("conversation", "unavailable")),
        _proposal("kept", source=_source("conversation", "readable", "thr-1")),
        _proposal("unread", source=_source("run", "")),
        _proposal("typed", source=_source("manual", "not_recorded")),
        _proposal("older_server"),
    ]
    _wired(monkeypatch, tmp_path, _Server(pending=pending))
    code, out, err = _run(capsys, "list")
    assert (code, err) == (0, "")
    lines = out.split("\n")[:5]
    assert [line.split()[0] for line in lines] == [
        "gone",
        "kept",
        "unread",
        "typed",
        "older_server",
    ]
    assert [line.split("  ")[-1] for line in lines] == [LISTED] * 5
    marks = [line.removesuffix(LISTED).rstrip().rsplit("  ", 1)[-1] for line in lines]
    assert marks == ["unavailable", "-", "-", "-", "-"]
    assert lines[0].endswith(f"-  -  unavailable  {LISTED}")


def test_list_prints_the_advice_and_the_suite_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    pending = [
        _proposal("deploy_window", graded_passes=2, advice="accept", checks=_checks("satisfied")),
        _proposal("standup_time", graded_fails=3, advice="reject", checks=_checks("failed")),
        # Graded like the first row: the advice is the server's, never read off the counts.
        _proposal("pager_rota", graded_passes=2),
    ]
    _wired(monkeypatch, tmp_path, _Server(pending=pending))
    code, out, err = _run(capsys, "list")
    assert (code, err) == (0, "")
    # The advice and the suite state stand between the graded runs and the hash, which
    # stays last; between them the citations column is a dash for a row that cites nothing.
    assert out.split("\n") == [
        f"deploy_window  process:release-bot  3d  2 pass, 0 fail  accept  -  satisfied  -  {LISTED}",
        f"standup_time   process:release-bot  3d  0 pass, 3 fail  reject  -  failed     -  {LISTED}",
        f"pager_rota     process:release-bot  3d  2 pass, 0 fail  -       -  -          -  {LISTED}",
        "3 pending",
        "",
    ]
    # `--json` prints the operation's answer, which carries the fields whole.
    _, out, _ = _run(capsys, "list", "--json")
    first = json.loads(out)["proposals"][0]
    assert (first["advice"], first["checks"]) == ("accept", _checks("satisfied"))


def test_show_prints_each_reason_the_contradicted_ids_and_the_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    titles = ("Meets the evidence thresholds", "A conflict is recorded", "Checks not satisfied")
    pending = [
        _proposal(
            "deploy_window",
            graded_passes=2,
            # The counts meet the thresholds and the server still advises neither.
            ready="accept",
            advice_reasons=_reasons(*titles),
            conflict_with=["mem-7f3a", "mem-91c4"],
            flagged_total=2,
            checks=_checks("failed", passed=4, failed=2, unavailable=1, required=True),
        )
    ]
    rows = {"id-of-deploy_window": _read("deploy_window")}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    code, out, err = _run(capsys, "show", "deploy_window")
    assert (code, err) == (0, "")
    assert _head(out) == [
        "deploy_window",
        "  proposer        process:release-bot",
        "  proposed        2027-01-12 09:00:00.000 (3d ago)",
        "  graded runs     2 pass, 0 fail (runs that started after this text was written)",
        "  advice          -",
        # The reasons in the server's order, each by its title.
        "    Meets the evidence thresholds",
        "    A conflict is recorded",
        "    Checks not satisfied",
        "  contradicts     2 rows: mem-7f3a, mem-91c4",
        "    read one with: loom call memory.get_by_id memory_id=mem-7f3a",
        "  checks          refunds revision 3: failed; 4 passed, 2 failed, 1 unavailable; required",
        # The hash stays the last line above the text.
        f"  content_sha256  {READ}",
    ]


def test_show_cuts_the_contradicted_ids_at_five_and_prints_the_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = [f"mem-{n}" for n in range(7)]
    pending = [
        _proposal("deploy_window", conflict_with=ids, flagged_total=7),
        _proposal("standup_time", conflict_with=["mem-only"], flagged_total=1),
        _proposal("pager_rota", conflict_with=ids[:5], flagged_total=5),
    ]
    rows = {f"id-of-{p['memory_key']}": _read(p["memory_key"]) for p in pending}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    _, out, _ = _run(capsys, "show", "deploy_window")
    assert _head(out)[5:7] == [
        "  contradicts     7 rows: mem-0, mem-1, mem-2, mem-3, mem-4 and 2 more",
        "    read one with: loom call memory.get_by_id memory_id=mem-0",
    ]
    assert "mem-5" not in out and "mem-6" not in out
    _, out, _ = _run(capsys, "show", "standup_time")
    assert _head(out)[5:7] == [
        "  contradicts     1 row: mem-only",
        "    read one with: loom call memory.get_by_id memory_id=mem-only",
    ]
    # Five ids are all printed, with nothing after them.
    _, out, _ = _run(capsys, "show", "pager_rota")
    assert _head(out)[5] == "  contradicts     5 rows: mem-0, mem-1, mem-2, mem-3, mem-4"


# Two rows a keep replaces, a third only an edit replaces, and another writer's row.
_OLD, _SECRET, _PINNED, _THEIRS = "mem-old", "mem-secret", "mem-pinned", "mem-theirs"
_LEGEND = (
    "undecided: put forward, never decided; said=assistant: said by the assistant, "
    "adopted by no user turn; lines marked undecided are not rules: ask the user before "
    "acting on one."
)


def _capture(key: str, **more: Any) -> dict[str, Any]:
    """A session memory, in a namespace that is the caller's own, whose keep replaces
    `_OLD` and `_SECRET`, leaves `_PINNED` beside it, and flags `_PINNED` and `_THEIRS`;
    `replaces_total` counts two more rows the listing does not name."""
    replaced = [
        ReplacedMemory(memory_id=_OLD, content_sha256=LISTED, value_preview="Deploys on Monday"),
        ReplacedMemory(memory_id=_SECRET),
        ReplacedMemory(
            memory_id=_PINNED,
            content_sha256=LISTED,
            value_preview="Freeze\non Friday",
            by_edit=True,
        ),
    ]
    fields = {
        "conflict_with": [_OLD, _SECRET, _PINNED, _THEIRS],
        "replaces": [r.model_dump() for r in replaced],
        "replaces_total": 5,
        "flagged_total": 2,
        **more,
    }
    return _proposal(key, **fields)


def test_show_names_what_a_keep_replaces_apart_from_what_it_contradicts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `show` leaves out a row a keep replaces, prints the text of a row whose
    text is not served, says a row a keep leaves beside it is replaced, drops the count
    of the rows it does not name, or names a row a keep replaces as contradicted."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    rows = {"id-of-deploy_day": _read("deploy_day")}
    _wired(monkeypatch, tmp_path, _Server(pending=[_capture("deploy_day")], rows=rows))
    code, out, err = _run(capsys, "show", "deploy_day")
    assert (code, err) == (0, "")
    assert _head(out)[4:] == [
        "  advice          -",
        "  keeping         5 rows under its base key",
        f'    replaces {_OLD} "Deploys on Monday"',
        f"    replaces {_SECRET} a sensitive memory",
        f'    leaves {_PINNED} "Freeze\\non Friday" beside it, flagged: pinned, locked or a '
        "definition",
        "    and 2 more",
        # The rows a keep supersedes are not contradicted: the flagged ones are.
        f"  contradicts     2 rows: {_PINNED}, {_THEIRS}",
        f"    read one with: loom call memory.get_by_id memory_id={_PINNED}",
        "  checks          -",
        f"  content_sha256  {READ}",
    ]


def test_a_keep_that_flags_nothing_prints_no_contradiction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `show` prints a contradiction for a session memory whose keep only
    replaces its writer's rows, counts other than the server's `flagged_total`, or names
    ids that are not the flagged rows: a peer retired since, a replaced row `replaces`
    does not name, or the retired version of a row a keep leaves beside it."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    only_mine = _capture(
        "deploy_day",
        conflict_with=[_OLD],
        replaces=[ReplacedMemory(memory_id=_OLD, value_preview="Deploys on Monday").model_dump()],
        replaces_total=1,
        flagged_total=0,
    )
    shown = _head(cli_proposals.render_show(only_mine, _read("deploy_day")))
    assert shown[4:] == [
        "  advice          -",
        "  keeping         1 row under its base key",
        f'    replaces {_OLD} "Deploys on Monday"',
        "  checks          -",
        f"  content_sha256  {READ}",
    ]
    # A peer retired since is not flagged, and the answer does not say which recorded id
    # is the flagged one: the line counts the flagged row and names no id.
    retired = _proposal("standup", conflict_with=["mem-retired", _THEIRS], flagged_total=1)
    shown = _head(cli_proposals.render_show(retired, _read("standup")))
    assert shown[5:] == [
        "  contradicts     1 row",
        "  checks          -",
        f"  content_sha256  {READ}",
    ]
    # A keep that replaces six rows names five: the sixth is not printed as contradicted.
    old = [f"mem-old-{n}" for n in range(6)]
    named = [ReplacedMemory(memory_id=i, value_preview="Deploys on Monday") for i in old[:5]]
    six = _capture(
        "deploy_day",
        conflict_with=[*old, _THEIRS],
        replaces=[r.model_dump() for r in named],
        replaces_total=6,
        flagged_total=1,
    )
    shown = _head(cli_proposals.render_show(six, _read("deploy_day")))
    assert shown[-3:] == [
        "  contradicts     1 row",
        "  checks          -",
        f"  content_sha256  {READ}",
    ]
    assert "mem-old-5" not in "\n".join(shown)
    # A pinned row the keep leaves beside it, recorded under the id of a version since
    # replaced: the recorded id is not the flagged one, so neither is named.
    chained = _capture(
        "deploy_day",
        conflict_with=["mem-pinned-before"],
        replaces=[ReplacedMemory(memory_id=_PINNED, by_edit=True).model_dump()],
        replaces_total=1,
        flagged_total=1,
    )
    shown = _head(cli_proposals.render_show(chained, _read("deploy_day")))
    assert shown[-3] == "  contradicts     1 row"


def test_an_answer_without_flagged_total_counts_the_contradicted_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row from a server a release behind, which sends neither `replaces`
    nor `flagged_total`, loses its contradiction line or its count."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    older = _proposal("standup", conflict_with=["mem-1", "mem-2"])
    for field in ("replaces", "replaces_total", "flagged_total", "label"):
        del older[field]
    shown = _head(cli_proposals.render_show(older, _read("standup")))
    assert shown[4:7] == [
        "  advice          -",
        "  contradicts     2 rows: mem-1, mem-2",
        "    read one with: loom call memory.get_by_id memory_id=mem-1",
    ]


def test_show_prints_the_label_and_the_legend_once_above_the_proposals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `show` drops a proposal's label or prints it out of place, prints the
    server's legend more than once, below a proposal, or for proposals that carry no
    label."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    pending = [
        _proposal("deploy_day", label="(undecided, said=assistant)", memory_id="id-1"),
        _proposal("deploy_day", label="(undecided)", memory_id="id-2"),
        _proposal("standup", memory_id="id-3"),
    ]
    rows = {f"id-{n}": _read(p["memory_key"]) for n, p in enumerate(pending, start=1)}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows, legend=_LEGEND))
    code, out, err = _run(capsys, "show", "deploy_day")
    assert (code, err) == (0, "")
    legend, first, _, second, _ = out.split("\n\n")
    assert legend == _LEGEND
    assert first.split("\n")[3] == "  label           (undecided, said=assistant)"
    assert second.split("\n")[3] == "  label           (undecided)"
    assert out.count(_LEGEND) == 1
    # A proposal with no label prints neither a label line nor the legend.
    _, out, _ = _run(capsys, "show", "standup")
    assert "label" not in out and _LEGEND not in out
    assert _head(out)[3] == _GRADED_NONE


def test_a_row_with_no_checks_prints_a_dash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    # No suite covers the key, and the proposal contradicted nothing on trial.
    pending = [
        _proposal(
            "deploy_window",
            advice="accept",
            advice_reasons=_reasons("Meets the evidence thresholds"),
        )
    ]
    assert pending[0]["checks"] is None and pending[0]["conflict_with"] == []
    rows = {"id-of-deploy_window": _read("deploy_window")}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    _, out, _ = _run(capsys, "list")
    assert out.split("\n")[0] == (
        f"deploy_window  process:release-bot  3d  0 pass, 0 fail  accept  -  -  -  {LISTED}"
    )
    _, out, _ = _run(capsys, "show", "deploy_window")
    assert _head(out)[4:] == [
        "  advice          accept",
        "    Meets the evidence thresholds",
        "  checks          -",
        f"  content_sha256  {READ}",
    ]


def test_an_answer_without_the_fields_prints_dashes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    # A row as a server that answers none of the five fields lists it.
    row = {
        "memory_key": "deploy_window",
        "memory_id": "id-of-deploy_window",
        "content_sha256": LISTED,
        "actor": "process:release-bot",
        "created_at": "2027-01-12 09:00:00.000",
        "graded_passes": 5,
        "ready": "accept",
    }
    listing = cli_proposals.render_list({"proposals": [row], "total": 1})
    # Five graded passes and `ready` advise nothing: the command derives no advice.
    assert listing.split("\n") == [
        f"deploy_window  process:release-bot  3d  5 pass, 0 fail  -  -  -  -  {LISTED}",
        "1 pending",
    ]
    shown = cli_proposals.render_show(row, _read("deploy_window"))
    assert _head(shown)[4:] == [
        "  advice          -",
        "  checks          -",
        f"  content_sha256  {READ}",
    ]


def test_a_reason_sent_as_a_bare_code_is_printed_as_the_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    # A server that sends a reason as its code alone, or as an object with neither field.
    row = {**_proposal("deploy_window"), "advice_reasons": ["policy_ready", {}]}
    shown = cli_proposals.render_show(row, _read("deploy_window"))
    assert _head(shown)[4:] == [
        "  advice          -",
        "    policy_ready",
        "    ",
        "  checks          -",
        f"  content_sha256  {READ}",
    ]


def test_a_title_with_a_control_character_is_printed_escaped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pending = [
        _proposal(
            "deploy_window",
            advice_reasons=_reasons("Meets the\nthresholds\x1b[2J", ""),
            conflict_with=["mem-1\n  checks  forged", "mem-2\x07"],
            flagged_total=2,
            checks=_checks("missing", suite="refunds\r"),
        )
    ]
    rows = {"id-of-deploy_window": _read("deploy_window")}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    _, out, _ = _run(capsys, "show", "deploy_window")
    assert _head(out)[4:] == [
        "  advice          -",
        "    Meets the\\nthresholds\\x1b[2J",
        # A reason with no title is printed by its code.
        "    code_1",
        "  contradicts     2 rows: mem-1\\n  checks  forged, mem-2\\x07",
        "    read one with: loom call memory.get_by_id memory_id=mem-1\\n  checks  forged",
        "  checks          refunds\\r revision 3: missing; 0 passed, 0 failed, 0 unavailable",
        f"  content_sha256  {READ}",
    ]
    # An advice and a state this build has no word for are printed as sent, on one line.
    later = {"memory_key": "k", "advice": "wait\n", "checks": {"state": "queued\x1b[2J"}}
    [line, _] = cli_proposals.render_list({"proposals": [later], "total": 1}).split("\n")
    assert line.split("  ")[-4:] == ["wait\\n", "-", "queued\\x1b[2J", "-"]


def _citations(**more: Any) -> dict[str, Any]:
    """A checked proposal: two quotes found, one not found when the proposal was written,
    one whose document changed since; the caller's check read both cited documents."""
    fields: dict[str, Any] = {
        "checked": True,
        "verdict_counts": {"found": 2, "not_in_cited_revision": 1, "unchecked": 1},
        "reason_counts": {"superseded": 1},
        "note": "`found` means the words are in the cited text.",
        "documents": [
            CitedDocument(
                namespace="team", key="handbook/returns.md", revision=3, verdict="found", missed=1
            ),
            CitedDocument(
                namespace="team",
                key="handbook/refunds.md",
                revision=2,
                verdict="unchecked",
                reason="superseded",
            ),
        ],
        **more,
    }
    return ProposalCitationCheck(**fields).model_dump()


def test_the_counts_follow_the_advice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the list line lacks a count the answer carries, prints a verdict at 0,
    or prints the counts before the advice."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    found = _citations(
        verdict_counts={"found": 3, "not_in_cited_revision": 0, "unchecked": 0}, reason_counts={}
    )
    pending = [
        _proposal("returns_window", advice="accept", citation_check=_citations()),
        _proposal("refund_days", advice="reject", citation_check=found),
    ]
    _wired(monkeypatch, tmp_path, _Server(pending=pending))
    code, out, err = _run(capsys, "list")
    assert (code, err) == (0, "")
    assert out.split("\n")[:2] == [
        "returns_window  process:release-bot  3d  0 pass, 0 fail  accept  "
        f"2 found, 1 not_in_cited_revision, 1 unchecked  -  -  {LISTED}",
        "refund_days     process:release-bot  3d  0 pass, 0 fail  reject  "
        f"3 found                                        -  -  {LISTED}",
    ]


def test_show_prints_each_cited_document_and_the_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `show` lacks the counts, a reason's count, a cited document, the quotes
    of a document that were not found at the write, the namespace of a document held by
    another namespace or the server's note, prints them above the advice, or lists the
    proposal without its key, whose counts would then be the page's."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    pending = [
        _proposal(
            "returns_window",
            advice="accept",
            advice_reasons=_reasons("Meets the evidence thresholds"),
            conflict_with=["mem-7f3a"],
            flagged_total=1,
            citation_check=_citations(),
        )
    ]
    rows = {"id-of-returns_window": _read("returns_window")}
    server = _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    code, out, err = _run(capsys, "show", "returns_window")
    assert (code, err) == (0, "")
    assert _head(out)[4:] == [
        "  advice          accept",
        "    Meets the evidence thresholds",
        "  citations       2 found, 1 not_in_cited_revision, 1 unchecked (superseded 1)",
        "    handbook/returns.md @3  found, 1 not_in_cited_revision",
        "    handbook/refunds.md @2  unchecked (superseded)",
        "  note            `found` means the words are in the cited text.",
        "  contradicts     1 row: mem-7f3a",
        "    read one with: loom call memory.get_by_id memory_id=mem-7f3a",
        "  checks          -",
        f"  content_sha256  {READ}",
    ]
    assert server.sent("memory.proposals")[0]["memory_keys"] == ["returns_window"]
    # Each reason that occurred is printed with its count, in the server's order.
    both = _citations(
        verdict_counts={"found": 0, "not_in_cited_revision": 1, "unchecked": 2},
        reason_counts={"partial_word": 1, "superseded": 1, "unreadable": 1},
        documents=[],
        note="",
    )
    shown = cli_proposals.render_show(_proposal("k", citation_check=both), _read("k"))
    assert _head(shown)[4:7] == [
        "  advice          -",
        "  citations       1 not_in_cited_revision, 2 unchecked "
        "(partial_word 1, superseded 1, unreadable 1)",
        "  checks          -",
    ]
    # A document held by another namespace than the proposal's is printed with it.
    elsewhere = _citations(
        verdict_counts={"found": 1, "not_in_cited_revision": 0, "unchecked": 0},
        reason_counts={},
        documents=[
            CitedDocument(namespace="handbook", key="returns.md", revision=3, verdict="found")
        ],
        note="",
    )
    shown = cli_proposals.render_show(_proposal("k", citation_check=elsewhere), _read("k"))
    assert _head(shown)[5:7] == [
        "  citations       1 found",
        "    returns.md @3 in namespace handbook  found",
    ]


def test_a_proposal_without_citations_prints_a_dash_and_no_citation_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a proposal that cites nothing, or one listed by a server that answers
    no `citation_check`, prints a count or a citations line."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    pending = [_proposal("deploy_window")]
    assert pending[0]["citation_check"] is None
    rows = {"id-of-deploy_window": _read("deploy_window")}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    _, out, _ = _run(capsys, "list")
    line = f"deploy_window  process:release-bot  3d  0 pass, 0 fail  -  -  -  -  {LISTED}"
    assert out.split("\n")[0] == line
    _, out, _ = _run(capsys, "show", "deploy_window")
    assert "citations" not in out and "note" not in out
    # A row as a server that answers no such field lists it.
    absent = {k: v for k, v in pending[0].items() if k != "citation_check"}
    assert cli_proposals.render_list({"proposals": [absent], "total": 1}).split("\n")[0] == line
    assert "citations" not in cli_proposals.render_show(absent, _read("deploy_window"))


def test_a_proposal_not_checked_on_the_page_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a proposal whose citations no check read prints a count, a zero or a
    dash, or `show` drops the reason the server gave."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    unchecked = ProposalCitationCheck(checked=False, reason="over_budget").model_dump()
    pending = [_proposal("returns_window", citation_check=unchecked)]
    rows = {"id-of-returns_window": _read("returns_window")}
    _wired(monkeypatch, tmp_path, _Server(pending=pending, rows=rows))
    _, out, _ = _run(capsys, "list")
    assert out.split("\n")[0] == (
        f"returns_window  process:release-bot  3d  0 pass, 0 fail  -  not checked  -  -  {LISTED}"
    )
    _, out, _ = _run(capsys, "show", "returns_window")
    assert _head(out)[4:] == [
        "  advice          -",
        "  citations       not checked (over_budget)",
        "  checks          -",
        f"  content_sha256  {READ}",
    ]
    # A check that ran and counted nothing is not a row of zeros.
    empty = _citations(
        verdict_counts={"found": 0, "not_in_cited_revision": 0, "unchecked": 0},
        reason_counts={},
        documents=[],
    )
    listing = cli_proposals.render_list(
        {"proposals": [_proposal("k", citation_check=empty)], "total": 1}
    )
    assert listing.split("\n")[0].split("  ")[-4] == "not checked"


def test_a_document_key_with_a_control_character_is_printed_escaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a cited document's key, its revision, a verdict, a reason or the note
    reaches the terminal with a control character, or starts a line of its own."""
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(t=NOW).time)
    check = {
        "checked": True,
        "verdict_counts": {"found": 1, "later\n": 1},
        "reason_counts": {"superseded\x1b[2J": 1},
        "note": "The match is exact.\n  checks  forged",
        "documents": [
            {
                "key": "handbook/a.md\n  advice  accept",
                "revision": "3\r",
                "verdict": "unchecked\x07",
                "reason": "superseded\x1b[2J",
            }
        ],
    }
    row = {**_proposal("deploy_window"), "citation_check": check}
    shown = cli_proposals.render_show(row, _read("deploy_window"))
    assert _head(shown)[4:] == [
        "  advice          -",
        # A verdict this build has no word for is not among the three it counts.
        "  citations       1 found (superseded\\x1b[2J 1)",
        "    handbook/a.md\\n  advice  accept @3\\r  unchecked\\x07 (superseded\\x1b[2J)",
        "  note            The match is exact.\\n  checks  forged",
        "  checks          -",
        f"  content_sha256  {READ}",
    ]


def test_a_key_with_no_pending_proposal_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    absent = {"absent": ("not_found", "no memory holds this key")}
    pending = [_proposal("deploy_window")]
    server = _wired(monkeypatch, tmp_path, _Server(pending=pending, undecided=absent))
    code, out, err = _run(capsys, "show", "absent")
    assert (code, out) == (1, "")
    assert err == "loom proposals show: no pending proposal holds this key\n"
    # A listed row that cannot be read any more is said, and nothing is printed as it.
    code, out, err = _run(capsys, "show", "deploy_window")
    assert (code, out) == (1, "")
    assert err == "loom proposals show: the proposal could not be read; list it again\n"
    assert [op for op, _ in server.calls] == [
        "memory.proposals",
        "memory.proposals",
        "memory.get_by_id",
    ]
    # A decision prints the server's own code and reason for the key.
    for decision in ("accept", "reject"):
        code, out, err = _run(capsys, decision, "absent", "--sha256", READ, "--apply")
        assert (code, err) == (1, "")
        assert out.split("\n") == [
            f"{decision}: 0 of 1 decided",
            "  not_found (no memory holds this key): absent",
            "",
        ]


def test_a_role_below_admin_reads_the_servers_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = {
        "detail": {"code": "AUTH_INSUFFICIENT", "message": "memory.proposal_decide needs admin"}
    }
    server = _wired(monkeypatch, tmp_path, _Server(refusal=refusal))
    code, out, err = _run(capsys, "accept", "deploy_window", "--sha256", READ, "--apply")
    assert (code, out) == (1, "")
    assert err.startswith("loom proposals: ") and "needs admin" in err
    assert "private-admin-bearer" not in err
    assert len(server.calls) == 1


# What `namespace.get` answers for the registered namespace `team`: `review-policy` sends
# the owner and the tags back, and leaves every other setting to the stored row.
STORED_ROW: dict[str, Any] = {
    "found": True,
    "namespace": "team",
    "owner_email": "owner@example.com",
    "description": "what the team knows",
    "tags": ["billing", "auto-registered"],
    "visibility": "public",
    "daily_cost_cap_usd": 5.0,
}
# The row `review-policy independent` sends for it.
TURN_ON = {
    "org": "acme",
    "namespace": "team",
    "owner_email": "owner@example.com",
    "tags": ["billing", "auto-registered"],
    "review_policy": "independent",
}
COVERS = (
    "Shared-memory writes by service accounts (tokens made for agents, scripts and CI) and by "
    "Loom's own pipelines wait for a person. An agent signed in as a person writes as that "
    "person and is not covered."
)


class _Registry:
    """A deployment's `namespace.get` and `namespace.register` for one namespace. It serves
    `row` through the read's output model, reads each register through the operation's
    input model and keeps it, and answers `refusal` in place of registering."""

    def __init__(self, row: dict[str, Any], refusal: httpx.Response | None = None) -> None:
        self.row = row
        self.refusal = refusal
        self.calls: list[str] = []
        self.registered: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.calls.append(op)
        if op == "namespace.get":
            served = NamespaceGetOutput(**self.row).model_dump(mode="json", exclude_unset=True)
            return httpx.Response(200, json=served)
        assert op == "namespace.register", op
        body = json.loads(request.content)
        NamespaceRegisterInput.model_validate(body)
        self.registered.append(body)
        if self.refusal is not None:
            return self.refusal
        return httpx.Response(200, json={"registered": True, "namespace": self.row["namespace"]})


def _policy(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    return _run(capsys, "review-policy", *args)


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_review_policy_is_a_dry_run_without_apply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
) -> None:
    """Fails when `namespace.register` is called without `--apply`, when the printed row
    lacks the stored owner or tags, and when `--apply` sends another row than the one
    printed or a setting the command does not name."""
    wire = _wired(monkeypatch, tmp_path, _Registry(STORED_ROW))
    code, out, err = _policy(capsys, "independent", *flags)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "would send namespace.register",
        "  org            acme",
        "  namespace      team",
        "  owner_email    owner@example.com",
        '  tags           ["billing", "auto-registered"]',
        "  review_policy  independent",
        HINT,
        "",
    ]
    # `--json` leaves the row alone on stdout: the hint is on stderr.
    code, out, err = _policy(capsys, "independent", "--json", *flags)
    assert (code, err) == (0, HINT + "\n")
    assert json.loads(out) == TURN_ON
    # The row was read each time and nothing was written.
    assert wire.calls == ["namespace.get", "namespace.get"]
    # With `--apply` the printed row is the one sent, and no other setting goes with it.
    code, out, err = _policy(capsys, "independent", "--apply")
    assert (code, out, err) == (0, "review policy: independent\n", "")
    assert wire.calls[2:] == ["namespace.get", "namespace.register"]
    (sent,) = wire.registered
    assert {name: sent[name] for name in TURN_ON} == TURN_ON
    assert not {"description", "visibility", "daily_cost_cap_usd", "kind", "active"} & set(sent)


@pytest.mark.parametrize(
    ("stored", "line"),
    [
        ({"review_policy": "off"}, "review policy: off"),
        ({"review_policy": "independent"}, "review policy: independent"),
        # A word a newer server stored is printed as it is stored, and reads as on.
        ({"review_policy": "two_person"}, "review policy: two_person (reads as on)"),
        # A server that predates the field serves none.
        ({}, "review policy: off"),
    ],
)
def test_review_policy_prints_the_stored_rule_with_no_value(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    stored: dict[str, Any],
    line: str,
) -> None:
    """Fails when the stored rule is printed under another word, when a word the command
    does not set is printed as `independent` or without saying it reads as on, when the
    line that says who is covered is missing, and when a read writes."""
    wire = _wired(monkeypatch, tmp_path, _Registry(STORED_ROW | stored))
    code, out, err = _policy(capsys)
    assert (code, err) == (0, "")
    assert out.split("\n") == [line, COVERS, ""]
    assert wire.calls == ["namespace.get"]
    # `--json` prints the read's answer.
    code, out, err = _policy(capsys, "--json")
    assert (code, err) == (0, "")
    assert json.loads(out)["owner_email"] == "owner@example.com"
    assert json.loads(out).get("review_policy") == stored.get("review_policy")
    assert wire.registered == []


def test_review_policy_of_a_namespace_with_no_row_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a namespace with no row is read as `off`, or is sent a row."""
    wire = _wired(monkeypatch, tmp_path, _Registry({"found": False, "namespace": "team"}))
    for args in ((), ("independent", "--apply")):
        code, out, err = _policy(capsys, *args)
        assert (code, out) == (1, "")
        assert err == "loom proposals: namespace team is not registered\n"
    assert wire.calls == ["namespace.get", "namespace.get"]
    # A word outside the two the operation takes is refused before any call.
    with pytest.raises(SystemExit) as refused:
        cli.main(["proposals", "review-policy", "--namespace", "team", "two_person", "--apply"])
    assert refused.value.code == 2
    assert len(wire.calls) == 2


@pytest.mark.parametrize(
    ("status", "detail", "said"),
    [
        (
            403,
            {
                "code": "AUTH_INSUFFICIENT",
                "message": "Only a person can change a namespace's review policy.",
            },
            [
                "loom proposals: [AUTH_INSUFFICIENT] Only a person can change a namespace's "
                "review policy."
            ],
        ),
        (
            422,
            {
                "code": "VALIDATION_FAILED",
                "message": "Sign in to change a namespace's review policy.",
                "reason": "signed_out",
            },
            [
                "loom proposals: [VALIDATION_FAILED] Sign in to change a namespace's review "
                "policy.",
                "  reason: signed_out",
            ],
        ),
        (
            503,
            {
                "code": "OVERLOADED",
                "message": "not every replica enforces the review policy; retry after the rollout",
                "retry_after_s": 30,
            },
            [
                "loom proposals: [OVERLOADED] not every replica enforces the review policy; "
                "retry after the rollout"
            ],
        ),
    ],
)
def test_review_policy_prints_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: int,
    detail: dict[str, Any],
    said: list[str],
) -> None:
    """Fails when a refused change exits 0, prints the rule as set, or loses the server's
    code or words, and when the 503 of a rollout is sent again: the wait it names is 30
    seconds, and the command is run again once the rollout is done."""
    refusal = httpx.Response(status, headers={"Retry-After": "30"}, json={"detail": detail})
    wire = _wired(monkeypatch, tmp_path, _Registry(STORED_ROW, refusal))
    code, out, err = _policy(capsys, "independent", "--apply")
    assert (code, out) == (1, "")
    assert err.split("\n") == [*said, ""]
    assert "private-admin-bearer" not in err
    assert wire.calls == ["namespace.get", "namespace.register"]


def test_review_policy_help_says_who_is_covered(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when `loom proposals review-policy --help` or the module's docstring lacks the
    sentence that says which writers the rule covers, or an example of reading the rule
    and of turning it on, and when the dashboard's control says another sentence."""
    with pytest.raises(SystemExit) as shown:
        cli.main(["proposals", "review-policy", "--help"])
    assert shown.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    documented = " ".join((cli_proposals.__doc__ or "").split())
    for text in (said, documented):
        assert COVERS in text
        # The read example, then the turn-on: the first is a prefix of the second, so
        # only the pair shows that both are there.
        assert (
            "loom proposals review-policy --namespace team "
            "loom proposals review-policy --namespace team independent --apply"
        ) in text
    assert cli_proposals.REVIEW_COVERS == COVERS
    assert (cli_proposals.NAMESPACE_GET_OP, cli_proposals.REGISTER_OP) == (
        "namespace.get",
        "namespace.register",
    )
    control = (
        Path(__file__).resolve().parents[2] / "frontend/src/flows/NamespacePolicyControls.tsx"
    ).read_text(encoding="utf-8")
    assert COVERS in control
