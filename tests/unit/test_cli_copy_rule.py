"""`loom copy-rule run` (the Python SDK's command): a preview by default, a run with
`--apply`, sent with the revision only when one is named, and what the command prints
and exits with for a service account's recorded run."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from tests.unit.test_cli_curator import _wired

ANSWER: dict[str, Any] = {
    "rule_id": "runbooks",
    "revision": 3,
    "from_namespace": "alice-notes",
    "conditions_sha256": "ab" * 32,
    "matched": 3,
    "would_apply": 1,
    "noop": 1,
    "refused": 1,
    "already_copied": 0,
    "truncated": False,
    "reasons": {"pending": 1, "removed": 1},
    "rows": [
        {"memory_key": "runbook/deploy", "status": "would_apply", "reason": ""},
        {"memory_key": "runbook/pager", "status": "noop", "reason": "pending"},
        {"memory_key": "runbook/old\nline", "status": "refused", "reason": "removed"},
    ],
    "dry_run": True,
    "applied": 0,
    "failed": 0,
    "pending": 1,
}


class _Wire:
    """A server that answers every `memory.copy_rule.run` with one reply and keeps the
    bodies it was sent."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/memory.copy_rule.run"
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, json=self.reply)


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    argv = ["copy-rule", "run", "runbooks", "--namespace", "team", "--org", "acme", *args]
    code = cli.main(argv)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_apply_without_revision_is_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The server decides who runs without a revision: the command sends the run and
    leaves `revision` out of the body, never as a null the server would read as sent."""
    wire = _wired(monkeypatch, tmp_path, _Wire({**ANSWER, "dry_run": False}))
    code, _, err = _run(capsys, "--apply")
    assert (code, err) == (0, "")
    [body] = wire.bodies
    assert (body["rule_id"], body["dry_run"], "revision" in body) == ("runbooks", False, False)
    # With the revision the same command sends it.
    code, _, err = _run(capsys, "--apply", "--revision", "3")
    assert (code, err) == (0, "")
    body = wire.bodies[-1]
    assert (body["rule_id"], body["dry_run"], body["revision"]) == ("runbooks", False, 3)
    assert (body["org"], body["namespace"]) == ("acme", "team")


def test_the_servers_refusal_of_a_run_is_printed_as_worded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    message = "a run names the revision it previewed: preview the rule and send its `revision`"

    def refuses(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422, json={"detail": {"code": "VALIDATION_FAILED", "message": message}}
        )

    _wired(monkeypatch, tmp_path, refuses)
    code, out, err = _run(capsys, "--apply")
    assert (code, out) == (1, "")
    assert message in err


# What a service account that does not read the source is answered for a run it asked for.
WITHHELD: dict[str, Any] = {
    **ANSWER,
    **dict.fromkeys(
        ("matched", "would_apply", "noop", "refused", "already_copied", "truncated", "reasons")
    ),
    "source_counts": "withheld",
    "rows": [{"memory_key": "runbook/deploy", "status": "applied", "reason": ""}],
    "dry_run": False,
    "applied": 1,
    "outcome": "ran",
    "reason": None,
}


def test_cli_prints_withheld_not_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A count the server withheld is not printed, least of all as 0: a scheduler's log
    that read "0 matched" would say the rule selects nothing."""
    _wired(monkeypatch, tmp_path, _Wire(WITHHELD))
    code, out, err = _run(capsys, "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "copy rule runbooks revision 3, from alice-notes: run, source counts withheld",
        "applied 1, failed 0; 1 undecided before this call",
        "outcome: ran",
        "  applied: runbook/deploy",
        "",
    ]
    for word in ("matched", "would_apply", "noop", "refused", "already_copied", "None"):
        assert word not in out


