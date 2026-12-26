"""`loom knowledge source import-archive`: what it checks before it uploads, how it splits
and sends an export, how it follows and words a job, the name it asks for before a confirm
or an undo, and its exit codes. The server is a fake that answers each request by its op
and mode."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from server.cli import knowledge_source as source_cli
from server.cli import knowledge_source_archive as archive_cli
from server.cli._client import not_applied_line
from server.knowledge.domain.archive_jobs import ARCHIVE_WORDS
from tests.unit.slack_archive_fake import split

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "frontend" / "src" / "flows" / "archiveImport.fixture.json"
SERVER = "http://loom.example"
SCOPE = ["--server-url", SERVER, "--org", "acme", "--namespace", "eng", "--name", "chat"]
JOB = "ai_" + "a" * 24
NEWER = "ai_" + "b" * 24
SHA = "5" * 64
EXPIRES = "2026-12-21T10:00:00+00:00"
STARTS = "2026-12-20T09:02:00+00:00"
LIMITS = (
    422,
    {
        "detail": {
            "code": "MODE_REQUIRED",
            "message": "a dry run needs upload_ids",
            "max_bytes": 20 * 2**30,
            "max_parts": 1024,
        }
    },
)
COUNTS: dict[str, Any] = {
    "channels_found": 3,
    "channels_importable": 1,
    "messages": 900,
    "threads": 40,
    "documents": 60,
    "documents_held_live": 5,
    "days_total": 40,
    "days_read": 40,
    "skipped": {"live_window": 300, "opted_out": 20, "source_full": 7, "org_full": 4},
    "not_read": {"not_read_live": 12, "conversation_not_read": 30},
    "by_channel": [
        {"channel_id": "C0DESIGN01", "name": "design", "reason": "", "messages": 900},
        {
            "channel_id": "C0RANDOM01",
            "name": "random",
            "reason": "not_read_live",
            "live_status": "not_held",
            "days": 12,
        },
    ],
}
BUSY = (
    503,
    {
        "detail": {
            "code": "OVERLOADED",
            "message": "this org runs its limit of archive imports; try again once one ends",
            "reason": "busy",
            "retry_after_s": 60,
        }
    },
)


def job(state: str, job_id: str = JOB, **fields: Any) -> dict[str, Any]:
    """A job as inspect and the op answer it; every field not named is the default."""
    base: dict[str, Any] = {
        "job_id": job_id,
        "state": state,
        "error": "",
        "error_reason": "",
        "paused_reason": "",
        "preview": None,
        "preview_sha256": "",
        "preview_expires_at": "",
        "counts": {},
        "undo": None,
    }
    return base | fields


def previewed(job_id: str = JOB, **fields: Any) -> dict[str, Any]:
    ready = {"preview": COUNTS, "preview_sha256": SHA, "preview_expires_at": EXPIRES}
    return job("previewed", job_id, counts=COUNTS, **(ready | fields))


def listing(*jobs: dict[str, Any], kind: str = "slack") -> tuple[int, dict[str, Any]]:
    return 200, {"name": "chat", "kind": kind, "archive_imports": list(jobs)}


def answered(j: dict[str, Any], starts_after: str = "", **more: Any) -> tuple[int, dict[str, Any]]:
    return 200, {"name": "chat", "job": j, "starts_after": starts_after, **more}


def _mode(body: dict[str, Any]) -> str:
    if body.get("undo_job"):
        return "undo_dry_run" if body.get("dry_run") else "undo"
    if body.get("cancel_job"):
        return "cancel"
    if body.get("confirm") or body.get("preview_sha256"):
        return "confirm"
    return "dry_run" if body.get("upload_ids") else "probe"


def _next(queue: list[Any]) -> Any:
    """The queue's next answer; its last one answers every later request."""
    return queue.pop(0) if len(queue) > 1 else queue[0]


