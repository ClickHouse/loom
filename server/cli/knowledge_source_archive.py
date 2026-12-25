"""`loom knowledge source import-archive`: a chat source's import of its workspace export,
as the token's principal, over `POST /v1/knowledge.upload`,
`knowledge.source.import_archive` and `knowledge.source.inspect`.

An import reads the source's kind and jobs from inspect and stops on its open job, then
reads the server's limits and the org's job cap from a dry run that names no part and
writes nothing, so a file the server would refuse is never uploaded. It then splits the
export into parts of `ARCHIVE_PART_BYTES`, each read, hashed and sent on its own, sends the
dry run, follows the job's preview and confirms it by the source's name, given with
`--confirm` or typed at the prompt. `--job` picks up a job started earlier, `--cancel`
stops one and `--undo` removes what one wrote; neither of the last two reads anything
first. States, skip reasons and errors are worded as the dashboard words them
(`archive_jobs.ARCHIVE_WORDS`).

Progress, prompts and refusals go to standard error. The result goes to standard output,
or to standard error beside `--json`, which prints one JSON document when the command ends:
each op's answers under its name. Nothing is written locally and the token is never
printed.

The domain modules are imported where they are used: with the export reader they take
about a tenth of a second to load, which every start of `loom` would otherwise pay."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import sys
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import sleep
from typing import IO, Any, Final
from urllib.parse import urlencode

from server.cli._client import (
    THEN_RETRY,
    answered_detail,
    detail_line,
    not_signed_in,
    option,
    post_bytes,
    post_op,
    print_notes,
    printed_command,
    refuse_unapplied,
    session_words,
    stored_without,
    unapplied,
)
from server.cli.knowledge_source import _common, _minute, _one_line, _phrase, _principal

# not a setting: half the 64 MiB knowledge_upload_max_bytes default, so a part fits under it
ARCHIVE_PART_BYTES: Final = 32 * 2**20
POLL_S: Final = 10.0  # not a setting: seconds between two reads of a job
UPLOAD_TRIES: Final = 5  # not a setting: sends of one part on no answer, a 429 or a 503
# The waits between those sends when the answer names none.
UPLOAD_BACKOFF_S: Final = (2.0, 5.0, 15.0, 30.0)
UPLOAD_TIMEOUT_S: Final = 300.0  # not a setting: one part's send over a slow link
NAMES_SHOWN: Final = 10  # the export's channel names a `--channel` refusal lists
# The states whose counts rise while the job is followed; a queued job still holds its
# preview's.
RISING: Final = frozenset({"previewing", "running", "cancelling", "undo_queued", "undoing"})
# The states whose job is yet to write what its preview counts; a job that ended
# unconfirmed would have written it.
TO_WRITE: Final = frozenset({"previewed", "queued"})
# Answers after which a part is sent again: no answer (a dropped connection, a timeout), a
# rate limit or an overloaded server.
RESENT: Final = frozenset({0, 429, 503})

UPLOAD: Final = "knowledge.upload"
OP: Final = "knowledge.source.import_archive"
INSPECT: Final = "knowledge.source.inspect"

_HELP = (
    "Import a chat source's older history from a workspace export: split it into upload "
    "parts, upload them, preview the import and confirm it; --job picks up a job started "
    "earlier (waits for its preview, shows its counts, confirms it), --cancel stops a job, "
    "--undo removes the documents a job wrote (the knowledge.upload route, "
    "knowledge.source.import_archive, knowledge.source.inspect). --channel takes a channel "
    "id or its name in the export. Progress and prompts go to standard error; --json prints "
    "one JSON document on standard output, keyed by op name. Exit 0 done, 1 refused or not "
    "applied by this server, 2 bad flags, 130 interrupted (the job goes on in the server)."
)
_NOT_SERVED = "This server does not import archives; upgrade it to use import-archive."
_EXPIRE = "Parts already uploaded expire on their own; run the command again."
_CHANGED = "{file} changed while it was uploaded; nothing was recorded. " + _EXPIRE


def register_knowledge_source_archive_cli(ssub: Any) -> None:
    p = ssub.add_parser("import-archive", help=_HELP, description=_HELP)
    _common(p)
    p.add_argument("--name", required=True, help="The chat source's name in the namespace")
    p.add_argument("archive", nargs="?", metavar="ARCHIVE", help="The workspace export: a ZIP file")
    p.add_argument(
        "--channel",
        action="append",
        default=[],
        metavar="ID_OR_NAME",
        help="A channel to import, by its id or its name in the export; repeatable. "
        "Default: every channel the source reads live",
    )
    p.add_argument(
        "--since",
        type=_instant,
        metavar="ISO",
        help="Import messages (of a thread, its root) at or after this time, UTC when it "
        "names no offset; default the export's start",
    )
    p.add_argument(
        "--until",
        type=_instant,
        metavar="ISO",
        help="Import messages (of a thread, its root) before this time; default the source's "
        "read floor",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Stop at the preview: print its counts and the command that confirms it",
    )
    p.add_argument(
        "--confirm",
        default="",
        metavar="NAME",
        help="The source's name, which confirms the import or the undo without a prompt",
    )
    which = p.add_mutually_exclusive_group()
    which.add_argument(
        "--job",
        type=_job_id,
        metavar="JOB",
        help="Pick up a job started earlier: wait for its preview, print its counts and confirm it",
    )
    which.add_argument(
        "--cancel", type=_job_id, metavar="JOB", help="Stop a job; what it wrote stays"
    )
    which.add_argument(
        "--undo",
        type=_job_id,
        metavar="JOB",
        help="Remove the documents a job wrote that nothing has rewritten since; importing "
        "the archive again brings them back",
    )
    p.add_argument(
        "--wait", action="store_true", help="Follow the confirmed import or undo to its end"
    )
    p.add_argument("--json", action="store_true", help="Print the answers as one JSON document")
    p.set_defaults(func=_cmd_import_archive)


def _instant(text: str) -> datetime:
    """An ISO date or time, UTC when it names no offset."""
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO date or time: {text!r}") from None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _job_id(text: str) -> str:
    from server.knowledge.domain.archive_jobs import JOB_ID

    if not JOB_ID.fullmatch(text):
        raise argparse.ArgumentTypeError(f"not a job id (ai_ and 24 hex digits): {text!r}")
    return text


def _form(args: argparse.Namespace) -> str:
    """What the flags ask for: `import`, `job`, `cancel` or `undo`; '' once the line that
    refuses their combination is printed."""
    picked = "job" if args.job else "cancel" if args.cancel else "undo" if args.undo else ""
    form = "import" if args.archive else picked
    why = ""
    if not form:
        why = "give ARCHIVE, --job, --cancel or --undo"
    elif args.archive and picked:
        why = "--job, --cancel and --undo take no ARCHIVE"
    elif form != "import" and (args.channel or args.since or args.until):
        why = "--channel, --since and --until go with ARCHIVE"
    elif form == "cancel" and (args.dry_run or args.confirm or args.wait):
        why = "--cancel is given alone"
    elif form == "undo" and args.dry_run:
        why = "--undo counts what it removes before it asks; it takes --confirm and --wait"
    elif args.dry_run and (args.confirm or args.wait):
        why = "--dry-run confirms nothing and has no run to wait for"
    elif args.since and args.until and args.since >= args.until:
        why = "--since must be before --until"
    if why:
        print(why, file=sys.stderr)
    return "" if why else form


@dataclass(frozen=True, slots=True)
class _Export:
    """The export an import uploads, open for reading, with its size taken once."""

    path: Path
    file: IO[bytes]
    size: int
    channels: tuple[str, ...]


def _cmd_import_archive(args: argparse.Namespace) -> int:
    """The command. With `--json` its document is printed whatever the exit: `{}` when the
    flags, the export or the session stop it before any request."""
    doc: dict[str, Any] = {}
    try:
        return _command(args, doc)
    finally:
        if args.json:
            print(json.dumps(doc, indent=2, sort_keys=True))


def _command(args: argparse.Namespace, doc: dict[str, Any]) -> int:
    form = _form(args)
    if not form:
        return 2
    if form != "import":
        return _run(args, form, None, doc)
    path = Path(args.archive)
    try:
        f = path.open("rb")
    except OSError as e:
        print(f"{args.archive}: cannot read it ({e.strerror})", file=sys.stderr)
        return 2
    with f:
        size = os.fstat(f.fileno()).st_size
        if not size:
            print(f"{args.archive}: the file is empty", file=sys.stderr)
            return 2
        channels = _channel_ids(f, path, args.channel)
        if channels is None:
            return 2
        return _run(args, form, _Export(path, f, size, channels), doc)


def _run(args: argparse.Namespace, form: str, export: _Export | None, doc: dict[str, Any]) -> int:
    principal = _principal(args)
    if principal is None:
        return 2
    run = _Run(args, *principal, doc=doc, job_id=args.job or args.cancel or args.undo or "")
    try:
        if form == "cancel":
            return run.cancel()
        if form == "undo":
            return run.undo()
        if export is None:
            return run.pick_up()
        return run.import_archive(export)
    except KeyboardInterrupt:  # the upload and a wait print their own line
        print(f"\n{run.interruption_line()}", file=sys.stderr)
        return 130
    finally:
        if not args.json:
            print_notes(*run.noted)


def _channel_ids(f: IO[bytes], path: Path, values: Sequence[str]) -> tuple[str, ...] | None:
    """The `--channel` values as channel ids, in the order given and each once: an id as
    given, a name, with or without its `#`, looked up in the export's channel lists. None
    once a name the export does not hold, or lists that cannot be read, are printed."""
    names = [v.removeprefix("#") for v in values if not _is_channel_id(v)]
    held = _export_channels(f, path) if names else {}
    if held is None:
        return None
    if missing := [n for n in names if n not in held]:
        shown = ", ".join(_one_line(n) for n in list(held)[:NAMES_SHOWN]) or "no channel"
        print(
            f"No channel named {_one_line(missing[0])} in {path.name}; the export holds: {shown}",
            file=sys.stderr,
        )
        return None
    ids = [v if _is_channel_id(v) else held[v.removeprefix("#")] for v in values]
    return tuple(dict.fromkeys(ids))


def _is_channel_id(value: str) -> bool:
    """Whether a `--channel` value is a channel's or a private group's id, by the rule the
    export's channel lists are read with (a direct message is never imported); any other
    value is a name."""
    from server.knowledge.domain.slack import CONVERSATION_RE

    return not value.startswith("D") and CONVERSATION_RE.fullmatch(value) is not None


def _export_channels(f: IO[bytes], path: Path) -> dict[str, str] | None:
    """The ids of the export's channels by name, from `channels.json` and `groups.json`:
    the ZIP's directory and those two members are read, no day file. None once the reason
    they cannot be read is printed."""
    from server.knowledge.domain.slack_archive import (
        MEMBER_MAX_BYTES,
        parse_channels,
        plan_members,
    )

    held: dict[str, str] = {}
    try:
        with zipfile.ZipFile(f) as archive:
            plan = plan_members(archive.namelist())
            if plan.channels_json is None:
                print(
                    f"{path.name} holds no channel list: it is no workspace export", file=sys.stderr
                )
                return None
            groups = [n for n in plan.conversation_lists if n == plan.prefix + "groups.json"]
            for member in (plan.channels_json, *groups):
                if archive.getinfo(member).file_size > MEMBER_MAX_BYTES:
                    raise ValueError(f"{member} is over {MEMBER_MAX_BYTES // 2**20} MiB")
                for channel in parse_channels(archive.read(member)):
                    held.setdefault(channel.name, channel.channel_id)
    except Exception as e:  # noqa: BLE001 — a file zipfile cannot read is bad input, not a crash
        print(
            f"{path.name}: cannot read its channel list ({type(e).__name__}: {e})", file=sys.stderr
        )
        return None
    return held


def _source_command(args: argparse.Namespace, verb: str, after: Sequence[str]) -> str:
    """A command on the run's source for the person to run next, with the run's server,
    profile and org. A top-level function, so the printer census reads its words."""
    words = ["loom", "knowledge", "source", verb, *option("--namespace", args.namespace)]
    words += option("--name", str(args.name))
    return printed_command(words, session_words(args), after)


@dataclass(slots=True)
class _Run:
    """One run of the command: who calls which server, and the answers it keeps."""

    args: argparse.Namespace
    token: str
    org: str
    # The `--json` document: each op's answers under its name.
    doc: dict[str, Any] = field(default_factory=dict)
    # The answers whose notes the text form prints at the end (`print_notes`).
    noted: list[dict[str, Any]] = field(default_factory=list)
    # The job the flags or the dry run named; '' until one does.
    job_id: str = ""
    # Whether the dry run over the uploaded parts was sent, which may record a job before
    # its answer names it.
    dry_run_sent: bool = False

    @property
    def name(self) -> str:
        return str(self.args.name)

    # ---- requests -----------------------------------------------------------------

    def send(
        self, op: str, body: dict[str, Any], data: bytes | None = None
    ) -> tuple[int, dict[str, Any]]:
        """The one request on the wire: `op` for the source with `body`, or, with `data`,
        the upload route with `body` as its query and `data` as its raw body."""
        scope = {"org": self.org, "namespace": self.args.namespace}
        if data is None:
            body = {**scope, "name": self.name, **body}
            return post_op(self.args.server_url, op, body, self.token)
        url = f"{self.args.server_url.rstrip('/')}/v1/{op}?{urlencode({**scope, **body})}"
        return post_bytes(url, data, self.token, timeout=UPLOAD_TIMEOUT_S)

    def call(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """The op for the source with `body`, its answer kept in the document."""
        status, out = self.send(OP, body)
        self.doc.setdefault(OP, []).append(_kept(status, out))
        return status, out

    def read(self) -> tuple[int, dict[str, Any]]:
        """The source's inspect answer, which the document keeps the last of."""
        status, out = self.send(INSPECT, {})
        self.doc[INSPECT] = _kept(status, out)
        return status, out

    def refused(self, op: str, status: int, out: Mapping[str, Any]) -> int:
        """A refusal's line, or no answer's, on standard error; 1."""
        if status == 0:
            line = f"{op} → no Loom answer: {out.get('detail', '')}"
        else:
            line = f"{op} → {detail_line(status, _phrase(status), answered_detail(out))}"
        print(line, file=sys.stderr)
        if status == 401 and not self.token:
            print(not_signed_in(self.args), file=sys.stderr)
        return 1

    def applied(self, out: dict[str, Any], body: Mapping[str, Any], *, recorded: str = "") -> bool:
        """Whether the server applied each field of `body`; the not-applied line when not.
        For a request that recorded the job `recorded`, which stands without those fields,
        the line names that job and the command that stops it, never the request again."""
        then = THEN_RETRY
        if recorded and (missed := unapplied(out, body)):
            cancel = self.command("--cancel", recorded)
            then = f"{stored_without(missed, f'job {recorded}')}; stop it with: {cancel}"
        if refuse_unapplied(out, body, then=then) is not None:
            return False
        self.noted.append(out)
        return True

    # ---- what the person reads ------------------------------------------------------

    def say(self, line: str) -> None:
        """A line of the result: standard output, or standard error beside `--json`."""
        print(line, file=sys.stderr if self.args.json else sys.stdout)

    def command(self, *after: str, verb: str = "import-archive") -> str:
        return _source_command(self.args, verb, after)

    def confirm_command(self, job_id: str) -> str:
        """The one command that confirms a job's preview. At a terminal it prints the counts
        and asks for the name, so it carries no hash; off one, where nothing can ask, it
        carries `--confirm`."""
        named = () if _on_terminal() else option("--confirm", self.name)
        return self.command("--job", job_id, *named)

    def show_counts(self, job: Mapping[str, Any]) -> None:
        for line in _count_lines(job):
            self.say(line)

    def interruption_line(self) -> str:
        """What a Ctrl-C between two requests leaves: the job named so far goes on in the
        server as the last request left it, and `--job` shows where it stands. A dry run
        sent and not yet answered may have recorded a job, which a run again names before
        it uploads anything; before it is sent, nothing is uploaded or recorded."""
        if self.job_id:
            again = self.command("--job", self.job_id)
            return (
                f"Stopped. Job {self.job_id} goes on in the server; see where it stands with: "
                + again
            )
        if self.dry_run_sent:
            return (
                "Stopped before the server named a job. Run the command again: it names the "
                "source's open job, one the dry run may have recorded, before it uploads "
                "anything."
            )
        return "Stopped before anything was uploaded or recorded."

    def unlisted(self, job_id: str, lead: str) -> int:
        """`job_id` missing from inspect's jobs, which are the source's open one, a preview
        waiting for its confirm and those that changed last: `lead`, then the command that
        lists them, on standard error; 1."""
        listed = self.command(verb="inspect")
        print(
            f"{lead} among the jobs inspect lists on {self.name}; list them with: {listed}",
            file=sys.stderr,
        )
        return 1

    def typed_name(self, prompt: str) -> str | None:
        """The name that confirms: `--confirm`'s, else the one typed at the terminal on
        standard error ('' at the end of input or on Ctrl-C). None off a terminal with no
        `--confirm`, where nothing can ask."""
        if self.args.confirm:
            return str(self.args.confirm)
        if not _on_terminal():
            return None
        sys.stdout.flush()  # the counts the name confirms, before the prompt
        try:
            with contextlib.redirect_stdout(sys.stderr):  # input() prompts there
                return input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return ""

    # ---- an import ----------------------------------------------------------------

    def import_archive(self, export: _Export) -> int:
        jobs = self.source()
        if jobs is None or self.open_job(jobs):
            return 1
        limits = self.limits()
        if limits is None:
            return 1
        parts = self.parts(export, *limits)
        if parts is None:
            return 1
        self.name_preview(jobs, export)
        try:
            ids = self.upload(export, parts)
        except KeyboardInterrupt:
            print(f"\nStopped before the dry run: nothing was recorded. {_EXPIRE}", file=sys.stderr)
            return 130
        job = None if ids is None else self.dry_run(export, ids)
        if job is None:
            return 1
        waited = self.wait_for(self.job_id)
        return waited if isinstance(waited, int) else self.after_preview(waited)

    def source(self) -> list[dict[str, Any]] | None:
        """The source's jobs, once inspect shows a chat source on a server that lists them;
        None once the refusal is printed. A caller below namespace admin is answered no
        job, so the limits' probe tells the role."""
        from server.knowledge.domain.slack_archive import ARCHIVE_KINDS

        status, out = self.read()
        if status != 200:
            self.refused(INSPECT, status, out)
            return None
        kind = _text(out, "kind")
        jobs = out.get("archive_imports")
        if kind not in ARCHIVE_KINDS:
            line = f"{self.name} is a {kind} source; only a chat source imports a workspace export."
        elif not isinstance(jobs, list):
            line = _NOT_SERVED
        else:
            return [job for job in jobs if isinstance(job, dict)]
        print(line, file=sys.stderr)
        return None

    def limits(self) -> tuple[int, int] | None:
        """`max_bytes` and `max_parts` from a dry run with no parts, which writes nothing: the
        server answers MODE_REQUIRED once the role, the fleet and the org's job cap would let
        a dry run through. None once the refusal is printed: a 503 in the server's words,
        which say when to try again."""
        status, out = self.call({"dry_run": True, "upload_ids": []})
        detail = answered_detail(out)
        if status == 422 and isinstance(detail, dict) and detail.get("code") == "MODE_REQUIRED":
            max_bytes, max_parts = detail.get("max_bytes"), detail.get("max_parts")
            if type(max_bytes) is int and type(max_parts) is int:
                return max_bytes, max_parts
        self.refused(OP, status, out)
        return None

    def open_job(self, jobs: Sequence[Mapping[str, Any]]) -> bool:
        """Whether the source holds an open job, for which the dry run would be refused: its
        line, with the commands that follow it and stop it, is printed. Checked before the
        limits' probe, as the dry run checks it before the org's job cap: that job counts
        toward the cap, so the probe's `busy` would hide it."""
        from server.knowledge.domain.archive_jobs import STOPPABLE, is_open

        for job in jobs:
            state, job_id = _text(job, "state"), _text(job, "job_id")
            if not is_open(state):
                continue
            # A preview is waited for by `--job` itself; a run or an undo needs `--wait`.
            follow = self.command("--job", job_id, *([] if state == "previewing" else ["--wait"]))
            words = _lead(_words("states", state))
            line = f"Job {job_id} is {words} ({state}) on {self.name}; follow it with: {follow}"
            if state in STOPPABLE:
                line += f", or stop it with: {self.command('--cancel', job_id)}"
            print(line, file=sys.stderr)
            return True
        return False

    def name_preview(self, jobs: Sequence[Mapping[str, Any]], export: _Export) -> None:
        """A preview waiting for its confirm, named with the command that confirms it once
        the export is within the limits, before the upload replaces it."""
        for job in jobs:
            if _text(job, "state") == "previewed":
                job_id, documents = _text(job, "job_id"), _planned(job)
                print(
                    f"Job {job_id} holds a preview of {documents:,} documents, ready until "
                    f"{_local(_text(job, 'preview_expires_at'))}; confirm it instead with: "
                    f"{self.confirm_command(job_id)}. Uploading {export.path.name} replaces "
                    "that preview.",
                    file=sys.stderr,
                )

    def parts(self, export: _Export, max_bytes: int, max_parts: int) -> int | None:
        """The parts the export is sent in, or None once the limit it is over is printed."""
        from server.knowledge.domain.slack_archive import TOO_LARGE_REMEDY, gib

        parts = math.ceil(export.size / ARCHIVE_PART_BYTES)
        name = export.path.name
        if export.size > max_bytes:
            line = (
                f"{name} is {gib(export.size)} GiB; this server imports exports up to "
                f"{gib(max_bytes)} GiB. {_sentence(TOO_LARGE_REMEDY)}"
            )
        elif parts > max_parts:
            # The part bound is the wire's, which no setting raises.
            line = (
                f"{name} needs {parts:,} parts; this server takes at most {max_parts:,} parts "
                f"of {_mib(ARCHIVE_PART_BYTES)}. Export a shorter date range."
            )
        else:
            return parts
        print(line, file=sys.stderr)
        return None

    def upload(self, export: _Export, parts: int) -> list[str] | None:
        """The export's parts, each read and sent on its own so the file is never held
        whole: their upload ids in order, or None once the failure is printed. The size was
        taken once; a file that changes under the upload stops it."""
        ids: list[str] = []
        sent = 0
        export.file.seek(0)
        for i in range(1, parts + 1):
            chunk = export.file.read(ARCHIVE_PART_BYTES)
            if len(chunk) != min(ARCHIVE_PART_BYTES, export.size - sent):
                break
            upload_id = self.send_part(export.path.name, i, parts, chunk)
            if upload_id is None:
                return None
            ids.append(upload_id)
            sent += len(chunk)
            print(
                f"uploaded part {i}/{parts} ({_mib(sent)} of {_mib(export.size)})", file=sys.stderr
            )
        if sent == export.size and os.fstat(export.file.fileno()).st_size == export.size:
            return ids
        print(_CHANGED.format(file=export.path.name), file=sys.stderr)
        return None

    def send_part(self, name: str, i: int, parts: int, chunk: bytes) -> str | None:
        """Part `i` sent with its SHA-256, the same bytes again after no answer, a 429 or a
        503, up to UPLOAD_TRIES sends; its upload id, or None once the failure is printed."""
        sha = hashlib.sha256(chunk).hexdigest()
        query = {
            "filename": f"{name}.part{i:04d}",
            "content_type": "application/octet-stream",
            "sha256": sha,
        }
        for attempt in range(1, UPLOAD_TRIES + 1):
            status, out = self.send(UPLOAD, query, chunk)
            if status not in RESENT or attempt == UPLOAD_TRIES:
                break
            wait = _retry_after(out) or UPLOAD_BACKOFF_S[attempt - 1]
            why = _why(status, out)
            print(f"part {i} not stored ({why}); sending it again in {wait:g} s", file=sys.stderr)
            sleep(wait)
        upload_id = out.get("upload_id")
        if status == 201 and out.get("sha256") == sha and isinstance(upload_id, str):
            self.doc.setdefault(UPLOAD, []).append(
                {"part": i, "upload_id": upload_id, "sha256": sha}
            )
            return upload_id
        # A part not stored as sent is kept too, so a script that reads the document after
        # exit 1 sees which part failed and why.
        failed: dict[str, Any] = {"part": i, "sha256": sha, **_kept(status, out)}
        if status == 201:
            # The id and the hash the server stored the part under.
            failed |= {"upload_id": upload_id, "stored_sha256": out.get("sha256")}
            line = f"Part {i} of {parts} was stored under another hash. {_EXPIRE}"
        elif status == 413:
            line = (
                f"Part {i} of {parts} ({_mib(len(chunk))}) is over the server's upload limit "
                "(knowledge_upload_max_bytes); ask an operator to raise it."
            )
        elif status in RESENT:
            line = (
                f"Part {i} of {parts} was not stored after {UPLOAD_TRIES} tries: "
                f"{_why(status, out)}. {_EXPIRE}"
            )
        else:
            self.refused(UPLOAD, status, out)
            line = _EXPIRE
        self.doc.setdefault(UPLOAD, []).append(failed)
        print(line, file=sys.stderr)
        return None

    def dry_run(self, export: _Export, ids: list[str]) -> dict[str, Any] | None:
        """The dry run over the uploaded parts: the job it recorded, or None once the
        refusal, or a field the server did not apply, is printed."""
        body: dict[str, Any] = {"upload_ids": ids, "dry_run": True}
        if export.channels:
            body["channels"] = list(export.channels)
        for key in ("since", "until"):
            if (when := getattr(self.args, key)) is not None:
                body[key] = when.isoformat()
        self.dry_run_sent = True
        status, out = self.call(body)
        if status != 200:
            self.refused(OP, status, out)
            return None
        job = _job_of(out)
        self.job_id = _text(job, "job_id")
        if not self.applied(out, body, recorded=self.job_id):
            return None
        # A preview with zero counts for a while is the turn not started yet, not a hang.
        self.say(
            f"Preview job {self.job_id} recorded; it runs in the source's sync turns, "
            f"{_starting(out)}."
        )
        return job

    def wait_for(
        self, job_id: str, *, following: bool = False, first: dict[str, Any] | None = None
    ) -> dict[str, Any] | int:
        """The job read every POLL_S until it is no longer open (`archive_jobs.is_open`, the
        rule the server applies to a source's one open job), with no time limit of its own:
        a job that waits too long stalls on the server. `first` is the job as the caller
        just read it, which stands for the first read. Each change of its state or pause is
        printed, and each rise of its counts. The job as last read, or the exit status once
        the reason is printed (`poll`); on Ctrl-C the job goes on, and the command that
        picks it up is printed (130)."""
        from server.knowledge.domain.archive_jobs import is_open

        shown = ""
        risen = (0, 0, 0)
        job: dict[str, Any] | int | None = first
        try:
            while True:
                while job is None:
                    job = self.poll(job_id, following=following)
                if isinstance(job, int):
                    return job
                if (line := _state_line(job)) != shown:
                    print(line, file=sys.stderr)
                    shown = line
                figures, progress = _progress(job)
                if progress and figures != risen:
                    print(progress, file=sys.stderr)
                    risen = figures
                if not is_open(_text(job, "state")):
                    return job
                sleep(POLL_S)
                job = None
        except KeyboardInterrupt:
            way_back = self.way_back(job_id, following=following)
            print(f"\nJob {job_id} goes on in the server; {way_back}", file=sys.stderr)
            return 130

    def poll(self, job_id: str, *, following: bool) -> dict[str, Any] | int | None:
        """One read of a followed job: the job; None once no answer, a 429 or a 503 is
        printed and the wait it names, or POLL_S, is over, so the job is read again, as a
        part is sent again; or the exit status once the reason is printed: a refusal, with
        the command that picks the job up, or a job inspect no longer lists (1)."""
        status, out = self.read()
        if status in RESENT:
            wait = _retry_after(out) or POLL_S
            why = _why(status, out)
            print(f"job {job_id} not read ({why}); reading it again in {wait:g} s", file=sys.stderr)
            sleep(wait)
            return None
        if status != 200:
            self.refused(INSPECT, status, out)
            way_back = self.way_back(job_id, following=following)
            print(f"Job {job_id} was not read; {way_back}", file=sys.stderr)
            return 1
        job = _job_in(out, job_id)
        return self.unlisted(job_id, f"Job {job_id} is no longer") if job is None else job

    def way_back(self, job_id: str, *, following: bool) -> str:
        """The command that picks a followed job up again, after what it does: `--job`, with
        `--wait` while a run or an undo is followed."""
        lead = "follow it with" if following else "see its counts and confirm it with"
        return f"{lead}: {self.command('--job', job_id, *(['--wait'] if following else []))}"

    def after_preview(self, job: dict[str, Any]) -> int:
        """A preview that ended, its state already printed: its counts, then for one ready
        with documents the confirm, or with `--dry-run` the command that confirms it. 0 for
        a preview with nothing to import; 1 for one that ended otherwise."""
        self.show_counts(job)
        if _text(job, "state") != "previewed":
            return 1
        if not _planned(job):
            self.say("Nothing to import.")
            return 0
        if self.args.dry_run:
            by = _local(_text(job, "preview_expires_at"))
            self.say(f"Confirm by {by} with: {self.confirm_command(_text(job, 'job_id'))}")
            return 0
        return self.confirm(job)

    def confirm(self, job: dict[str, Any]) -> int:
        """The preview confirmed by the source's name with the job's own hash, then with
        `--wait` its run followed. Nothing is sent for a name other than the source's."""
        job_id = _text(job, "job_id")
        by, again = _local(_text(job, "preview_expires_at")), self.confirm_command(job_id)
        typed = self.typed_name(f"Type {self.name} to import {_planned(job):,} documents: ")
        if not typed:
            lead = "Confirm" if typed is None else "Nothing was imported; confirm"
            print(f"{lead} by {by} with: {again}", file=sys.stderr)
            return 1
        if not _same_name(typed, self.name):
            print(f"Nothing was imported: the name to type is {self.name}.", file=sys.stderr)
            print(f"Confirm by {by} with: {again}", file=sys.stderr)
            return 1
        body = {"confirm": typed, "preview_sha256": _text(job, "preview_sha256")}
        status, out = self.call(body)
        if status != 200:
            return self.confirm_refused(by, again, status, out)
        if not self.applied(out, body):
            return 1
        self.say(
            f"Import job {job_id} confirmed; it runs in the source's sync turns, {_starting(out)}."
        )
        return self.follow(job_id, undo=False) if self.args.wait else 0

    def confirm_refused(self, by: str, again: str, status: int, out: dict[str, Any]) -> int:
        """A refused confirm, and the way back: a newer preview's counts and its command, or
        the dry run again for a preview that is gone; for a server too busy, an undo under
        way or no answer, the preview kept ready (a confirm that landed unanswered is shown
        by the same command, and a second one records nothing). 1."""
        detail = _object(answered_detail(out))
        if status == 409 and detail.get("reason") == "preview_stale":
            # The server's words ask for a hash this command never shows: the way back is
            # the newer preview's command, or the dry run again.
            newer = _object(detail.get("job"))
            if _text(newer, "state") == "previewed":
                newer_id = _text(newer, "job_id")
                print(
                    f"Nothing was imported: job {newer_id} holds a newer preview of {self.name}.",
                    file=sys.stderr,
                )
                self.show_counts(newer)
                print(f"Confirm it with: {self.confirm_command(newer_id)}", file=sys.stderr)
            else:
                lead = _state_line(newer) if newer else "The preview expired or no longer matches."
                print(f"{lead} Run the dry run again.", file=sys.stderr)
            return 1
        if status == 0:
            print("No answer from the server.", file=sys.stderr)
        else:
            self.refused(OP, status, out)
        if status in (0, 503) or detail.get("code") == "IMPORT_IN_PROGRESS":
            print(f"The preview stays ready until {by}; confirm it with: {again}", file=sys.stderr)
        return 1

    def follow(self, job_id: str, *, undo: bool, first: dict[str, Any] | None = None) -> int:
        """A confirmed import or undo followed to its end, from `first` when the caller just
        read it, its states printed by the wait, then its figures: 0 when it ends `done`, or
        `undone` for an undo."""
        job = self.wait_for(job_id, following=True, first=first)
        if isinstance(job, int):
            return job
        if undo:
            self.say(_undo_line(job))
        else:
            self.show_counts(job)
        return 0 if _text(job, "state") == ("undone" if undo else "done") else 1

    # ---- a job started earlier, a cancel and an undo ----------------------------------

    def pick_up(self) -> int:
        """`--job`: a job started earlier. A preview is waited for and then confirmed with
        the job's own hash; any other job is printed with its counts, and with `--wait` an
        open one (`archive_jobs.is_open`, which counts a state this build does not know) is
        followed to its end. 0 for a job open, done or undone."""
        from server.knowledge.domain.archive_jobs import UNDOING, is_open

        jobs = self.source()
        if jobs is None:
            return 1
        job_id = str(self.args.job)
        job = next((j for j in jobs if _text(j, "job_id") == job_id), None)
        if job is None:
            return self.unlisted(job_id, f"Job {job_id} is not")
        state = _text(job, "state")
        if state == "previewing":
            waited = self.wait_for(job_id, first=job)
            return waited if isinstance(waited, int) else self.after_preview(waited)
        if self.args.wait and is_open(state):
            # The wait prints the state it starts from, and the figures once the job ends.
            return self.follow(job_id, undo=state in UNDOING, first=job)
        self.say(_state_line(job))
        if state == "previewed":
            return self.after_preview(job)
        self.show_counts(job)
        return 0 if is_open(state) or state in ("done", "undone") else 1

    def cancel(self) -> int:
        body = {"cancel_job": str(self.args.cancel)}
        status, out = self.call(body)
        if status != 200:
            return self.refused(OP, status, out)
        if not self.applied(out, body):
            return 1
        job = _job_of(out)
        self.say(f"Job {_text(job, 'job_id')}: {_state_line(job)}")
        return 0

    def undo(self) -> int:
        """`--undo`: the dry run's count, the source's name, then the undo with that count's
        hash, and with `--wait` the undo followed. Nothing is sent for a name other than
        the source's."""
        job_id = str(self.args.undo)
        body: dict[str, Any] = {"undo_job": job_id, "dry_run": True}
        status, out = self.call(body)
        if status != 200:
            return self.refused(OP, status, out)
        if not self.applied(out, body):
            return 1
        counted = _object(_job_of(out).get("undo"))
        documents = _whole(counted.get("documents"))
        if not documents:
            self.say(
                "Nothing left to undo: every document this import wrote was removed or "
                "rewritten since."
            )
            return 0
        self.say(
            f"Undo removes {documents:,} documents job {job_id} wrote. Documents live sync "
            "rewrote since stay. To bring them back, import the archive again."
        )
        typed = self.typed_name(f"Type {self.name} to remove these documents: ")
        if typed is None:
            named = self.command("--undo", job_id, *option("--confirm", self.name))
            print(f"Remove them with: {named}", file=sys.stderr)
            return 1
        if not _same_name(typed, self.name):
            print(f"Nothing was removed: the name to type is {self.name}.", file=sys.stderr)
            return 1
        body = {
            "undo_job": job_id,
            "confirm": typed,
            "preview_sha256": _text(counted, "preview_sha256"),
        }
        status, out = self.call(body)
        if status != 200:
            # The server's words for a stale count ask for a hash this command never shows:
            # the way back is the new count, or the undo again.
            if (stale := _stale_undo(status, out)) is None:
                return self.refused(OP, status, out)
            print(stale, file=sys.stderr)
            return 1
        if not self.applied(out, body):
            return 1
        self.say(
            f"Undo of job {job_id} confirmed; it runs in the source's sync turns, {_starting(out)}."
        )
        return self.follow(job_id, undo=True) if self.args.wait else 0


