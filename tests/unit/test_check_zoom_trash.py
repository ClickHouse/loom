"""dev/check_zoom_trash.py over a mock Zoom and Loom: it trashes the recording with the admin
app only when the Loom source could not act on the trash, asks with the source's token,
runs a store check started after the trash, recovers the recording whatever happened in
between, interruptions and unexpected errors included, starts another check once the
recording is back, and reports each answer as Loom reads it, with field names and codes but
no link and no message.
Exit 0 once Zoom answers the recording again, 1 while it may be in the trash, 2 when
nothing was trashed."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from dev import check_zoom_trash as script  # noqa: E402
from server.clients import recording  # noqa: E402

UUID = "/abcdef=="
PATH = "/v2/meetings/%252Fabcdef%253D%253D/recordings"  # encoded twice for its leading "/"
SOURCE_APP = json.dumps({"account_id": "a", "client_id": "src", "client_secret": "s"})
ADMIN_APP = json.dumps({"account_id": "a", "client_id": "adm", "client_secret": "s"})
TRASHED = "2026-12-12T09:00:00Z"
LINK = "https://files.zoom.us/rec/download/secret-link"
FILES = [
    {"file_type": "MP4", "status": "completed", "download_url": LINK},
    {"file_type": "TRANSCRIPT", "status": "completed", "download_url": LINK},
]
START = "knowledge.source.set_retention"
INSPECT = "knowledge.source.inspect"


class Zoom:
    """The recording's state and the requests seen; `trashed` is what "get meeting
    recordings" answers while the recording is in the trash."""

    def __init__(self, trashed: httpx.Response) -> None:
        self.in_trash = False
        self.trashed = trashed
        self.trash = httpx.Response(204)
        self.trash_lands = True
        self.recover = httpx.Response(200)
        self.recovers = True
        self.before = httpx.Response(200, json={"recording_files": FILES})
        self.requests: list[tuple[str, str, str]] = []  # (method, path, bearer)
        # What inspect answers before the trash, and the store check it answers after.
        self.source: dict[str, Any] = {"follow_store": False, "pending_changes": []}
        self.checks: list[dict[str, Any]] = []
        self.starts: list[bool] = []  # whether each start wrote a new check, in turn
        self.refused: dict[str, int] = {}  # op -> the status Loom refuses it with
        self.raises: dict[str, BaseException] = {}  # "DELETE" or an op -> what it raises
        self.cancel_at = ""  # "DELETE" or an op: the run is cancelled while it is out
        self.loom_ops: list[str] = []

    async def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "zoom.us":
            assert b"grant_type=account_credentials" in request.content
            return httpx.Response(200, json={"access_token": "admin-token"})
        if request.url.host == "loom.example":
            return await self._loom(request)
        bearer = request.headers.get("Authorization", "").removeprefix("Bearer ")
        path = request.url.raw_path.decode().split("?")[0]
        self.requests.append((request.method, path, bearer))
        return await self._zoom(request, path)

    async def _stop(self, at: str) -> None:
        """Cancel the run's task while the request `at` is out, as Ctrl-C and SIGTERM do,
        or raise what `raises` names for it."""
        if at == self.cancel_at:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            await asyncio.Event().wait()
        if at in self.raises:
            raise self.raises[at]

    async def _zoom(self, request: httpx.Request, path: str) -> httpx.Response:
        if request.method == "GET":
            return self.trashed if self.in_trash else self.before
        if request.method == "DELETE":
            assert request.url.params["action"] == "trash"
            self.in_trash = self.trash_lands
            await self._stop("DELETE")
            return self.trash
        assert path.endswith("/status") and json.loads(request.content) == {"action": "recover"}
        self.in_trash = self.in_trash and not self.recovers
        return self.recover

    async def _loom(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.loom_ops.append(op)
        body = json.loads(request.content)
        assert (body["org"], body["namespace"], body["name"]) == ("acme", "legal", "calls")
        assert request.headers["Authorization"] == "Bearer loom-key"
        if op in self.refused:
            return httpx.Response(self.refused[op], json={"detail": {"code": "BAD_CONFIG"}})
        await self._stop(op)
        if op == START:
            assert body["start_store_check"] is True
            return httpx.Response(200, json={"changed": self.starts.pop(0)})
        if not any(r[0] == "DELETE" for r in self.requests):
            return httpx.Response(200, json=self.source)
        return httpx.Response(200, json={**self.source, "store_check": self.checks.pop(0)})


def _check(state: str, check_id: str = "sc_1", **more: Any) -> dict[str, Any]:
    return {"state": state, "check_id": check_id, **more}


def _run(
    zoom: Zoom,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: str = "calls",
    report: dict[str, Any] | None = None,
    wait_s: float = 900.0,
) -> tuple[int, dict[str, Any]]:
    async def zoom_token(credential: str) -> recording.ZoomToken:
        assert credential == SOURCE_APP
        return recording.ZoomToken("source-token")

    monkeypatch.setattr(recording, "zoom_token", zoom_token)
    monkeypatch.setattr(script, "POLL_S", 0.0)
    report = {} if report is None else report
    run = script.Run(
        uuid=UUID,
        source_credential=SOURCE_APP,
        admin_credential=ADMIN_APP,
        base_url="https://loom.example",
        api_key="loom-key",
        org="acme",
        namespace="legal",
        source=source,
        wait_s=wait_s,
    )

    async def go() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(zoom.answer)) as client:
            return await script.check(client, run, report)

    return asyncio.run(go()), report