@dataclass
class Server:
    """Answers inspect from `inspects` and the op by its mode from `replies`, each queue's
    last answer repeated; a part from `uploads`, then 201 with its hash."""

    inspects: list[Any] = field(default_factory=lambda: [listing()])
    replies: dict[str, list[Any]] = field(default_factory=dict)
    uploads: list[Any] = field(default_factory=list)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    parts: list[dict[str, Any]] = field(default_factory=list)
    waits: list[float] = field(default_factory=list)
    terminal: bool = False
    interrupt_at: int = 0  # the wait that raises KeyboardInterrupt, from 1; 0 for none

    def post_op(
        self, base: str, op: str, body: dict[str, Any], token: str, timeout: float = 90.0
    ) -> tuple[int, dict[str, Any]]:
        assert base == SERVER and token == "tok"
        self.calls.append((op, body))
        if op == archive_cli.INSPECT:
            return _next(self.inspects)
        return _next(self.replies[_mode(body)])

    def post_bytes(
        self, url: str, data: bytes, token: str, timeout: float = 90.0
    ) -> tuple[int, dict[str, Any]]:
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        sha = hashlib.sha256(data).hexdigest()
        self.parts.append(
            {"path": urlsplit(url).path, "query": query, "sha": sha, "size": len(data)}
        )
        if self.uploads:
            return self.uploads.pop(0)
        return 201, {
            "upload_id": f"0000000{len(self.parts)}-0000-4000-8000-000000000000",
            "sha256": sha,
        }

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        if len(self.waits) == self.interrupt_at:
            raise KeyboardInterrupt

    def ops(self) -> list[str]:
        """Each request in order: inspect, or the op's mode."""
        return ["inspect" if op == archive_cli.INSPECT else _mode(body) for op, body in self.calls]

    def sent(self, mode: str) -> list[dict[str, Any]]:
        return [b for op, b in self.calls if op == archive_cli.OP and _mode(b) == mode]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Server:
    fake = Server()
    monkeypatch.setattr(source_cli, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(source_cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(archive_cli, "post_op", fake.post_op)
    monkeypatch.setattr(archive_cli, "post_bytes", fake.post_bytes)
    monkeypatch.setattr(archive_cli, "sleep", fake.sleep)
    monkeypatch.setattr(archive_cli, "_on_terminal", lambda: fake.terminal)
    # Small parts, so a test's export is a few kilobytes.
    monkeypatch.setattr(archive_cli, "ARCHIVE_PART_BYTES", 1024)
    return fake


@pytest.fixture
def export(tmp_path: Path) -> Path:
    path = tmp_path / "acme-export.zip"
    path.write_bytes(bytes(range(256)) * 10)  # 2,560 bytes: three parts of 1 KiB
    return path


def run(*argv: str) -> int:
    """The exit status of `loom knowledge source import-archive <scope> <argv>`."""
    parser = argparse.ArgumentParser()
    source_cli.register_knowledge_source_cli(parser.add_subparsers())
    args = parser.parse_args(["source", "import-archive", *SCOPE, *argv])
    return int(args.func(args))


def importing(server: Server, *previews: tuple[int, dict[str, Any]]) -> None:
    """An import's answers: a source with no job, its limits, the dry run's job, then the
    inspect answers `previews` of the job."""
    server.inspects = [listing(), *previews]
    server.replies.setdefault("probe", [LIMITS])
    server.replies.setdefault("dry_run", [answered(job("previewing"))])


def command(*after: str) -> str:
    """A printed command on the source, with the run's server and org."""
    words = ["loom knowledge source import-archive --namespace eng --name chat"]
    return " ".join([*words, "--server-url", SERVER, "--org", "acme", *after])


INSPECT_CMD = (
    f"loom knowledge source inspect --namespace eng --name chat --server-url {SERVER} --org acme"
)


# ---- before anything is uploaded --------------------------------------------------------


def test_the_archive_is_split_and_each_part_uploaded_with_its_hash(
    monkeypatch: pytest.MonkeyPatch, server: Server, tmp_path: Path
) -> None:
    """Fails when a 70 MiB export is not sent as three parts of at most 32 MiB in order,
    each named for its place and sent with its SHA-256, or when the dry run does not name
    the three uploads in that order."""
    monkeypatch.setattr(archive_cli, "ARCHIVE_PART_BYTES", 32 * 2**20)
    path = tmp_path / "acme-export.zip"
    with path.open("wb") as f:
        f.truncate(70 * 2**20)
    importing(server, listing(previewed()))
    assert run(str(path), "--dry-run") == 0
    expected = [hashlib.sha256(p).hexdigest() for p in split(path.read_bytes(), 32 * 2**20)]
    assert [p["path"] for p in server.parts] == ["/v1/knowledge.upload"] * 3
    assert [p["query"]["filename"] for p in server.parts] == [
        f"acme-export.zip.part000{i}" for i in (1, 2, 3)
    ]
    assert [p["query"]["sha256"] for p in server.parts] == [p["sha"] for p in server.parts]
    assert [p["sha"] for p in server.parts] == expected
    assert [p["size"] for p in server.parts] == [32 * 2**20, 32 * 2**20, 6 * 2**20]
    assert all(
        p["query"] | {"filename": "", "sha256": ""}
        == {
            "org": "acme",
            "namespace": "eng",
            "filename": "",
            "content_type": "application/octet-stream",
            "sha256": "",
        }
        for p in server.parts
    )
    [dry_run] = server.sent("dry_run")
    assert dry_run["upload_ids"] == [f"0000000{i}-0000-4000-8000-000000000000" for i in (1, 2, 3)]
    assert server.ops()[:3] == ["inspect", "probe", "dry_run"]


@pytest.mark.parametrize(
    ("limits", "said"),
    [
        (
            {"max_bytes": 1000, "max_parts": 1024},
            "acme-export.zip is 0.0 GiB; this server imports exports up to 0.0 GiB. Export a "
            "shorter date range, or ask an operator to raise "
            "knowledge_source_archive_max_bytes.",
        ),
        (
            {"max_bytes": 20 * 2**30, "max_parts": 2},
            "acme-export.zip needs 3 parts; this server takes at most 2 parts of 0.0 MiB. "
            "Export a shorter date range.",
        ),
    ],
    ids=["a_file_over_max_bytes", "too_many_parts"],
)
def test_an_export_over_the_servers_limits_uploads_nothing(
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
    limits: dict[str, int],
    said: str,
) -> None:
    detail = {"code": "MODE_REQUIRED", "message": "a dry run needs upload_ids", **limits}
    importing(server)
    # A preview waiting for its confirm is named only before an upload that replaces it.
    server.inspects = [listing(previewed())]
    server.replies["probe"] = [(422, {"detail": detail})]
    assert run(str(export)) == 1
    assert server.parts == [] and server.ops() == ["inspect", "probe"]
    assert capsys.readouterr().err.strip() == said


def test_a_source_of_another_kind_uploads_nothing(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.inspects = [listing(kind="gdrive")]
    assert run(str(export)) == 1
    assert server.parts == [] and server.ops() == ["inspect"]
    assert capsys.readouterr().err.strip() == (
        "chat is a gdrive source; only a chat source imports a workspace export."
    )


def test_a_server_without_archive_imports_uploads_nothing(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.inspects = [(200, {"name": "chat", "kind": "slack"})]
    assert run(str(export)) == 1
    assert server.parts == [] and server.ops() == ["inspect"]
    assert "This server does not import archives; upgrade it" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            (403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "needs admin"}}),
            "knowledge.source.import_archive → HTTP 403 AUTH_INSUFFICIENT: needs admin",
        ),
        (
            (
                503,
                {
                    "detail": {
                        "code": "OVERLOADED",
                        "message": "not every Loom server runs this version yet; try again "
                        "in a minute",
                        "reason": "rollout_incomplete",
                        "retry_after_s": 30,
                    }
                },
            ),
            "knowledge.source.import_archive → HTTP 503 OVERLOADED: not every Loom server "
            "runs this version yet; try again in a minute",
        ),
        (
            BUSY,
            "knowledge.source.import_archive → HTTP 503 OVERLOADED: this org runs its limit "
            "of archive imports; try again once one ends",
        ),
    ],
    ids=["a_token_below_admin", "an_older_fleet", "a_full_org_cap"],
)
def test_a_refused_probe_uploads_nothing(
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
    answer: tuple[int, dict[str, Any]],
    said: str,
) -> None:
    """Fails when a role, rollout or org cap refusal of the probe leads to an upload, or
    when the command adds a wait of its own to the server's words."""
    importing(server)
    server.replies["probe"] = [answer]
    assert run(str(export)) == 1
    assert server.parts == [] and server.ops() == ["inspect", "probe"]
    assert server.sent("probe") == [
        {"org": "acme", "namespace": "eng", "name": "chat", "dry_run": True, "upload_ids": []}
    ]
    assert capsys.readouterr().err.splitlines() == [said]