def _stale_undo(status: int, out: Mapping[str, Any]) -> str | None:
    """For an undo confirm refused as stale, its new count when the server counted, else
    that the count is gone; None for any other refusal."""
    detail = _object(answered_detail(out))
    if status != 409 or detail.get("reason") != "preview_stale":
        return None
    counted = detail.get("undo")
    if isinstance(counted, dict):
        return f"The documents changed since this count: {_whole(counted.get('documents')):,} now."
    return "This count expired or was replaced; run the undo again."


# ---- an answer in words ---------------------------------------------------------------


def _count_lines(job: Mapping[str, Any]) -> list[str]:
    """A job's figures, as the dashboard's Jobs section reads them. Only a confirmed import
    writes, so until its import starts they are its preview's: to write, or, for a job that
    ended unconfirmed, what would have been written. A job whose preview is not ready holds
    only what that preview counted so far, and one that ended so wrote nothing. Channels,
    messages, threads and documents; the messages skipped per reason and the day files
    never read per reason, most first, each in the dashboard's words with its code; the
    live status of each channel the source does not read live; and the setting behind a
    count that has one, and before it, for a count past the org's limit, the op that sets
    the org's own. [] for counts with nothing in them yet."""
    from server.knowledge.domain.archive_jobs import ARCHIVE_SETTINGS, is_open

    state, preview = _text(job, "state"), job.get("preview")
    # A queued import has written nothing yet: its own counts are zero.
    written = bool(_text(job, "confirmed_at")) and state != "queued"
    previewed = not written and isinstance(preview, dict)
    held = _object(preview if previewed else job.get("counts"))
    n = {key: _whole(value) for key, value in held.items()}
    if not (n.get("channels_found") or n.get("messages") or n.get("days_total")):
        return []
    documents, live = n.get("documents", 0), n.get("documents_held_live", 0)
    if written:
        said = f"{documents:,} written"
    elif previewed:
        planned = "to write" if state in TO_WRITE else "would have been written"
        said = f"{documents:,} {planned}, {live:,} already held by live sync"
    elif is_open(state):
        said = f"{documents:,} counted so far, {live:,} already held by live sync"
    else:
        said = f"nothing written; {documents:,} counted before the preview ended"
    lines = [
        f"channels: {n.get('channels_found', 0):,} found, "
        f"{n.get('channels_importable', 0):,} importable",
        f"messages: {n.get('messages', 0):,} read, in {n.get('threads', 0):,} threads",
        f"documents: {said}",
    ]
    for title, key, unit in (
        ("skipped", "skipped", "messages"),
        ("not read", "not_read", "day files"),
    ):
        reasons = _per_reason(held.get(key))
        lines += [f"{title}:"] if reasons else []
        for code, count in reasons:
            lines.append(f"  {_words('skip', code)} ({code}): {count:,} {unit}")
            if code == "org_full":
                # The default is no limit unless an operator sets one, so an org's own
                # limit is the one that usually holds it back.
                lines.append(
                    "    Limit: the org's own documents limit (/v1/admin/tenant_quota.set)"
                )
                lines.append(f"    Setting: {ARCHIVE_SETTINGS[code]}, for an org without its own")
            elif setting := ARCHIVE_SETTINGS.get(code):
                lines.append(f"    Setting: {setting}")
    channels = held.get("by_channel")
    unread = (
        [c for c in channels if isinstance(c, dict) and c.get("reason") == "not_read_live"]
        if isinstance(channels, list)
        else []
    )
    lines += ["not read live:"] if unread else []
    lines += [
        f"  #{_text(c, 'name')} ({_text(c, 'channel_id')}): "
        f"{_words('live_status', _text(c, 'live_status'))}"
        for c in unread
    ]
    return lines


