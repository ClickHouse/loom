#!/usr/bin/env python3
"""Record what Zoom answers for a cloud recording in its trash, and what Loom does with it.

Usage:
    ZOOM_SOURCE_CREDENTIAL='<the recording source's credential JSON>' \\
    ZOOM_ADMIN_CREDENTIAL='<JSON of an app that may trash and recover recordings>' \\
    LOOM_API_KEY=<namespace admin token> python dev/check_zoom_trash.py \\
        --uuid <a test meeting instance's uuid> [--org acme --namespace legal --source board-calls]

Both credentials are server-to-server apps of the account that holds the recording, as
`{"account_id", "client_id", "client_secret"}`. `ZOOM_SOURCE_CREDENTIAL` is the one the
recording source holds, with read scopes alone (its token exchange refuses any other, as
the source's does). `ZOOM_ADMIN_CREDENTIAL` may also trash and recover the account's
recordings (`cloud_recording:delete:meeting_recording:admin` and
`cloud_recording:update:recover_meeting_recordings:admin`). The script:

1. asks "get meeting recordings" (`GET /meetings/{uuid}/recordings`) about the instance
   with the source's token, which must answer it with a completed transcript file;
2. with `--source`, reads that Loom source (`knowledge.source.inspect`), which must not
   follow the store nor hold a pending change that turns following on: either would let
   its sweeps count the trashed recording missing and governance remove its copy;
3. moves the recording to the trash (`DELETE /meetings/{uuid}/recordings?action=trash`);
4. asks again with the source's token and records the answer;
5. with `--source`, starts a store check of the source (`knowledge.source.set_retention`
   with `start_store_check`) and waits until it ends; a start that answers a check running
   from before the trash waits that one out and starts another. The source should hold no
   transcript but this meeting's, and its server must run the `knowledge_store_check`
   worker. The check deletes nothing;
6. recovers the recording (`PUT /meetings/{uuid}/recordings/status`) unless Zoom refused
   to trash it (a 4xx but 429), whatever happened once the trash request was sent, a
   Ctrl-C, a SIGTERM or an unexpected error included, and asks a last time;
7. with `--source`, once Zoom answers the recording again, starts another store check, so
   the source's last check is not the one that saw the recording trashed.

Each answer of "get meeting recordings" is recorded as its status, the body's integer
`code` (an error's, or a success's that names one), the names of the body's fields and of
each file's, the values of the fields SAFE_FIELDS names, and `loom_reads`: what a store
check makes of it (`recording.recording_answer`; `refused`, `rate_limited` and `retry` for
the answers it takes before that, docs/architecture/source-governance.md). The trash and
recover answers are recorded with their status, and the code of an error or of a success
that names one. No answer's `message` is kept, since Zoom's can name a user, an account or
a meeting, so the report holds no link, id, person or passcode of Zoom's. The store check
is recorded as `knowledge.source.inspect` answers it, with `store_check_started` false
when every start answered a check already running: with this meeting's transcript alone in
the source, `missing_at_store` 1 means the check found the trashed recording missing. The
report is printed as JSON however the run ends, with `error` saying why it stopped early or
why its store check may not be one that ran after the trash.

Exit codes:
    0   the run ended with Zoom answering the recording with its transcript again
    1   the recording may still be in the trash: restore it from the trash in the Zoom web
        portal
    2   nothing was trashed: bad arguments, a refused credential, an instance with no
        transcript, a source that could act on the trash, or Zoom refused to trash it
A run stopped by a signal or an unexpected error exits with that error once the recording
is recovered and the report printed: its `after` says whether Zoom answers the recording.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import signal
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.clients import recording

ZOOM_API = "https://api.zoom.us/v2"
ZOOM_TOKEN_URL = "https://zoom.us/oauth/token"
POLL_S = 10.0  # how often a running store check is read
# The fields whose values the report keeps, of the body and of each file: none is a link,
# an id, a person, a topic or a passcode. Every other field is recorded by its name alone,
# so a trash mark the reference does not document still shows.
SAFE_FIELDS = (
    "deleted_time",
    "file_extension",
    "file_size",
    "file_type",
    "recording_count",
    "recording_type",
    "status",
    "total_size",
)
# What a store check makes of an answer it takes before `recording.recording_answer`.
TAKEN_FIRST = {401: "refused", 403: "unknown", 429: "rate_limited"}
START = "knowledge.source.set_retention"
INSPECT = "knowledge.source.inspect"


class Refused(Exception):
    """A precondition the run stops at, before anything is trashed."""


@dataclass
class Answer:
    """One answer of "get meeting recordings", as the report records it."""

    status: int
    code: int | None = None
    body: dict[str, Any] = field(default_factory=dict)
    files: list[dict[str, Any]] = field(default_factory=list)
    loom_reads: str = ""


@dataclass(frozen=True)
class Run:
    uuid: str
    source_credential: str
    admin_credential: str
    base_url: str = ""
    api_key: str = ""
    org: str = ""
    namespace: str = ""
    source: str = ""
    wait_s: float = 900.0


def loom_reads(status: int, code: int | None, body: Mapping[str, Any] | None) -> str:
    """What a store check makes of an answer (`store_check._Run.ask`): a server error, a
    redirect and a success that is no JSON object are asked again."""
    if status >= 500 or (status < 400 and (body is None or not 200 <= status < 300)):
        return "retry"
    return TAKEN_FIRST.get(status) or recording.recording_answer(status, code, body)


def body_of(resp: httpx.Response) -> dict[str, Any] | None:
    """The answer's JSON object; None for any other body."""
    try:
        body = resp.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def kept(fields: Mapping[str, Any]) -> dict[str, Any]:
    """An object's field names, and the values of its SAFE_FIELDS."""
    return {"keys": sorted(fields), **{k: fields[k] for k in SAFE_FIELDS if k in fields}}