@pytest.mark.parametrize(
    ("state", "follow", "stops"),
    [
        ("running", True, True),
        ("previewing", False, True),
        ("cancelling", True, False),
        ("reindexing", True, False),  # a state a later build adds reads open
    ],
)
def test_an_open_job_stops_the_command(
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
    state: str,
    follow: bool,
    stops: bool,
) -> None:
    """Fails when the probe is sent before the source's open job is named: that job counts
    toward the org's cap, so the probe's `busy` would hide it and the commands that follow
    and stop it."""
    importing(server)
    server.inspects = [listing(job(state))]
    server.replies["probe"] = [BUSY]
    assert run(str(export)) == 1
    assert server.parts == [] and server.ops() == ["inspect"]
    words = ARCHIVE_WORDS["states"].get(state, state)
    line = (
        f"Job {JOB} is {words[0].lower()}{words[1:]} ({state}) on chat; follow it with: "
        + command("--job", JOB, *(["--wait"] if follow else []))
    )
    if stops:
        line += f", or stop it with: {command('--cancel', JOB)}"
    assert capsys.readouterr().err.strip() == line


def test_a_previewed_job_is_named_before_the_upload(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server, listing(previewed(NEWER)))
    server.inspects[0] = listing(previewed())
    server.replies["dry_run"] = [answered(job("previewing", NEWER))]
    assert run(str(export), "--dry-run") == 0
    err = capsys.readouterr().err
    named = err.index(
        f"Job {JOB} holds a preview of 60 documents, ready until {archive_cli._local(EXPIRES)}; "
        f"confirm it instead with: {command('--job', JOB, '--confirm', 'chat')}. Uploading "
        "acme-export.zip replaces that preview."
    )
    assert named < err.index("uploaded part 1/3") and len(server.parts) == 3