def _per_reason(held: Any) -> list[tuple[str, int]]:
    """A per-reason count's entries above 0, most first, then by code."""
    if not isinstance(held, dict):
        return []
    counts = [(_one_line(str(code)), _whole(n)) for code, n in held.items()]
    return sorted([(code, n) for code, n in counts if n > 0], key=lambda c: (-c[1], c[0]))


def _progress(job: Mapping[str, Any]) -> tuple[tuple[int, int, int], str]:
    """The figures that rise while a job runs, and their line: an undo's removals, or the
    day files checked, the messages read and the documents. (0, 0, 0) for a job whose
    counts are not rising."""
    from server.knowledge.domain.archive_jobs import UNDOING

    state = _text(job, "state")
    if state not in RISING:
        return (0, 0, 0), ""
    if state in UNDOING:
        undo = _object(job.get("undo"))
        removed, held = _whole(undo.get("removed")), _whole(undo.get("held"))
        of = _whole(undo.get("confirmed")) or _whole(undo.get("documents"))
        line = f"removed {removed:,} of {of:,} documents; {held:,} kept by a legal hold"
        return (removed, held, _whole(undo.get("rewritten"))), line
    counts = _object(job.get("counts"))
    read, total = _whole(counts.get("days_read")), _whole(counts.get("days_total"))
    messages, documents = _whole(counts.get("messages")), _whole(counts.get("documents"))
    line = (
        f"checked {read:,} of {total:,} day files; {messages:,} messages read; "
        f"{documents:,} documents"
    )
    return (read, messages, documents), line