def answer_of(resp: httpx.Response) -> Answer:
    """The answer as the report records it. Zoom names an error by its `code`, on a success
    too (code 200, "You do not have the right permissions")."""
    body = body_of(resp)
    fields = body or {}
    code = recording.body_code(body)
    files = [kept(f) for f in fields.get("recording_files") or [] if isinstance(f, dict)]
    reads = loom_reads(resp.status_code, code, body)
    return Answer(resp.status_code, code, kept(fields), files, reads)


def reply_of(resp: httpx.Response) -> dict[str, Any]:
    """A trash or recover answer as the report records it: its status, with the code of an
    error or of a success that names one."""
    code = recording.body_code(body_of(resp))
    if resp.is_success and code is None:
        return {"status": resp.status_code}
    return {"status": resp.status_code, "code": code}


async def admin_token(client: httpx.AsyncClient, credential: str) -> str:
    """An access token of the app that trashes and recovers: the source's exchange, with
    no read-only bound on its scopes."""
    try:
        app = json.loads(credential)
        account, basic = app["account_id"], f"{app['client_id']}:{app['client_secret']}"
    except (ValueError, KeyError, TypeError):
        raise Refused(
            "ZOOM_ADMIN_CREDENTIAL needs account_id, client_id and client_secret"
        ) from None
    resp = await client.post(
        ZOOM_TOKEN_URL,
        data={"grant_type": "account_credentials", "account_id": account},
        headers={"Authorization": "Basic " + base64.b64encode(basic.encode()).decode()},
    )
    try:
        return str(resp.raise_for_status().json()["access_token"])
    except (httpx.HTTPStatusError, ValueError, KeyError):
        raise Refused(f"the admin token exchange answered {resp.status_code}") from None


async def source_token(credential: str) -> str:
    try:
        return (await recording.zoom_token(credential)).token
    except recording.VendorError as e:
        raise Refused(f"the source's token exchange failed: {e}") from None