def test_channel_names_resolve_from_the_export(
    server: Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a channel's name is sent, when a name is not found in the export's lists
    or an id is looked up, or when an unknown name is refused after a request."""
    path = tmp_path / "acme-export.zip"
    with zipfile.ZipFile(path, "w") as archive:
        channels = [
            {"id": "C0GENERAL1", "name": "general"},
            {"id": "C0OPS00001", "name": "ops"},
            {"id": "C0NEWS0001", "name": "news\x1b[2J"},  # printed on its line
        ]
        archive.writestr("channels.json", json.dumps(channels))
        archive.writestr("groups.json", json.dumps([{"id": "G0LEADS001", "name": "leads"}]))
        archive.writestr("general/2026-01-02.json", "[]")
    importing(server, listing(previewed()))
    argv = ["--channel", "general", "--channel", "#ops", "--channel", "C0ABCDEF12"]
    assert run(str(path), *argv, "--channel", "C0SHORT", "--channel", "leads", "--dry-run") == 0
    [dry_run] = server.sent("dry_run")
    ids = ["C0GENERAL1", "C0OPS00001", "C0ABCDEF12", "C0SHORT", "G0LEADS001"]
    assert dry_run["channels"] == ids
    server.calls.clear()
    capsys.readouterr()
    assert run(str(path), "--channel", "random") == 2
    assert server.calls == []
    assert capsys.readouterr().err.strip() == (
        "No channel named random in acme-export.zip; the export holds: general, ops, "
        "news [2J, leads"
    )


def test_an_unreadable_or_empty_export_exits_2_with_no_request(
    server: Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty.zip"
    empty.write_bytes(b"")
    assert run(str(tmp_path / "missing.zip")) == 2
    assert run(str(empty)) == 2
    not_a_zip = tmp_path / "notes.zip"
    not_a_zip.write_bytes(b"not a zip")
    assert run(str(not_a_zip), "--channel", "general") == 2
    assert server.calls == []
    err = capsys.readouterr().err
    assert "missing.zip: cannot read it" in err and "empty.zip: the file is empty" in err
    assert "notes.zip: cannot read its channel list (BadZipFile" in err


# ---- the upload ---------------------------------------------------------------------


def test_a_413_names_the_upload_limit(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server)
    server.uploads = [(413, {"detail": {"code": "PAYLOAD_TOO_LARGE", "message": "too big"}})]
    assert run(str(export)) == 1
    assert len(server.parts) == 1 and "dry_run" not in server.ops()
    assert capsys.readouterr().err.strip() == (
        "Part 1 of 3 (0.0 MiB) is over the server's upload limit (knowledge_upload_max_bytes); "
        "ask an operator to raise it."
    )


def test_any_other_refusal_of_a_part_says_the_parts_expire(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server)
    server.uploads = [(422, {"detail": {"code": "BAD_REQUEST", "message": "bad sha256"}})]
    assert run(str(export)) == 1
    assert len(server.parts) == 1 and "dry_run" not in server.ops()
    refusal, expire = capsys.readouterr().err.strip().splitlines()
    assert refusal.startswith("knowledge.upload → ") and "bad sha256" in refusal
    assert expire == "Parts already uploaded expire on their own; run the command again."


def test_a_429_is_retried_after_its_wait(server: Server, export: Path) -> None:
    importing(server, listing(previewed()))
    limited = {"detail": {"code": "RATE_LIMITED", "message": "slow down", "retry_after_s": 7}}
    server.uploads = [(429, limited), (503, {"detail": {"code": "OVERLOADED", "message": "busy"}})]
    assert run(str(export), "--dry-run") == 0
    # The named wait, then the schedule's wait for the second resend, whose answer names none.
    assert server.waits[:2] == [7.0, archive_cli.UPLOAD_BACKOFF_S[1]]
    assert [p["sha"] for p in server.parts[:3]] == [server.parts[0]["sha"]] * 3


def test_no_answer_is_retried_with_the_same_bytes(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server, listing(previewed()))
    server.uploads = [(0, {"detail": "TimeoutError: timed out"})] * 2
    assert run(str(export), "--dry-run") == 0
    first = server.parts[:3]
    assert [p["sha"] for p in first] == [first[0]["sha"]] * 3
    assert [p["query"]["sha256"] for p in first] == [first[0]["sha"]] * 3
    assert server.waits[:2] == list(archive_cli.UPLOAD_BACKOFF_S[:2])
    assert len(server.parts) == 5 and len(server.sent("dry_run")[0]["upload_ids"]) == 3
    assert (
        "part 1 not stored (no answer: TimeoutError: timed out); sending it again in 2 s"
        in capsys.readouterr().err
    )


def test_a_part_not_stored_after_five_tries_exits_1(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server)
    server.uploads = [(0, {"detail": "ConnectionResetError: reset"})] * 5
    assert run(str(export)) == 1
    assert len(server.parts) == 5 and "dry_run" not in server.ops()
    assert server.waits == list(archive_cli.UPLOAD_BACKOFF_S)
    assert capsys.readouterr().err.splitlines()[-1] == (
        "Part 1 of 3 was not stored after 5 tries: no answer: ConnectionResetError: reset. "
        "Parts already uploaded expire on their own; run the command again."
    )


def test_a_file_that_changes_under_the_upload_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    importing(server)
    sends = server.post_bytes

    def shrink(url: str, data: bytes, token: str, timeout: float = 90.0) -> Any:
        export.write_bytes(b"x" * 1500)  # the file is cut while its first part is sent
        return sends(url, data, token, timeout)

    monkeypatch.setattr(archive_cli, "post_bytes", shrink)
    assert run(str(export)) == 1
    assert "dry_run" not in server.ops()
    assert "acme-export.zip changed while it was uploaded; nothing was recorded." in (
        capsys.readouterr().err
    )


def test_a_part_stored_under_another_hash_records_nothing(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server)
    other = {"upload_id": "00000001-0000-4000-8000-000000000000", "sha256": "0" * 64}
    server.uploads = [(201, other)]
    assert run(str(export), "--json") == 1
    assert len(server.parts) == 1 and "dry_run" not in server.ops()
    printed = capsys.readouterr()
    assert printed.err.strip() == (
        "Part 1 of 3 was stored under another hash. "
        "Parts already uploaded expire on their own; run the command again."
    )
    # The id and the hash the server stored the part under, beside the hash it was sent with.
    assert json.loads(printed.out)["knowledge.upload"] == [
        {
            "part": 1,
            "sha256": server.parts[0]["sha"],
            "status": 201,
            "detail": None,
            "upload_id": other["upload_id"],
            "stored_sha256": other["sha256"],
        }
    ]


def test_ctrl_c_during_the_upload_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    importing(server)
    sends = server.post_bytes

    def interrupt(url: str, data: bytes, token: str, timeout: float = 90.0) -> Any:
        if len(server.parts) == 1:
            raise KeyboardInterrupt
        return sends(url, data, token, timeout)

    monkeypatch.setattr(archive_cli, "post_bytes", interrupt)
    assert run(str(export)) == 130
    assert len(server.parts) == 1 and "dry_run" not in server.ops()
    assert capsys.readouterr().err.splitlines()[-1] == (
        "Stopped before the dry run: nothing was recorded. "
        "Parts already uploaded expire on their own; run the command again."
    )


# ---- the preview ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("starts_after", "said"),
    [(STARTS, f"starting {archive_cli._local(STARTS)}"), ("", "starting with the next one")],
)
def test_the_dry_run_prints_when_the_preview_starts(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str], starts_after: str, said: str
) -> None:
    importing(server, listing(previewed()))
    server.replies["dry_run"] = [answered(job("previewing"), starts_after)]
    assert run(str(export), "--dry-run") == 0
    assert (
        f"Preview job {JOB} recorded; it runs in the source's sync turns, {said}."
        in capsys.readouterr().out
    )


def test_the_dry_run_polls_until_previewed_and_prints_counts_per_reason(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server, listing(job("previewing")), listing(job("previewing")), listing(previewed()))
    assert run(str(export), "--dry-run") == 0
    assert server.waits == [archive_cli.POLL_S] * 2
    out = capsys.readouterr().out.splitlines()
    skip, live = ARCHIVE_WORDS["skip"], ARCHIVE_WORDS["live_status"]
    assert out[1:] == [
        "channels: 3 found, 1 importable",
        "messages: 900 read, in 40 threads",
        "documents: 60 to write, 5 already held by live sync",
        "skipped:",
        f"  {skip['live_window']} (live_window): 300 messages",
        f"  {skip['opted_out']} (opted_out): 20 messages",
        f"  {skip['source_full']} (source_full): 7 messages",
        "    Setting: knowledge_source_max_documents",
        f"  {skip['org_full']} (org_full): 4 messages",
        "    Limit: the org's own documents limit (/v1/admin/tenant_quota.set)",
        "    Setting: org_default_max_documents, for an org without its own",
        "not read:",
        f"  {skip['conversation_not_read']} (conversation_not_read): 30 day files",
        f"  {skip['not_read_live']} (not_read_live): 12 day files",
        "not read live:",
        f"  #random (C0RANDOM01): {live['not_held']}",
        f"Confirm by {archive_cli._local(EXPIRES)} with: {command('--job', JOB, '--confirm', 'chat')}",
    ]
    assert server.sent("confirm") == []


def test_state_and_pause_changes_are_printed(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--job --wait` prints a state twice, once as the job it picks up and once
    as the wait's first read, or reads inspect twice with no wait between."""
    paused = job("running", paused_reason="screen_unavailable")
    server.inspects = [
        listing(job("running")),
        listing(job("running")),
        listing(paused),
        listing(paused),
        listing(job("running")),
        listing(job("done")),
    ]
    assert run("--job", JOB, "--wait") == 0
    assert len(server.waits) == server.ops().count("inspect") - 1
    printed = capsys.readouterr()
    assert printed.out == ""  # a done job with no counts adds no line
    err = [line for line in printed.err.splitlines() if line]
    running, waiting = (
        ARCHIVE_WORDS["states"]["running"],
        ARCHIVE_WORDS["paused"]["screen_unavailable"],
    )
    assert err == [
        f"{running} (running).",
        f"{running} (running). {waiting} (screen_unavailable).",
        f"{running} (running).",
        f"{ARCHIVE_WORDS['states']['done']} (done).",
    ]


def test_progress_shows_during_the_index_pass(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    def reading(days: int) -> tuple[int, dict[str, Any]]:
        counts = {"days_total": 40, "days_read": days, "messages": 0, "documents": 0}
        return listing(job("previewing", counts=counts))

    server.inspects = [reading(0), reading(0), reading(12), reading(25), reading(25)]
    server.interrupt_at = 4
    assert run("--job", JOB) == 130
    progress = [line for line in capsys.readouterr().err.splitlines() if line.startswith("checked")]
    assert progress == [
        "checked 12 of 40 day files; 0 messages read; 0 documents",
        "checked 25 of 40 day files; 0 messages read; 0 documents",
    ]


def test_ctrl_c_names_the_job_and_exits_130(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server, listing(job("previewing")))
    server.interrupt_at = 1
    assert run(str(export)) == 130
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"Job {JOB} goes on in the server; see its counts and confirm it with: "
        + command("--job", JOB)
    )
    server.calls.clear()
    server.waits.clear()
    server.inspects = [listing(job("running"))]
    assert run("--job", JOB, "--wait") == 130
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"Job {JOB} goes on in the server; follow it with: {command('--job', JOB, '--wait')}"
    )