def _state_line(job: Mapping[str, Any]) -> str:
    """A job's state in words, then the error it ended on, why it waits and how an undo
    that gave it back its state ended, each a sentence with its codes. The reason's words
    follow the error's only for `archive_unreadable`: every other error's words carry their
    own remedy."""
    from server.knowledge.domain.archive_jobs import ENDED

    state = _text(job, "state")
    sentences = [f"{_words('states', state)} ({state})"]
    if error := _text(job, "error"):
        reason = _text(job, "error_reason")
        what = _words("errors", error)
        if error == "archive_unreadable" and reason:
            what += f": {_lead(_words('error_reasons', reason))}"
        sentences.append(f"{what} ({', '.join(c for c in (error, reason) if c)})")
    if paused := _text(job, "paused_reason"):
        sentences.append(f"{_words('paused', paused)} ({paused})")
    outcome = _text(_object(job.get("undo")), "outcome")
    if outcome in ("failed", "stalled") and state in ENDED and state != "undone":
        sentences.append(_words("undo_outcomes", outcome))
    return ". ".join(sentences) + "."


def _undo_line(job: Mapping[str, Any]) -> str:
    undo = _object(job.get("undo"))
    removed, held, rewritten = (_whole(undo.get(k)) for k in ("removed", "held", "rewritten"))
    return (
        f"Removed {removed:,} documents; {held:,} kept by a legal hold; {rewritten:,} "
        "rewritten or removed since the count."
    )