async def loom(
    client: httpx.AsyncClient, run: Run, op: str, body: dict[str, Any]
) -> dict[str, Any]:
    """A Loom op's answer; RuntimeError naming the op and its error otherwise."""
    resp = await client.post(
        f"{run.base_url.rstrip('/')}/v1/{op}",
        json={"org": run.org, "namespace": run.namespace, "name": run.source, **body},
        headers={"Authorization": f"Bearer {run.api_key}"},
    )
    if resp.status_code != 200:
        raise RuntimeError(f"{op} answered {resp.status_code}: {resp.text[:500]}")
    if (answer := body_of(resp)) is None:
        raise RuntimeError(f"{op} answered no JSON object")
    return answer


async def may_trash(client: httpx.AsyncClient, run: Run) -> None:
    """Step 2: Refused when the source follows the store or holds a pending change that
    turns following on."""
    source = await loom(client, run, INSPECT, {})
    changes = source.get("pending_changes") or []
    if source.get("follow_store") or any(c.get("cause") == "store_check" for c in changes):
        raise Refused(
            f"{run.source} follows the store, or will once its pending change applies: it "
            "would remove its copy of the trashed recording"
        )


async def check_ended(client: httpx.AsyncClient, run: Run, deadline: float) -> dict[str, Any]:
    """The source's store check once it is no longer running, or as it stands at
    `deadline` (event-loop time)."""
    loop = asyncio.get_running_loop()
    while True:
        check: dict[str, Any] = (await loom(client, run, INSPECT, {})).get("store_check") or {}
        if check.get("state") != "running" or loop.time() >= deadline:
            return check
        await asyncio.sleep(POLL_S)


async def started(client: httpx.AsyncClient, run: Run) -> bool:
    """Whether a start wrote a new check, rather than answering the one running."""
    return bool((await loom(client, run, START, {"start_store_check": True})).get("changed"))


async def store_check(client: httpx.AsyncClient, run: Run, report: dict[str, Any]) -> None:
    """Step 5: a store check of the source started after the trash, as it ended.
    `store_check_started` is false when every start answered a check already running, which
    may have begun before the trash; `error` says so, or that the check was still running
    at `--wait`."""
    deadline = asyncio.get_running_loop().time() + run.wait_s
    ours = await started(client, run)
    if not ours:  # the check running began before the trash
        await check_ended(client, run, deadline)
        ours = await started(client, run)
    report["store_check_started"] = ours
    report["store_check"] = check = await check_ended(client, run, deadline)
    if not ours:
        report["error"] = (
            "every start answered a store check already running: the one recorded may have "
            "begun before the trash"
        )
    elif check.get("state") == "running":
        report["error"] = "the store check was still running at --wait"


async def next_check(client: httpx.AsyncClient, run: Run) -> dict[str, Any]:
    """Step 7: a store check started once Zoom answers the recording again, which replaces
    the one that saw it trashed: following turned on from that one would remove the copy
    of a recording that exists. `started` is false when the start answered a check still
    running or failed (`error`)."""
    try:
        return {"started": await started(client, run)}
    except (httpx.HTTPError, RuntimeError) as e:
        return {"started": False, "error": f"{type(e).__name__}: {e}"}


async def asked(client: httpx.AsyncClient, url: str, token: str) -> Answer:
    return answer_of(await client.get(url, headers={"Authorization": f"Bearer {token}"}))


async def ready(
    client: httpx.AsyncClient, run: Run, url: str, report: dict[str, Any]
) -> tuple[str, dict[str, str]]:
    """Steps 1 and 2: the source's token and the admin app's headers; Refused when the
    recording is not one to trash."""
    reader = await source_token(run.source_credential)
    auth = {"Authorization": f"Bearer {await admin_token(client, run.admin_credential)}"}
    before = await asked(client, url, reader)
    report["before"] = asdict(before)
    if before.loom_reads != "present":
        raise Refused(
            f"Zoom answered {before.status} with code {before.code}, which Loom reads as "
            f"{before.loom_reads}, not a completed transcript file: nothing to trash"
        )
    if run.source:
        await may_trash(client, run)
    return reader, auth