@pytest.mark.parametrize(
    ("mode", "said"),
    [
        ("probe", "Stopped before anything was uploaded or recorded."),
        (
            "dry_run",
            "Stopped before the server named a job. Run the command again: it names the "
            "source's open job, one the dry run may have recorded, before it uploads anything.",
        ),
        (
            "confirm",
            f"Stopped. Job {JOB} goes on in the server; see where it stands with: "
            + command("--job", JOB),
        ),
    ],
)
def test_ctrl_c_during_a_request_names_the_way_back(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    said: str,
) -> None:
    """Fails when Ctrl-C while the limits probe, the dry run or the confirm is on the wire
    ends in a traceback, leaves the person without the job the server may already hold, or
    names one the dry run may have recorded before it was sent."""
    importing(server, listing(previewed()))
    answers = server.post_op

    def interrupt(
        base: str, op: str, body: dict[str, Any], token: str, timeout: float = 90.0
    ) -> Any:
        if op == archive_cli.OP and _mode(body) == mode:
            raise KeyboardInterrupt
        return answers(base, op, body, token, timeout)

    monkeypatch.setattr(archive_cli, "post_op", interrupt)
    assert run(str(export), "--confirm", "chat") == 130
    assert capsys.readouterr().err.splitlines()[-1] == said


def test_a_refused_preview_exits_1_with_its_words(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = job("refused", error="archive_unreadable", error_reason="too_many_members")
    importing(server, listing(refused))
    assert run(str(export)) == 1
    assert server.sent("confirm") == []
    assert capsys.readouterr().err.splitlines()[-1] == (
        "Refused (refused). The file could not be read as a workspace export: the export holds "
        "too many files; export a shorter date range (archive_unreadable, too_many_members)."
    )


def test_a_preview_with_nothing_to_import_exits_0(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server, listing(previewed(preview=COUNTS | {"documents": 0})))
    server.terminal = True
    assert run(str(export)) == 0
    assert server.sent("confirm") == []
    assert capsys.readouterr().out.splitlines()[-1] == "Nothing to import."


@pytest.mark.parametrize("terminal", [True, False])
def test_dry_run_prints_the_confirm_command_and_sends_no_confirm(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str], terminal: bool
) -> None:
    """The one confirm command is `--job` with no hash; off a terminal, where nothing can
    ask for the name, it carries `--confirm`."""
    importing(server, listing(previewed()))
    server.terminal = terminal
    assert run(str(export), "--dry-run") == 0
    named = [] if terminal else ["--confirm", "chat"]
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"Confirm by {archive_cli._local(EXPIRES)} with: {command('--job', JOB, *named)}"
    )
    assert server.sent("confirm") == []


# ---- the confirm --------------------------------------------------------------------


def test_confirm_by_flag_and_by_prompt(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    confirmed = (job("queued", confirmed_at=STARTS, preview=COUNTS), STARTS)
    importing(server, listing(previewed()))
    server.replies["confirm"] = [answered(*confirmed)]
    assert run(str(export), "--confirm", "chat") == 0
    assert server.sent("confirm") == [
        {
            "org": "acme",
            "namespace": "eng",
            "name": "chat",
            "confirm": "chat",
            "preview_sha256": SHA,
        }
    ]
    capsys.readouterr()
    server.calls.clear()
    importing(server, listing(previewed()))
    server.terminal = True
    monkeypatch.setattr("sys.stdin", io.StringIO("Chat\n"))
    assert run(str(export), "--json") == 0
    printed = capsys.readouterr()
    assert "Type chat to import 60 documents: " in printed.err
    assert f"Import job {JOB} confirmed;" in printed.err
    document = json.loads(printed.out)  # the prompt left standard output to the document
    assert server.sent("confirm")[0]["confirm"] == "Chat"
    assert document["knowledge.source.import_archive"][-1]["job"]["state"] == "queued"


def test_off_a_terminal_and_no_confirm_sends_nothing(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server, listing(previewed()))
    assert run(str(export)) == 1
    assert server.sent("confirm") == []
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"Confirm by {archive_cli._local(EXPIRES)} with: {command('--job', JOB, '--confirm', 'chat')}"
    )


def test_a_wrong_name_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    importing(server, listing(previewed()))
    assert run(str(export), "--confirm", "chats") == 1
    assert "Nothing was imported: the name to type is chat." in capsys.readouterr().err
    importing(server, listing(previewed()))
    server.terminal = True
    monkeypatch.setattr("sys.stdin", io.StringIO("wiki\n"))
    assert run(str(export)) == 1
    err = capsys.readouterr().err
    assert "Nothing was imported: the name to type is chat." in err
    assert err.splitlines()[-1] == (
        f"Confirm by {archive_cli._local(EXPIRES)} with: {command('--job', JOB)}"
    )
    importing(server, listing(previewed()))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))  # the end of input: nothing typed
    assert run(str(export)) == 1
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"Nothing was imported; confirm by {archive_cli._local(EXPIRES)} with: "
        + command("--job", JOB)
    )
    assert server.sent("confirm") == []
    server.replies["undo_dry_run"] = [
        answered(job("done", undo={"documents": 4, "preview_sha256": SHA}))
    ]
    assert run("--undo", JOB, "--confirm", "wiki") == 1
    assert capsys.readouterr().err.splitlines()[-1] == (
        "Nothing was removed: the name to type is chat."
    )
    assert server.sent("undo") == []


def test_a_stale_confirm_prints_the_new_counts(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the server's words, which ask for a hash the command never shows, are
    printed beside the command's own way back."""

    def stale(found: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        detail = {
            "code": "PRECONDITION_FAILED",
            "message": "the archive import preview expired or no longer matches; run the dry "
            "run again and confirm its preview_sha256",
            "reason": "preview_stale",
        }
        return 409, {"detail": detail | ({"job": found} if found else {})}

    importing(server, listing(previewed()))
    server.replies["confirm"] = [stale(previewed(NEWER, preview=COUNTS | {"documents": 61}))]
    assert run(str(export), "--confirm", "chat") == 1
    printed = capsys.readouterr()
    assert "documents: 61 to write, 5 already held by live sync" in printed.out
    err = printed.err.splitlines()
    assert err[-2:] == [
        f"Nothing was imported: job {NEWER} holds a newer preview of chat.",
        f"Confirm it with: {command('--job', NEWER, '--confirm', 'chat')}",
    ]
    for found, said in [
        (job("superseded"), "Replaced by a newer preview (superseded)."),
        (None, "The preview expired or no longer matches."),
    ]:
        importing(server, listing(previewed()))
        server.replies["confirm"] = [stale(found)]
        assert run(str(export), "--confirm", "chat") == 1
        err += capsys.readouterr().err.splitlines()
        assert err[-1] == f"{said} Run the dry run again."
    assert not [line for line in err if "preview_sha256" in line]


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (BUSY, "knowledge.source.import_archive → HTTP 503 OVERLOADED: this org runs"),
        (
            (409, {"detail": {"code": "IMPORT_IN_PROGRESS", "message": "an undo is under way"}}),
            "knowledge.source.import_archive → HTTP 409 IMPORT_IN_PROGRESS: an undo is under way",
        ),
        ((0, {"detail": "TimeoutError: timed out"}), "No answer from the server."),
    ],
    ids=["busy", "import_in_progress", "no_answer"],
)
def test_a_busy_or_unanswered_confirm_names_the_way_back(
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
    answer: tuple[int, dict[str, Any]],
    said: str,
) -> None:
    importing(server, listing(previewed()))
    server.replies["confirm"] = [answer]
    assert run(str(export), "--confirm", "chat") == 1
    err = capsys.readouterr().err.splitlines()
    assert err[-2].startswith(said)
    assert err[-1] == (
        f"The preview stays ready until {archive_cli._local(EXPIRES)}; confirm it with: "
        + command("--job", JOB, "--confirm", "chat")
    )