def test_a_404_with_code_3301_is_recorded_and_the_recording_recovered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301, "message": "There is no recording"}))
    zoom.starts = [True, True]
    zoom.checks = [_check("running", checked=0), _check("done", checked=1, missing_at_store=1)]
    code, report = _run(zoom, monkeypatch)
    assert code == 0
    assert report["trashed"] == {
        "status": 404,
        "code": 3301,
        "body": {"keys": ["code", "message"]},
        "files": [],
        "loom_reads": "not_found",
    }
    assert report["store_check"]["missing_at_store"] == 1 and report["store_check_started"]
    assert "error" not in report
    assert report["trash"] == {"status": 204} and report["recover"] == {"status": 200}
    assert report["after"]["loom_reads"] == "present"
    # Once the recording is back, another check replaces the one that saw it trashed.
    assert report["next_check"] == {"started": True}
    assert zoom.loom_ops == [INSPECT, START, INSPECT, INSPECT, START]
    # Zoom is read with the source's token alone; only trash and recover take the admin's.
    assert zoom.requests == [
        ("GET", PATH, "source-token"),
        ("DELETE", PATH, "admin-token"),
        ("GET", PATH, "source-token"),
        ("PUT", PATH + "/status", "admin-token"),
        ("GET", PATH, "source-token"),
    ]
    assert LINK not in json.dumps(report)