async def while_trashed(
    client: httpx.AsyncClient, run: Run, url: str, token: str, report: dict[str, Any]
) -> None:
    """Steps 4 and 5; a failure Zoom, Loom or the network answers is recorded."""
    try:
        report["trashed"] = asdict(await asked(client, url, token))
        if run.source:
            await store_check(client, run, report)
    except (httpx.HTTPError, RuntimeError) as e:
        report["error"] = f"{type(e).__name__}: {e}"


async def check(client: httpx.AsyncClient, run: Run, report: dict[str, Any]) -> int:
    """The run's exit code; `report` records each answer as it comes."""
    url = f"{ZOOM_API}/meetings/{recording.uuid_path(run.uuid)}/recordings"
    try:
        reader, auth = await ready(client, run, url, report)
    except (Refused, RuntimeError, httpx.HTTPError) as e:
        report["error"] = str(e)
        return 2
    refused = landed = False
    try:
        trash = await client.delete(url, params={"action": "trash"}, headers=auth)
        report["trash"] = reply_of(trash)
        landed = trash.is_success
        # A 4xx refuses, but a rate limit or a server error can follow a trash that landed.
        refused = trash.is_client_error and trash.status_code != 429
        if landed:
            await while_trashed(client, run, url, reader, report)
        elif refused:
            report["error"] = "Zoom refused to trash the recording"
        else:
            report["error"] = f"the trash answered {trash.status_code}: recovered all the same"
    except httpx.HTTPError as e:  # it may have landed all the same
        report["error"] = f"the trash request got no answer: {e}"
    finally:  # a cancellation or an unexpected error goes on once the recording is recovered
        code = 2 if refused else await recovered(client, url, reader, auth, report)
    if landed and code == 0 and run.source:
        report["next_check"] = await next_check(client, run)
    return code


async def recovered(
    client: httpx.AsyncClient,
    url: str,
    reader: str,
    auth: dict[str, str],
    report: dict[str, Any],
) -> int:
    """Step 6: 0 when Zoom answers the recording with its transcript again, else 1."""
    try:
        recover = await client.put(f"{url}/status", json={"action": "recover"}, headers=auth)
        report["recover"] = reply_of(recover)
        after = await asked(client, url, reader)
    except httpx.HTTPError as e:
        report["recover_error"] = str(e)
        return 1
    report["after"] = asdict(after)
    return 0 if after.loom_reads == "present" else 1


async def main_async(run: Run) -> int:
    """The run's exit code; the report is printed however the run ends."""
    task = asyncio.current_task()
    assert task is not None  # asyncio.run's
    # SIGTERM cancels the run as Ctrl-C does, so the recording is recovered after either.
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    report: dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            return await check(client, run, report)
    finally:
        print(json.dumps(report, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--uuid", required=True, help="the test meeting instance's uuid")
    ap.add_argument("--org", default="")
    ap.add_argument("--namespace", default="")
    ap.add_argument("--source", default="", help="the Loom recording source to check")
    ap.add_argument("--wait", type=float, default=900.0, help="seconds the check may take")
    ap.add_argument("--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    args = ap.parse_args(argv)
    run = Run(
        uuid=args.uuid,
        source_credential=os.environ.get("ZOOM_SOURCE_CREDENTIAL", ""),
        admin_credential=os.environ.get("ZOOM_ADMIN_CREDENTIAL", ""),
        base_url=args.base_url,
        api_key=os.environ.get("LOOM_API_KEY", ""),
        org=args.org,
        namespace=args.namespace,
        source=args.source,
        wait_s=args.wait,
    )
    if not (run.source_credential and run.admin_credential):
        print("set ZOOM_SOURCE_CREDENTIAL and ZOOM_ADMIN_CREDENTIAL", file=sys.stderr)
        return 2
    if run.source and not (run.api_key and run.org and run.namespace):
        print("--source needs --org, --namespace and LOOM_API_KEY", file=sys.stderr)
        return 2
    if not recording.valid_uuid(run.uuid):
        print("--uuid is not a meeting instance uuid", file=sys.stderr)
        return 2
    return asyncio.run(main_async(run))


if __name__ == "__main__":
    raise SystemExit(main())