def test_a_confirmed_import_is_followed_with_wait(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server, listing(previewed()))
    server.replies["confirm"] = [answered(job("queued", preview=COUNTS), STARTS)]
    written = COUNTS | {"documents": 58}
    server.inspects += [
        listing(job("running", confirmed_at=STARTS, counts=written)),
        listing(job("done", confirmed_at=STARTS, counts=written, preview=COUNTS)),
    ]
    assert run(str(export), "--confirm", "chat", "--wait") == 0
    printed = capsys.readouterr()
    assert (
        f"Import job {JOB} confirmed; it runs in the source's sync turns, starting " in printed.out
    )
    assert "checked 40 of 40 day files; 900 messages read; 58 documents" in printed.err
    assert (
        printed.out.splitlines()[-1]
        == f"  #random (C0RANDOM01): {ARCHIVE_WORDS['live_status']['not_held']}"
    )
    assert "documents: 58 written" in printed.out


# ---- a job started earlier ------------------------------------------------------------


def test_job_picks_up_a_preview(server: Server, capsys: pytest.CaptureFixture[str]) -> None:
    server.inspects = [listing(job("previewing")), listing(job("previewing")), listing(previewed())]
    server.replies["confirm"] = [answered(job("queued", preview=COUNTS))]
    assert run("--job", JOB, "--confirm", "chat") == 0
    assert server.ops() == ["inspect", "inspect", "inspect", "confirm"]
    assert server.sent("confirm")[0]["preview_sha256"] == SHA and server.parts == []
    assert "documents: 60 to write" in capsys.readouterr().out

    server.calls.clear()
    running = job("running", confirmed_at=STARTS, counts=COUNTS | {"documents": 12})
    server.inspects = [listing(running)]
    assert run("--job", JOB) == 0
    assert server.ops() == ["inspect"]
    out = capsys.readouterr().out
    assert out.startswith(f"{ARCHIVE_WORDS['states']['running']} (running).")
    assert "documents: 12 written" in out

    server.inspects = [listing(job("running", job_id=NEWER))]
    assert run("--job", JOB) == 1
    assert capsys.readouterr().err.strip() == (
        f"Job {JOB} is not among the jobs inspect lists on chat; list them with: {INSPECT_CMD}"
    )


_NOT_READY = "nothing written; 60 counted before the preview ended"


@pytest.mark.parametrize(
    ("jobs", "documents", "status"),
    [
        # A preview stopped once it was ready: its counts are its preview's.
        (
            [job("cancelled", preview=COUNTS, counts=COUNTS)],
            "60 would have been written, 5 already held by live sync",
            1,
        ),
        # A preview that failed or was stopped before it was ready counted, never planned.
        (
            [job("failed", error="leg_failed", counts=COUNTS | {"documents": 12})],
            "nothing written; 12 counted before the preview ended",
            1,
        ),
        ([job("cancelling", counts=COUNTS), job("cancelled", counts=COUNTS)], _NOT_READY, 1),
        # A preview still stopping has counted so far.
        (
            [job("cancelling", counts=COUNTS)],
            "60 counted so far, 5 already held by live sync",
            0,
        ),
        # A confirmed import stopped during its run wrote its own counts.
        ([job("cancelled", confirmed_at=STARTS, preview=COUNTS, counts=COUNTS)], "60 written", 1),
    ],
    ids=[
        "cancelled_preview",
        "failed_preview",
        "cancelling_preview_followed",
        "cancelling_preview",
        "cancelled_import",
    ],
)
def test_only_a_confirmed_job_has_written(
    server: Server,
    capsys: pytest.CaptureFixture[str],
    jobs: list[dict[str, Any]],
    documents: str,
    status: int,
) -> None:
    """Fails when a job that ended before a confirm prints its counts as written, or a
    preview cut short before it was ready prints them as what it would have written: the
    first wrote nothing, and the second never counted what the import would write. The
    dashboard's Jobs section reads them the same way."""
    server.inspects = [listing(j) for j in jobs]
    assert run("--job", JOB, *(["--wait"] if len(jobs) > 1 else [])) == status
    assert f"documents: {documents}" in capsys.readouterr().out.splitlines()