@pytest.mark.parametrize(
    ("files", "reads"),
    [
        ([{**f, "deleted_time": TRASHED} for f in FILES], "deleted"),
        (FILES, "present"),
    ],
)
def test_a_200_is_recorded_with_its_field_names_each_file_s_mark_and_how_loom_reads_it(
    files: list[dict[str, Any]], reads: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A mark the reference does not document shows by its name; a topic or link never does.
    body = {"recording_files": files, "topic": "Board call", "share_url": LINK, "trashed": 1}
    zoom = Zoom(httpx.Response(200, json=body))
    code, report = _run(zoom, monkeypatch, source="")
    assert code == 0 and "store_check" not in report and zoom.loom_ops == []
    assert report["trashed"]["loom_reads"] == reads
    assert report["trashed"]["body"] == {
        "keys": ["recording_files", "share_url", "topic", "trashed"]
    }
    assert report["trashed"]["files"] == [
        {"keys": sorted(f), **{k: f[k] for k in ("file_type", "status", "deleted_time") if k in f}}
        for f in files
    ]
    assert LINK not in json.dumps(report) and "Board call" not in json.dumps(report)


@pytest.mark.parametrize(
    ("answer", "code", "reads"),
    [
        # Zoom's message can name the user, so the report keeps the code alone.
        (httpx.Response(404, json={"code": 1001, "message": "No user: u-7f3a"}), 1001, "unknown"),
        (httpx.Response(404), None, "unknown"),
        (httpx.Response(429), None, "rate_limited"),
        (httpx.Response(503), None, "retry"),
        (httpx.Response(302), None, "retry"),  # a redirect, which Loom asks again
        (httpx.Response(200, json=[]), None, "retry"),  # no JSON object
        (httpx.Response(200, text="<html>"), None, "retry"),
        # The reference's success for a credential without the permission.
        (httpx.Response(200, json={"code": 200, "message": "no permission"}), 200, "unknown"),
    ],
)
def test_any_other_answer_is_recorded_as_the_check_takes_it(
    answer: httpx.Response, code: int | None, reads: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, report = _run(Zoom(answer), monkeypatch, source="")
    assert (report["trashed"]["code"], report["trashed"]["loom_reads"]) == (code, reads)
    assert "u-7f3a" not in json.dumps(report) and "permission" not in json.dumps(report)


def test_a_check_running_from_before_the_trash_is_waited_out_and_another_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.starts = [False, True, True]  # the first start answers the check running
    zoom.checks = [_check("done", "sc_0", missing_at_store=0), _check("done", missing_at_store=1)]
    _, report = _run(zoom, monkeypatch)
    assert report["store_check"]["check_id"] == "sc_1" and report["store_check_started"]
    assert zoom.loom_ops == [INSPECT, START, INSPECT, START, INSPECT, START]
    assert "error" not in report


# Fails when the script records a check it did not start, or one that outlasted --wait, as
# the check that ran after the trash.
@pytest.mark.parametrize(
    ("starts", "checks", "wait_s", "started", "error"),
    [
        # The check running before the trash still runs at the second start, or another
        # start landed once it ended.
        ([False, False, True], ["done", "done"], 900.0, False, "may have begun before"),
        ([True, True], ["running"], 0.0, True, "still running at --wait"),
    ],
)
def test_a_store_check_the_script_did_not_start_or_that_outlasts_the_wait_is_named(
    starts: list[bool],
    checks: list[str],
    wait_s: float,
    started: bool,
    error: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.starts, zoom.checks = starts, [_check(state) for state in checks]
    code, report = _run(zoom, monkeypatch, wait_s=wait_s)
    assert code == 0 and report["store_check_started"] is started and error in report["error"]
    assert report["store_check"]["state"] == checks[-1]
    assert report["recover"] == {"status": 200} and not zoom.in_trash


@pytest.mark.parametrize(
    ("source", "refused"),
    [
        ({"follow_store": True, "pending_changes": []}, {}),
        ({"follow_store": False, "pending_changes": [{"cause": "store_check"}]}, {}),
        ({}, {INSPECT: 403}),
    ],
)
def test_a_source_that_could_act_on_the_trash_has_nothing_trashed(
    source: dict[str, Any], refused: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.source, zoom.refused = source, refused
    code, report = _run(zoom, monkeypatch)
    assert code == 2 and report["error"]
    assert [r[0] for r in zoom.requests] == ["GET"] and zoom.loom_ops == [INSPECT]


def test_a_refused_check_is_recorded_and_the_recording_still_recovered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.refused = {START: 422}
    code, report = _run(zoom, monkeypatch)
    assert code == 0 and f"{START} answered 422" in report["error"]
    assert report["recover"] == {"status": 200} and not zoom.in_trash
    assert report["next_check"]["started"] is False and "422" in report["next_check"]["error"]


@pytest.mark.parametrize(
    ("at", "cancel", "requests"),
    [
        # The run's task cancelled, as Ctrl-C and SIGTERM do, while the trash request is out
        # or during the store check: the recover is a new request, which the one
        # cancellation does not reach. Then an unexpected error during the store check.
        ("DELETE", True, ["GET", "DELETE", "PUT", "GET"]),
        (START, True, ["GET", "DELETE", "GET", "PUT", "GET"]),
        (START, False, ["GET", "DELETE", "GET", "PUT", "GET"]),
    ],
)
def test_a_run_stopped_after_the_trash_was_sent_still_recovers_the_recording(
    at: str, cancel: bool, requests: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    if cancel:
        zoom.cancel_at = at
    else:
        zoom.raises = {at: TypeError("not a mapping")}
    report: dict[str, Any] = {}
    with pytest.raises(asyncio.CancelledError if cancel else TypeError):
        _run(zoom, monkeypatch, report=report)
    assert [r[0] for r in zoom.requests] == requests
    assert report["recover"] == {"status": 200} and report["after"]["loom_reads"] == "present"
    assert not zoom.in_trash and "next_check" not in report


def test_the_report_is_printed_when_the_run_stops_on_an_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def check(client: httpx.AsyncClient, run: script.Run, report: dict[str, Any]) -> int:
        report["after"] = {"loom_reads": "present"}
        raise asyncio.CancelledError

    monkeypatch.setattr(script, "check", check)
    run = script.Run(uuid=UUID, source_credential=SOURCE_APP, admin_credential=ADMIN_APP)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(script.main_async(run))
    # The uuid the run was given is Zoom's id of the meeting: the report leaves it out.
    assert json.loads(capsys.readouterr().out) == {"after": {"loom_reads": "present"}}


def test_an_instance_with_no_transcript_is_never_trashed(monkeypatch: pytest.MonkeyPatch) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.before = httpx.Response(200, json={"recording_files": FILES[:1]})
    code, report = _run(zoom, monkeypatch)
    assert code == 2 and report["error"] == (
        "Zoom answered 200 with code None, which Loom reads as no_transcript, not a completed "
        "transcript file: nothing to trash"
    )
    assert [r[0] for r in zoom.requests] == ["GET"] and zoom.loom_ops == []


# Fails when every first answer that is not a transcript is refused for the same reason:
# the operator needs the status Zoom gave the source's token.
@pytest.mark.parametrize(
    ("answer", "named"),
    [
        (httpx.Response(401, json={"code": 124}), "401 with code 124, which Loom reads as refused"),
        (httpx.Response(429), "429 with code None, which Loom reads as rate_limited"),
        (httpx.Response(404, json={"code": 3301}), "404 with code 3301, which Loom reads as not_"),
    ],
)
def test_a_first_answer_that_is_no_transcript_is_refused_with_its_status_and_reading(
    answer: httpx.Response, named: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.before = answer
    code, report = _run(zoom, monkeypatch)
    assert code == 2 and named in report["error"] and "nothing to trash" in report["error"]
    assert [r[0] for r in zoom.requests] == ["GET"] and zoom.loom_ops == []


def test_a_refused_trash_is_recorded_and_never_recovered(monkeypatch: pytest.MonkeyPatch) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.trash = httpx.Response(400, json={"code": 3303, "message": "not allowed"})
    zoom.trash_lands = False
    code, report = _run(zoom, monkeypatch)
    assert code == 2 and report["trash"] == {"status": 400, "code": 3303}
    assert "not allowed" not in json.dumps(report)
    assert [r[0] for r in zoom.requests] == ["GET", "DELETE"]


@pytest.mark.parametrize("status", [429, 503])
def test_a_trash_answered_with_a_rate_limit_or_a_server_error_is_recovered_all_the_same(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.trash = httpx.Response(status)  # which may follow a trash that landed
    code, report = _run(zoom, monkeypatch)
    assert code == 0 and report["trash"] == {"status": status, "code": None}
    assert [r[0] for r in zoom.requests] == ["GET", "DELETE", "PUT", "GET"]
    assert not zoom.in_trash and zoom.loom_ops == [INSPECT]


def test_a_trash_request_with_no_answer_is_recovered_all_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.raises = {"DELETE": httpx.ReadTimeout("no answer")}  # after the trash landed
    code, report = _run(zoom, monkeypatch)
    assert code == 0 and report["error"] == "the trash request got no answer: no answer"
    assert [r[0] for r in zoom.requests] == ["GET", "DELETE", "PUT", "GET"]
    assert not zoom.in_trash and "next_check" not in report


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        (404, 3301, "no recording"),
        (200, 200, "no permission"),  # the reference's success for a credential without it
    ],
)
def test_a_recording_still_in_the_trash_exits_1(
    status: int, code: int, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    zoom = Zoom(httpx.Response(404, json={"code": 3301}))
    zoom.recovers = False
    zoom.recover = httpx.Response(status, json={"code": code, "message": message})
    exit_code, report = _run(zoom, monkeypatch, source="")
    assert exit_code == 1 and report["after"]["loom_reads"] == "not_found"
    assert report["recover"] == {"status": status, "code": code}
    assert message not in json.dumps(report)


def test_missing_credentials_or_loom_arguments_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ZOOM_SOURCE_CREDENTIAL", raising=False)
    monkeypatch.setenv("ZOOM_ADMIN_CREDENTIAL", ADMIN_APP)
    assert script.main(["--uuid", UUID]) == 2
    monkeypatch.setenv("ZOOM_SOURCE_CREDENTIAL", SOURCE_APP)
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    assert script.main(["--uuid", UUID, "--source", "calls"]) == 2
    assert script.main(["--uuid", "not a uuid!"]) == 2
    assert "LOOM_API_KEY" in capsys.readouterr().err
