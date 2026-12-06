"""`loom proposals` (the Python SDK's command): `list` prints a namespace's pending
proposals, `show` prints one key's proposals whole with the hash of that read, and
`accept` and `reject` decide the keys named on the command line or in a batch file, each
with the hash given for it.

These tests fail when a key is sent without a hash, when a run without `--apply`
decides, when a key left undecided exits 0 or loses its code, when a batch sends a key
its file does not name, a call above the operation's cap or the keys out of file order,
when a batch with a malformed line sends its good lines, when `show` prints the listed
hash in place of the hash of the full read, and when the listing prints a hash for a
row the server lists none for.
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

from server.cli.login import SDK_COMMANDS
from server.memory.api.models_crud import MemoryGetByIdInput
from server.memory.api.models_proposals import (
    MemoryProposal,
    MemoryProposalDecideInput,
    MemoryProposalDecideOutput,
    MemoryProposalDecision,
    MemoryProposalsInput,
    MemoryProposalsOutput,
)
from tests.unit.clock_fake import ManualClock
from tests.unit.test_cli_curator import _wired

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2027, 1, 15, 12, tzinfo=UTC).timestamp()
LISTED = "a1" * 32
READ = "b2" * 32
HINT = "dry run: nothing was sent; re-run with --apply to send it"
STATUS = {"accept": "active", "reject": "rejected"}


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
    `undecided`, which map to the code and reason it answers. Each body is read through
    the operation's input model and kept."""

    def __init__(
        self,
        pending: list[dict[str, Any]] | None = None,
        rows: dict[str, dict[str, Any]] | None = None,
        undecided: dict[str, tuple[str, str]] | None = None,
        refusal: dict[str, Any] | None = None,
    ) -> None:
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
            answer = MemoryProposalsOutput(
                proposals=[MemoryProposal(**p) for p in listed[: asked.limit]], total=len(listed)
            )
            return httpx.Response(200, json=answer.model_dump(mode="json"))
        if op == "memory.get_by_id":
            read = MemoryGetByIdInput.model_validate(body)
            return httpx.Response(200, json=self.rows.get(read.memory_id, {"found": False}))
        assert op == "memory.proposal_decide", op
        decision = MemoryProposalDecideInput.model_validate(body)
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


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["proposals", *args, "--namespace", "team", "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_the_command_is_in_both_command_lists_and_the_cap_is_the_operations() -> None:
    assert "proposals" in cli.COMMANDS and "proposals" in SDK_COMMANDS
    (cap,) = (
        m.max_length
        for m in MemoryProposalDecideInput.model_fields["memory_keys"].metadata
        if isinstance(m, MaxLen)
    )
    assert cli_proposals.MAX_KEYS_PER_CALL == cap
    # The help and the feature page state the same number.
    page = (ROOT / "docs/features/memory/writing.md").read_text(encoding="utf-8")
    assert f"calls of at most {cap} keys" in cli_proposals.__doc__
    assert f"calls of at most {cap} keys" in page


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
    assert server.calls == []
    with pytest.raises(SystemExit) as refused:
        cli.main(["proposals", "reject", "k", "--sha256", READ, "--apply", "--dry-run"])
    assert refused.value.code == 2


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
    answer = json.loads(out)
    assert answer["decided"] == 1
    assert [(r["memory_key"], r["decided"], r["code"]) for r in answer["results"]] == [
        ("deploy_window", True, ""),
        ("standup\ntime", False, "changed"),
    ]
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


def test_a_batch_is_sent_in_file_order_in_calls_no_larger_than_the_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cap = cli_proposals.MAX_KEYS_PER_CALL
    keys = [f"key-{n:04d}" for n in range(cap + 3)]
    server = _wired(monkeypatch, tmp_path, _Server(undecided={keys[-1]: ("not_found", "")}))
    batch = tmp_path / "batch.jsonl"
    batch.write_text("".join(json.dumps({"key": k, "sha256": READ}) + "\n" for k in keys))
    code, out, _ = _run(capsys, "reject", "--from", str(batch), "--apply")
    first, second = server.sent("memory.proposal_decide")
    assert first["memory_keys"] == keys[:cap] and second["memory_keys"] == keys[cap:]
    assert list(first["approved_sha256"]) == keys[:cap]
    assert list(second["approved_sha256"]) == keys[cap:]
    # The key the second call left undecided decides the exit status of the whole batch.
    assert code == 1 and out.startswith(f"reject: {cap + 2} of {cap + 3} decided\n")
    assert out.rstrip("\n").split("\n")[-1] == f"  not_found: {keys[-1]}"


def test_a_call_that_fails_leaves_the_earlier_calls_answers_on_the_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cap = cli_proposals.MAX_KEYS_PER_CALL
    keys = [f"key-{n:04d}" for n in range(cap + 1)]
    server = _Server()

    def second_call_refused(request: httpx.Request) -> httpx.Response:
        if len(server.calls) == 1:
            server.refusal = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "needs admin"}}
        return server(request)

    _wired(monkeypatch, tmp_path, second_call_refused)
    batch = tmp_path / "batch.jsonl"
    batch.write_text("".join(json.dumps({"key": k, "sha256": READ}) + "\n" for k in keys))
    code, out, err = _run(capsys, "reject", "--from", str(batch), "--apply")
    # The first call's keys were decided: their lines are printed before the refusal.
    assert code == 1 and err.startswith("loom proposals: ")
    lines = out.rstrip("\n").split("\n")
    assert lines[0] == f"reject: {cap} of {cap + 1} decided"
    assert lines[1:] == [f"  rejected: {k}" for k in keys[:cap]]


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
        f"deploy_window  process:release-bot      3d  2 pass, 1 fail  {LISTED}",
        "pager_secret   human:alice@example.com  4h  0 pass, 0 fail",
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
    assert out.split("\n")[-2] == "1 of 2 pending"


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
        "  graded runs     2 pass, 0 fail",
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