def test_job_follows_a_state_this_build_does_not_know(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--job --wait`, the command an import prints for a job in a later build's
    state, prints that state and exits instead of following the job to its end, or when
    `--job` alone reads such a job as ended."""
    server.inspects = [listing(job("reindexing"))]
    assert run("--job", JOB) == 0
    capsys.readouterr()
    server.calls.clear()
    server.inspects = [
        listing(job("reindexing")),
        listing(job("reindexing")),
        listing(job("done", confirmed_at=STARTS, counts=COUNTS)),
    ]
    assert run("--job", JOB, "--wait") == 0
    assert server.ops() == ["inspect"] * 3 and len(server.waits) == 2
    printed = capsys.readouterr()
    assert printed.err.splitlines() == [
        "reindexing (reindexing).",
        f"{ARCHIVE_WORDS['states']['done']} (done).",
    ]
    assert "documents: 60 written" in printed.out


def test_a_followed_job_inspect_stops_listing_is_not_called_gone(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a job that drops out of inspect's list mid-wait reads as one that ended
    or no longer exists: inspect lists only some of a source's jobs."""
    server.inspects = [listing(job("running")), listing(job("done", job_id=NEWER))]
    assert run("--job", JOB, "--wait") == 1
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"Job {JOB} is no longer among the jobs inspect lists on chat; list them with: "
        + INSPECT_CMD
    )


def test_a_read_with_no_answer_or_a_busy_server_is_read_again(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when one read of a followed job that gets no answer, a 429 or a 503 (a
    replica restarting) ends the wait as a refusal while the job runs on, or when a
    refusal that does end it leaves the person without the command that picks it up."""
    restarting = {"code": "OVERLOADED", "message": "restarting", "retry_after_s": 30}
    server.inspects = [
        listing(job("running")),
        (0, {"detail": "TimeoutError: timed out"}),
        (503, {"detail": restarting}),
        (429, {"detail": {"code": "RATE_LIMITED", "message": "slow down"}}),
        listing(job("done", confirmed_at=STARTS, counts=COUNTS)),
    ]
    assert run("--job", JOB, "--wait") == 0
    # The poll's wait, then the wait each answer names, or the poll's when it names none.
    poll = archive_cli.POLL_S
    assert server.waits == [poll, poll, 30.0, poll]
    err = capsys.readouterr().err
    assert (
        f"job {JOB} not read (no answer: TimeoutError: timed out); reading it again in 10 s" in err
    )
    assert f"job {JOB} not read (HTTP 503 OVERLOADED: restarting); reading it again in 30 s" in err

    forbidden = {"code": "FORBIDDEN", "message": "the token lacks the role"}
    server.inspects = [listing(job("running")), (403, {"detail": forbidden})]
    assert run("--job", JOB, "--wait") == 1
    assert capsys.readouterr().err.splitlines()[-2:] == [
        "knowledge.source.inspect → HTTP 403 FORBIDDEN: the token lacks the role",
        f"Job {JOB} was not read; follow it with: {command('--job', JOB, '--wait')}",
    ]


# ---- cancel and undo --------------------------------------------------------------------


def test_cancel_and_undo_send_no_probe(server: Server, capsys: pytest.CaptureFixture[str]) -> None:
    server.replies["cancel"] = [answered(job("cancelling"))]
    assert run("--cancel", JOB) == 0
    assert server.calls == [
        (archive_cli.OP, {"org": "acme", "namespace": "eng", "name": "chat", "cancel_job": JOB})
    ]
    assert capsys.readouterr().out.strip() == f"Job {JOB}: Stopping (cancelling)."
    server.calls.clear()
    server.replies["undo_dry_run"] = [answered(job("done", undo={"documents": 0}))]
    assert run("--undo", JOB) == 0
    assert server.calls == [
        (
            archive_cli.OP,
            {"org": "acme", "namespace": "eng", "name": "chat", "undo_job": JOB, "dry_run": True},
        )
    ]


def test_cancel_and_undo(
    monkeypatch: pytest.MonkeyPatch, server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    counted = {"documents": 4, "preview_sha256": SHA, "expires_at": EXPIRES}
    server.replies["undo_dry_run"] = [answered(job("done", undo=counted))]
    server.replies["undo"] = [answered(job("undo_queued", undo=counted), STARTS)]
    server.terminal = True
    monkeypatch.setattr("sys.stdin", io.StringIO("chat\n"))
    assert run("--undo", JOB) == 0
    assert server.ops() == ["undo_dry_run", "undo"]
    assert server.sent("undo") == [
        {
            "org": "acme",
            "namespace": "eng",
            "name": "chat",
            "undo_job": JOB,
            "confirm": "chat",
            "preview_sha256": SHA,
        }
    ]
    printed = capsys.readouterr()
    assert printed.out.splitlines()[0] == (
        f"Undo removes 4 documents job {JOB} wrote. Documents live sync rewrote since stay. "
        "To bring them back, import the archive again."
    )
    assert "Type chat to remove these documents: " in printed.err

    server.calls.clear()
    server.terminal = False
    assert run("--undo", JOB) == 1
    assert server.ops() == ["undo_dry_run"]
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"Remove them with: {command('--undo', JOB, '--confirm', 'chat')}"
    )

    server.calls.clear()
    server.replies["undo_dry_run"] = [answered(job("done", undo={"documents": 0}))]
    assert run("--undo", JOB) == 0
    assert server.ops() == ["undo_dry_run"]
    assert capsys.readouterr().out.strip() == (
        "Nothing left to undo: every document this import wrote was removed or rewritten since."
    )


def test_an_undo_is_followed_to_its_end(server: Server, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when the wait goes on after a failed undo gave the job back its earlier state,
    or when that ends with 0."""
    counted = {"documents": 4, "preview_sha256": SHA, "expires_at": EXPIRES}
    server.replies["undo_dry_run"] = [answered(job("done", undo=counted))]
    server.replies["undo"] = [answered(job("undo_queued", undo=counted))]
    figures = {"confirmed": 4, "removed": 3, "held": 1, "rewritten": 0}
    server.inspects = [
        listing(job("undoing", undo=counted | figures)),
        listing(job("undone", undo=counted | figures)),
    ]
    assert run("--undo", JOB, "--confirm", "chat", "--wait") == 0
    printed = capsys.readouterr()
    assert "removed 3 of 4 documents; 1 kept by a legal hold" in printed.err
    assert printed.out.splitlines()[-1] == (
        "Removed 3 documents; 1 kept by a legal hold; 0 rewritten or removed since the count."
    )
    failed = counted | {"confirmed": 4, "outcome": "failed"}
    server.inspects = [listing(job("undoing", undo=counted)), listing(job("done", undo=failed))]
    assert run("--undo", JOB, "--confirm", "chat", "--wait") == 1
    assert ARCHIVE_WORDS["undo_outcomes"]["failed"] in capsys.readouterr().err


def test_a_stale_undo_confirm_with_and_without_a_count(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the server's words, which ask for a hash the command never shows, are
    printed beside the command's own way back."""
    from server.knowledge.app.archive_import import _UNDO_STALE

    counted = {"documents": 4, "preview_sha256": SHA, "expires_at": EXPIRES}
    server.replies["undo_dry_run"] = [answered(job("done", undo=counted))]
    stale = {"code": "PRECONDITION_FAILED", "message": _UNDO_STALE, "reason": "preview_stale"}
    server.replies["undo"] = [(409, {"detail": stale | {"undo": {"documents": 3}}})]
    assert run("--undo", JOB, "--confirm", "chat") == 1
    err = capsys.readouterr().err.splitlines()
    assert err[-1] == "The documents changed since this count: 3 now."
    server.replies["undo"] = [(409, {"detail": stale})]
    assert run("--undo", JOB, "--confirm", "chat") == 1
    err += capsys.readouterr().err.splitlines()
    assert err[-1] == "This count expired or was replaced; run the undo again."
    assert not [line for line in err if "preview_sha256" in line]


# ---- what a server applies, the flags and the document --------------------------------


@pytest.mark.parametrize(
    ("argv", "mode", "field_name"),
    [
        (["--channel", "C0ABCDEF12"], "dry_run", "channels"),
        (["--confirm", "chat"], "confirm", "confirm"),
        (["--undo", JOB, "--confirm", "chat"], "undo_dry_run", "undo_job"),
    ],
    ids=["dry_run", "confirm", "undo"],
)
def test_ignored_args_stop_the_command(
    server: Server,
    export: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    mode: str,
    field_name: str,
) -> None:
    """Fails when an answer that names a sent field in `ignored_args` reads as applied,
    when the command sends another request after it, or when the dry run's line asks for a
    resend instead of naming the preview job it recorded and the command that stops it."""
    importing(server, listing(previewed()))
    ignored = {"ignored_args": [field_name]}
    if mode == "dry_run":
        server.replies["dry_run"] = [answered(job("previewing"), **ignored)]
    elif mode == "confirm":
        server.replies["confirm"] = [answered(job("queued"), **ignored)]
    else:
        server.replies["undo_dry_run"] = [answered(job("done", undo={"documents": 4}), **ignored)]
    archive = [] if mode == "undo_dry_run" else [str(export)]
    assert run(*archive, *argv) == 1
    assert server.ops()[-1] == mode
    said = not_applied_line([field_name])
    if mode == "dry_run":
        stop = command("--cancel", JOB)
        said = not_applied_line(
            [field_name], f"the server stored job {JOB} without it; stop it with: {stop}"
        )
    assert capsys.readouterr().err.splitlines()[-1] == said


@pytest.mark.parametrize(
    "argv",
    [
        ["ARCHIVE", "--cancel", JOB],
        ["--confirm", "chat"],
        ["ARCHIVE", "--preview-sha256", SHA],
        ["ARCHIVE", "--dry-run", "--confirm", "chat"],
        ["ARCHIVE", "--dry-run", "--wait"],
        ["ARCHIVE", "--job", JOB],
        ["ARCHIVE", "--zz-no-such-flag"],
        ["--cancel", JOB, "--wait"],
        ["--undo", JOB, "--dry-run"],
        ["--job", JOB, "--channel", "C0ABCDEF12"],
        ["--job", "job-1"],
        ["ARCHIVE", "--since", "yesterday"],
        ["ARCHIVE", "--since", "2026-02-01", "--until", "2026-01-01"],
        ["--job", JOB, "--cancel", JOB],
    ],
)
def test_bad_flags_exit_2(server: Server, export: Path, argv: list[str]) -> None:
    argv = [str(export) if word == "ARCHIVE" else word for word in argv]
    try:
        status = run(*argv)
    except SystemExit as e:  # argparse's own refusal
        status = int(e.code or 0)
    assert status == 2 and server.calls == []


def test_json_prints_a_document_when_the_command_stops_before_a_request(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    export: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when `--json` leaves standard output empty on exit 2: a flag combination the
    command refuses, an export it cannot read, a channel name the export does not hold, or
    no session."""
    listed = tmp_path / "listed.zip"
    with zipfile.ZipFile(listed, "w") as archive:
        archive.writestr("channels.json", json.dumps([{"id": "C0GENERAL1", "name": "general"}]))
    for argv in [
        [str(export), "--cancel", JOB],
        [str(tmp_path / "missing.zip")],
        [str(listed), "--channel", "random"],
    ]:
        assert run(*argv, "--json") == 2
        assert json.loads(capsys.readouterr().out) == {}
    monkeypatch.setattr(source_cli, "refused_for_agent", lambda source: True)
    assert run("--cancel", JOB, "--json") == 2
    assert json.loads(capsys.readouterr().out) == {} and server.calls == []


def test_wait_goes_with_an_import_and_with_job(server: Server, export: Path) -> None:
    importing(server, listing(previewed()))
    server.replies["confirm"] = [answered(job("queued"))]
    server.inspects += [listing(job("done", counts=COUNTS))]
    assert run(str(export), "--wait", "--confirm", "chat") == 0
    server.inspects = [listing(job("done", counts=COUNTS))]
    assert run("--job", JOB, "--wait") == 0


def test_json_is_one_document_keyed_by_op(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importing(server, listing(previewed()))
    assert run(str(export), "--dry-run", "--json") == 0
    document = json.loads(capsys.readouterr().out)
    assert sorted(document) == [
        "knowledge.source.import_archive",
        "knowledge.source.inspect",
        "knowledge.upload",
    ]
    assert [u["part"] for u in document["knowledge.upload"]] == [1, 2, 3]
    assert document["knowledge.source.inspect"] == listing(previewed())[1]
    probe, dry_run = document["knowledge.source.import_archive"]
    assert probe == {"status": 422, "detail": LIMITS[1]["detail"]}
    assert dry_run["job"]["state"] == "previewing"

    importing(server)
    server.replies["probe"] = [BUSY]
    assert run(str(export), "--json") == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["knowledge.source.import_archive"] == [
        {"status": 503, "detail": BUSY[1]["detail"]}
    ]
    assert "knowledge.upload" not in refused

    importing(server)
    server.replies["probe"] = [LIMITS]
    too_big = {"code": "PAYLOAD_TOO_LARGE", "message": "too big"}
    server.uploads = [(413, {"detail": too_big})]
    assert run(str(export), "--json") == 1
    failed = json.loads(capsys.readouterr().out)["knowledge.upload"]
    assert failed == [
        {"part": 1, "sha256": server.parts[-1]["sha"], "status": 413, "detail": too_big}
    ]


def test_a_cli_import_is_the_job_the_library_row_shows(
    server: Server, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The job an import prints is the inspect entry the dashboard's Jobs section shows,
    and each count per reason it prints is that entry's."""
    entry = json.loads(FIXTURE.read_text(encoding="utf-8"))["jobs"]["previewed"]["inspect"]
    previewing = entry | {"state": "previewing", "preview": None}
    importing(server, listing(previewing), listing(entry))
    server.replies["dry_run"] = [answered(previewing)]
    assert run(str(export), "--dry-run") == 0
    out = capsys.readouterr().out
    assert f"Preview job {entry['job_id']} recorded;" in out
    preview = entry["preview"]
    for code, n in preview["skipped"].items():
        assert f"  {ARCHIVE_WORDS['skip'][code]} ({code}): {n:,} messages" in out
    for code, n in preview["not_read"].items():
        assert f"  {ARCHIVE_WORDS['skip'][code]} ({code}): {n:,} day files" in out
    assert f"documents: {preview['documents']:,} to write" in out


def test_the_part_bound_is_the_wire_bound() -> None:
    from server.knowledge.api.models_archive_import import KnowledgeSourceImportArchiveInput
    from server.knowledge.domain.slack_archive import MAX_ARCHIVE_PARTS

    bound = KnowledgeSourceImportArchiveInput.model_fields["upload_ids"].metadata
    assert any(getattr(m, "max_length", None) == MAX_ARCHIVE_PARTS for m in bound)