def _words(kind: str, code: str) -> str:
    """The dashboard's words for `code` among `kind`'s; a code this build does not know as
    sent."""
    from server.knowledge.domain.archive_jobs import ARCHIVE_WORDS

    return ARCHIVE_WORDS[kind].get(code, code)


# ---- small readers ----------------------------------------------------------------------


def _on_terminal() -> bool:
    """Whether a person can type the name: standard input is a terminal."""
    return sys.stdin.isatty()


def _same_name(typed: str, name: str) -> bool:
    """Whether `typed` names the source by the rule the server checks a confirm's name with."""
    from server.knowledge.domain.sources import normalize_name

    return normalize_name(typed) == normalize_name(name)


def _text(held: Mapping[str, Any], key: str) -> str:
    """A text field of an answer kept on its line; '' for one that is no text."""
    value = held.get(key)
    return _one_line(value) if isinstance(value, str) else ""


def _whole(value: Any) -> int:
    """A count; 0 for a value that is no whole number."""
    return value if type(value) is int else 0


def _object(value: Any) -> dict[str, Any]:
    """An answer's JSON object; {} for a value that is none."""
    return value if isinstance(value, dict) else {}


def _job_of(out: Mapping[str, Any]) -> dict[str, Any]:
    return _object(out.get("job"))


