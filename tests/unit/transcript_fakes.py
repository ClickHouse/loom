"""A fake Loom server for `loom ingest-transcript` tests, answering through a patched
`urllib.request.urlopen`: capabilities, namespace.get, grants.list, run.list, the import
and append ops with the server's dedup, and conversation.undo_import's scripted answers."""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any


class Resp:
    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(body).encode("utf-8")
        self.status = status

    def __enter__(self) -> Resp:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def read(self) -> bytes:
        return self._raw


def http_error(url: str, status: int, headers: dict[str, str] | None = None) -> Exception:
    return urllib.error.HTTPError(
        url,
        status,
        "Error",
        headers or {},  # type: ignore[arg-type]
        io.BytesIO(json.dumps({"detail": {"code": f"E{status}", "message": "no"}}).encode()),
    )


class Server:
    """Knobs: `logging_on`, `advertise_import_op`, `has_import_op`, `ops` (the op names
    `ops.capabilities` lists), `recording`, `retention_days`, `own`, `owner_email`,
    `fail_policy`, `grants` (rows) or None to refuse grants.list, `runs` (namespace ->
    session id -> runs), `run_list_answers` (scripted `(status, headers)` before the
    real answer), `run_list_refused` (namespaces answering 403), `ignored_args`,
    `deleted` (msg ids answered deleted), `not_indexed` (role -> the `not_indexed` a
    stored turn of that role answers, new or duplicate), `conflict` (answer 409),
    `undo_answers` (scripted `(status, headers, body)`)."""

    def __init__(
        self,
        *,
        logging_on: bool = True,
        advertise_import_op: bool = True,
        has_import_op: bool = True,
        recording: bool = True,
        retention_days: int = 0,
        effective_retention_conversations_days: int | None | object = ...,
        fail_policy: bool = False,
        own: bool = True,
        owner_email: str = "",
    ) -> None:
        self.logging_on = logging_on
        self.advertise_import_op = advertise_import_op
        self.has_import_op = has_import_op
        self.ops = ["conversation.append", "conversation.undo_import"]
        self.recording = recording
        self.retention_days = retention_days
        self.effective = (
            retention_days
            if effective_retention_conversations_days is ...
            else effective_retention_conversations_days
        )
        self.fail_policy = fail_policy
        self.own = own
        self.owner_email = owner_email
        self.grants: list[dict[str, Any]] | None = []
        self.grants_truncated = False
        self.runs: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.run_list_answers: list[tuple[int, dict[str, str]]] = []
        self.run_list_refused: set[str] = set()
        self.ignored_args: list[str] = []
        self.deleted: set[str] = set()
        self.not_indexed: dict[str, str] = {}
        self.conflict = False
        self.undo_answers: list[tuple[int, dict[str, str], dict[str, Any]]] = []
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.headers: list[dict[str, str]] = []

    def posted(self, op: str) -> list[dict[str, Any]]:
        return [body for name, body in self.requests if name == op]

    def urlopen(self, req: Any, timeout: float = 0) -> Resp:
        url = getattr(req, "full_url", "")
        op = url.rsplit("/v1/", 1)[-1]
        body = json.loads(req.data or b"{}")
        self.requests.append((op, body))
        self.headers.append(dict(req.header_items()))
        handler = getattr(self, "_" + op.replace(".", "_"), None)
        if handler is None:
            raise AssertionError(f"unexpected URL {url}")
        return handler(url, body)

    def _ops_capabilities(self, url: str, body: dict[str, Any]) -> Resp:
        names = list(self.ops) + (["conversation.import"] if self.advertise_import_op else [])
        return Resp({"ops": [{"name": n} for n in names]})

    def _namespace_get(self, url: str, body: dict[str, Any]) -> Resp:
        if self.fail_policy:
            raise urllib.error.URLError("timeout")
        from server.identity.api.models import NamespaceGetOutput

        out = NamespaceGetOutput(
            found=True,
            namespace=body["namespace"],
            conversation_logging_enabled=self.recording,
            retention_days=self.retention_days,
            effective_retention_conversations_days=self.effective,  # type: ignore[arg-type]
            own=self.own,
            owner_email=self.owner_email or None,
        )
        return Resp(out.model_dump(mode="json"))

    def _grants_list(self, url: str, body: dict[str, Any]) -> Resp:
        if self.grants is None:
            raise http_error(url, 403)
        return Resp({"rows": self.grants, "truncated": self.grants_truncated})

    def _run_list(self, url: str, body: dict[str, Any]) -> Resp:
        if self.run_list_answers:
            status, headers = self.run_list_answers.pop(0)
            raise http_error(url, status, headers)
        if body["namespace"] in self.run_list_refused:
            raise http_error(url, 403)
        runs = self.runs.get(body["namespace"], {}).get(body["session_id"], [])
        return Resp({"runs": runs})

    def _conversation_import(self, url: str, body: dict[str, Any]) -> Resp:
        if not self.has_import_op:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        return self._store(url, body)

    def _conversation_append(self, url: str, body: dict[str, Any]) -> Resp:
        return self._store(url, body)

    def _store(self, url: str, body: dict[str, Any]) -> Resp:
        self.calls.append(body)
        if self.conflict:
            raise urllib.error.HTTPError(
                url,
                409,
                "Conflict",
                {},  # type: ignore[arg-type]
                io.BytesIO(b'{"detail": {"code": "EMBEDDING_KEY_CONFLICT", "message": "x"}}'),
            )
        answer: dict[str, Any] = {"msg_id": body["msg_id"], "ignored_args": self.ignored_args}
        if not self.logging_on:
            return Resp({**answer, "stored": False, "reason": "logging_disabled"})
        if body["msg_id"] in self.deleted:
            return Resp({**answer, "stored": False, "reason": "deleted"})
        not_indexed = self.not_indexed.get(body["role"], "")
        answer |= {"stored": True, "indexed": not not_indexed, "not_indexed": not_indexed}
        key = (body["thread_id"], body["msg_id"])
        if key in self.rows:
            return Resp({**answer, "reason": "duplicate"})
        self.rows[key] = body
        return Resp({**answer, "reason": ""})

    def _conversation_undo_import(self, url: str, body: dict[str, Any]) -> Resp:
        status, headers, answer = self.undo_answers.pop(0)
        if status != 200:
            raise http_error(url, status, headers)
        return Resp({"batch_id": body["batch_id"], **answer})