def test_a_refused_outcome_exits_1_with_the_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run recorded `refused` or `failed` answers 200: the command still fails, with
    the answer on stderr, so a scheduled job that proposed nothing does not pass."""
    recorded = {
        **ANSWER,
        "matched": 0,
        "would_apply": 0,
        "noop": 0,
        "refused": 0,
        "reasons": {},
        "rows": [],
        "dry_run": False,
        "pending": 0,
        "source_counts": "served",
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(recorded))
    for outcome, reason in (("refused", "owner_lost_access"), ("failed", "standing_unverified")):
        wire.reply = {**recorded, "outcome": outcome, "reason": reason}
        code, out, err = _run(capsys, "--apply")
        assert (code, out) == (1, "")
        assert "copy rule runbooks revision 3, from alice-notes: run, 0 matched" in err
        assert f"outcome: {outcome} ({reason})" in err
    # A withheld reason prints the outcome alone; `waiting` and `ran` exit 0.
    wire.reply = {**WITHHELD, "applied": 0, "rows": [], "outcome": "refused"}
    code, _, err = _run(capsys, "--apply")
    assert code == 1 and err.rstrip().endswith("outcome: refused")
    wire.reply = {**recorded, "outcome": "waiting", "reason": "deferred", "pending": 25}
    code, out, err = _run(capsys, "--apply")
    assert (code, err) == (0, "")
    assert "outcome: waiting (deferred)" in out


def test_the_default_is_a_preview_that_prints_the_counts_and_the_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys)
    assert (code, err) == (0, "")
    [body] = wire.bodies
    assert body["dry_run"] is True and "revision" not in body
    assert out.split("\n") == [
        "copy rule runbooks revision 3, from alice-notes: preview, 3 matched",
        "would_apply 1, applied 0, failed 0, noop 1, refused 1, already_copied 0; "
        "1 undecided before this call",
        "reasons: pending 1, removed 1",
        "  would_apply: runbook/deploy",
        "  noop (pending): runbook/pager",
        # A key is its writer's text: a line break in it stays on the row's line.
        "  refused (removed): runbook/old\\nline",
        "dry run: nothing was sent; re-run with --apply to send it, with --revision 3",
        "",
    ]


RULE: dict[str, Any] = {
    "rule_id": "runbooks",
    "from_namespace": "alice-notes",
    "conditions": {"tags_all": ["runbook"], "key_prefix": "runbook/"},
    "enabled": True,
    "revision": 3,
    "owner": "alice",
    "schedule": None,
    "executed_as": "copy_rule:runbooks@3",
}
SCHEDULE = {"every_hours": 24, "revision": 3, "consented_at": "2030-01-02T03:04:05", "live": True}


class _Rules:
    """A server that lists `rules` and answers every save with `saved`, keeping each
    op and body it was sent."""

    def __init__(self, rules: list[dict[str, Any]], saved: Any = None, status: int = 200) -> None:
        self.rules, self.saved, self.status = rules, saved, status
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.sent.append((op, json.loads(request.content)))
        if op == "memory.copy_rule.list":
            return httpx.Response(200, json={"rules": self.rules})
        assert op == "memory.copy_rule.set"
        return httpx.Response(self.status, json=self.saved)

    def now(self, rules: list[dict[str, Any]], saved: Any = None, status: int = 200) -> None:
        """Serve other rules and another answer to a save, with nothing sent yet."""
        self.rules, self.saved, self.status = rules, saved, status
        self.sent.clear()


def _copy_rule(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["copy-rule", *args, "--namespace", "team", "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_schedule_reads_the_rule_and_saves_it_with_the_schedule(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    saved = {"rule": {**RULE, "schedule": SCHEDULE}, "revised": False}
    wire = _wired(monkeypatch, tmp_path, _Rules([RULE], saved))
    code, out, err = _copy_rule(capsys, "schedule", "runbooks", "--every", "1d", "--revision", "3")
    assert (code, err) == (0, "")
    assert out == "copy rule runbooks revision 3: every 24h, consented 2030-01-02T03:04:05, live\n"
    (read_op, read), (save_op, sent) = wire.sent
    assert (read_op, read["rule_id"]) == ("memory.copy_rule.list", "runbooks")
    assert save_op == "memory.copy_rule.set"
    # The stored rule goes back whole, so the save changes the schedule alone.
    assert {k: sent[k] for k in sent if k not in read} == {
        "from_namespace": "alice-notes",
        "conditions": RULE["conditions"],
        "enabled": True,
        "schedule_hours": 24,
        "schedule_revision": 3,
    }
    assert (sent["org"], sent["namespace"], sent["rule_id"]) == ("acme", "team", "runbooks")

    # A paused rule keeps `enabled: false` in the body and reads as not live.
    paused = {**RULE, "enabled": False}
    wire.now([paused], {"rule": {**paused, "schedule": {**SCHEDULE, "live": False}}})
    code, out, _ = _copy_rule(capsys, "schedule", "runbooks", "--every", "24h", "--revision", "3")
    assert code == 0 and out.endswith(", not live: the rule is paused\n")
    assert wire.sent[1][1]["enabled"] is False

    # A rule the namespace does not hold sends no save.
    wire.now([])
    code, out, err = _copy_rule(capsys, "schedule", "runbooks", "--every", "1d", "--revision", "3")
    assert (code, out) == (1, "") and "no copy rule runbooks in team" in err
    assert [op for op, _ in wire.sent] == ["memory.copy_rule.list"]

    # A refusal is printed as the server words it.
    words = "the rule is at revision 3: preview that revision and consent to it"
    refusal = {"detail": {"code": "PRECONDITION_FAILED", "message": words}}
    wire.now([RULE], refusal, status=409)
    code, out, err = _copy_rule(capsys, "schedule", "runbooks", "--every", "1d", "--revision", "2")
    assert (code, out) == (1, "") and words in err


def test_off_sends_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Rules([RULE], {"rule": RULE, "revised": False}))
    code, out, err = _copy_rule(capsys, "schedule", "runbooks", "--off")
    assert (code, err, out) == (0, "", "copy rule runbooks revision 3: no schedule\n")
    sent = wire.sent[1][1]
    assert sent["schedule_hours"] == 0 and "schedule_revision" not in sent
    assert (sent["conditions"], sent["enabled"]) == (RULE["conditions"], True)
    # `--off` beside an interval or a revision sends nothing.
    for extra in (["--every", "1d"], ["--revision", "3"]):
        wire.sent.clear()
        code, _, err = _copy_rule(capsys, "schedule", "runbooks", "--off", *extra)
        assert code == 1 and "--off takes neither" in err and wire.sent == []


def test_every_without_a_revision_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Rules([RULE], {"rule": RULE, "revised": False}))
    code, out, err = _copy_rule(capsys, "schedule", "runbooks", "--every", "1d")
    assert (code, out) == (1, "")
    assert "--every needs --revision: preview the rule first" in err
    code, out, err = _copy_rule(capsys, "schedule", "runbooks")
    assert (code, out) == (1, "") and "--every" in err and "--off" in err
    assert wire.sent == []


def test_every_takes_hours_or_days_up_to_30_days(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from loom.cli_copy_rule import every_hours

    assert [every_hours(t) for t in ("1h", "720h", "1d", "30d", "7d")] == [1, 720, 24, 720, 168]
    wire = _wired(monkeypatch, tmp_path, _Rules([RULE], {"rule": RULE, "revised": False}))
    for bad in ("0h", "721h", "31d", "0d", "24", "1.5h", "1w", "h", "-1h", " 1h", "1H", ""):
        with pytest.raises(ValueError, match="1h to 720h or 1d to 30d"):
            every_hours(bad)
        code, _, err = _copy_rule(
            capsys, "schedule", "runbooks", f"--every={bad}", "--revision", "3"
        )
        assert code == 1 and "1h to 720h or 1d to 30d" in err, bad
    assert wire.sent == []


def test_list_prints_the_schedule(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rules = [
        {**RULE, "rule_id": "a-paused", "enabled": False, "schedule": {**SCHEDULE, "live": False}},
        {**RULE, "owner": "ali\nce"},
        {**RULE, "rule_id": "scheduled", "schedule": SCHEDULE},
    ]
    wire = _wired(monkeypatch, tmp_path, _Rules(rules))
    code, out, err = _copy_rule(capsys, "list")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "a-paused revision 3, from alice-notes, paused, owner alice; "
        "schedule: every 24h for revision 3, consented 2030-01-02T03:04:05, not live; never run",
        # A rule's text stays on its line.
        "runbooks revision 3, from alice-notes, enabled, owner ali\\nce; schedule: none; never run",
        "scheduled revision 3, from alice-notes, enabled, owner alice; "
        "schedule: every 24h for revision 3, consented 2030-01-02T03:04:05, live; never run",
        "",
    ]
    [(op, sent)] = wire.sent
    assert (op, sent["namespace"]) == ("memory.copy_rule.list", "team") and "rule_id" not in sent
    code, out, _ = _copy_rule(capsys, "list", "--json")
    assert code == 0 and json.loads(out) == {"rules": rules}
    # A namespace with no rule prints nothing.
    wire.now([])
    assert _copy_rule(capsys, "list") == (0, "", "")


LAST_RUN: dict[str, Any] = {
    "revision": 3,
    "trigger": "schedule",
    "started_at": "2030-01-03T03:04:05",
    "finished_at": "2030-01-03T03:04:09",
    "outcome": "ran",
    "reason": "",
    "applied": 2,
    "failed": 1,
    "pending": 5,
}
_HEAD = "revision 3, from alice-notes, enabled, owner alice; "
_LIVE = "schedule: every 24h for revision 3, consented 2030-01-02T03:04:05, live; "


def test_list_prints_the_last_run_and_the_next_due(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = {**LAST_RUN, "outcome": "refused", "reason": "restricted", "applied": 0, "failed": 0}
    rules = [
        {**RULE, "rule_id": "a-ran", "schedule": SCHEDULE, "last_run": LAST_RUN}
        | {"next_due": "2030-01-04T03:04:05"},
        # A scheduled rule that never ran is due at its consent.
        {**RULE, "rule_id": "b-never", "schedule": SCHEDULE, "last_run": None}
        | {"next_due": "2030-01-02T03:04:05"},
        # No live schedule: the last run is printed and no due time.
        {**RULE, "rule_id": "c-refused", "last_run": refused, "next_due": None},
        {**RULE, "rule_id": "d-never", "last_run": None, "next_due": None},
    ]
    _wired(monkeypatch, tmp_path, _Rules(rules))
    code, out, err = _copy_rule(capsys, "list")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"a-ran {_HEAD}{_LIVE}"
        "last run 2030-01-03T03:04:05 ran: proposed 2, failed 1, 5 undecided; "
        "next due 2030-01-04T03:04:05",
        f"b-never {_HEAD}{_LIVE}never run; next due 2030-01-02T03:04:05",
        f"c-refused {_HEAD}schedule: none; "
        "last run 2030-01-03T03:04:05 refused (restricted): proposed 0, failed 0, 5 undecided",
        f"d-never {_HEAD}schedule: none; never run",
        "",
    ]
    code, out, _ = _copy_rule(capsys, "list", "--json")
    assert code == 0 and json.loads(out) == {"rules": rules}


def test_list_prints_no_reason_the_server_withheld(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    withheld = {**LAST_RUN, "outcome": "refused", "reason": None, "applied": 0, "failed": 0}
    # A code is the server's text: it stays on its line.
    odd = {**withheld, "reason": "restric\nted"}
    rules = [
        {**RULE, "last_run": withheld, "next_due": None},
        {**RULE, "rule_id": "served", "last_run": odd, "next_due": None},
    ]
    _wired(monkeypatch, tmp_path, _Rules(rules))
    code, out, err = _copy_rule(capsys, "list")
    assert (code, err) == (0, "")
    counts = ": proposed 0, failed 0, 5 undecided"
    assert out.split("\n") == [
        f"runbooks {_HEAD}schedule: none; last run 2030-01-03T03:04:05 refused{counts}",
        f"served {_HEAD}schedule: none; "
        f"last run 2030-01-03T03:04:05 refused (restric\\nted){counts}",
        "",
    ]


def test_schedule_against_a_server_that_ignores_the_fields_fails_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    older = {k: v for k, v in RULE.items() if k not in ("schedule", "executed_as")}
    ignored = ["schedule_hours", "schedule_revision"]
    saved = {"rule": older, "revised": False, "ignored_args": ignored}
    wire = _wired(monkeypatch, tmp_path, _Rules([older], saved))
    code, out, err = _copy_rule(capsys, "schedule", "runbooks", "--every", "1d", "--revision", "3")
    assert (code, out) == (1, "")
    assert "this server does not store copy rule schedules: nothing was scheduled" in err
    # The body was the stored rule, so nothing else changed.
    sent = wire.sent[1][1]
    assert (sent["conditions"], sent["enabled"]) == (older["conditions"], older["enabled"])