def _job_in(out: Mapping[str, Any], job_id: str) -> dict[str, Any] | None:
    """The inspect answer's entry for `job_id`, None when it lists none."""
    jobs = out.get("archive_imports")
    listed = jobs if isinstance(jobs, list) else []
    return next((j for j in listed if isinstance(j, dict) and j.get("job_id") == job_id), None)


def _planned(job: Mapping[str, Any]) -> int:
    """The documents a job's preview would write."""
    return _whole(_object(job.get("preview")).get("documents"))


def _kept(status: int, out: dict[str, Any]) -> dict[str, Any]:
    """An answer as the document keeps it: whole, or a refusal's status and Loom detail
    (another server's page is never kept)."""
    return out if status == 200 else {"status": status, "detail": answered_detail(out)}


def _retry_after(out: Mapping[str, Any]) -> float | None:
    """The wait a refusal names, in seconds."""
    detail = answered_detail(out)
    hint = detail.get("retry_after_s") if isinstance(detail, dict) else None
    if isinstance(hint, int | float) and not isinstance(hint, bool) and hint > 0:
        return float(hint)
    return None


def _why(status: int, out: Mapping[str, Any]) -> str:
    if status == 0:
        return f"no answer: {out.get('detail', '')}"
    return detail_line(status, _phrase(status), answered_detail(out))


def _starting(out: Mapping[str, Any]) -> str:
    starts = _text(out, "starts_after")
    return f"starting {_local(starts)}" if starts else "starting with the next one"


def _local(text: str) -> str:
    """An ISO time to the minute in the zone of the person who runs the command."""
    return _minute(text, None)


def _mib(n: int) -> str:
    return f"{n / 2**20:,.1f} MiB"


def _lead(text: str) -> str:
    """`text` with its first letter lowercase, to go on after a colon."""
    return text[:1].lower() + text[1:]


def _sentence(text: str) -> str:
    """`text` as a sentence: its first letter uppercase and a full stop."""
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")


__all__ = ["register_knowledge_source_archive_cli"]
