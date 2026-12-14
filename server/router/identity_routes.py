"""The email-to-org index's routes (`server/router/identity.py`), each a POST of a JSON
body for the named cell's own credential, so no email is ever in a URL:

- `.../identity/lookup` {email} and `.../identity/personal_org` {email}: the first cell's
  shared-host sign-in reads the orgs an email reaches and makes its personal org;
- `.../identity/add` {rows: [{email, org, role, verified}], t0?}, `.../identity/remove`
  {email, org} and `.../identity/check` {email, org}: an org's own cell writes its rows and
  asks whether an email owns a personal org;
- `.../identity/reconcile_begin` {org} and `.../identity/reconcile_finish` {org, t0,
  keep_owner}: a cell's reconcile pass over one of its orgs.

Each is under `/cells/v1/cells/<cell>`. A router of an earlier build answers them 404 with
no code, which the cell answers as for an unreachable router.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from server.core import cell as cell_state
from server.router import identity
from server.router.org_routes import OrgRoutes, _refused

PATHS = (
    "lookup",
    "personal_org",
    "add",
    "remove",
    "check",
    "reconcile_begin",
    "reconcile_finish",
)


def _email(value: Any) -> str | None:
    """`value` when it reads as an email: text of at most EMAIL_MAX_BYTES with an `@`."""
    if not isinstance(value, str) or "\x00" in value or "@" not in value:
        return None
    return value if len(value.encode(errors="replace")) <= identity.EMAIL_MAX_BYTES else None


def _time(value: Any) -> datetime | None:
    """An ISO 8601 time with its zone, or None."""
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return at if at is not None and at.tzinfo is not None else None


def _entry(value: Any) -> identity.Entry | None:
    if not isinstance(value, dict) or set(value) != {"email", "org", "role", "verified"}:
        return None
    email, org = _email(value["email"]), cell_state.named_org(value["org"])
    if email is None or org is None or value["role"] not in identity.ROLES:
        return None
    if type(value["verified"]) is not bool:
        return None
    return identity.Entry(email, org, value["role"], value["verified"])


class IdentityRoutes(OrgRoutes):
    async def route(self, request: Request) -> JSONResponse:
        name = request.path_params["path"]
        body = await self._body(request)
        if name not in PATHS:
            return _refused(404, "the router answers no such path")
        if body is None:
            return _refused(400, "an identity call posts a JSON object")
        handler = getattr(self, f"_{name}")
        answer: JSONResponse = await handler(request, body)
        return answer

    async def _lookup(self, request: Request, body: dict[str, Any]) -> JSONResponse:
        email = _email(body.get("email")) if set(body) == {"email"} else None
        if email is None:
            return _refused(400, "a lookup posts an email")

        async def work(cell: str, presented: str) -> Any:
            return {"orgs": await identity.lookup(cell, presented, email)}

        return await self._call(request, work)

    async def _personal_org(self, request: Request, body: dict[str, Any]) -> JSONResponse:
        email = _email(body.get("email")) if set(body) == {"email"} else None
        if email is None:
            return _refused(400, "a personal org's create posts an email")

        async def work(cell: str, presented: str) -> Any:
            return await identity.personal_org(cell, presented, email, self._placement_refusal)

        return await self._call(request, work)

    async def _add(self, request: Request, body: dict[str, Any]) -> JSONResponse:
        rows = body.get("rows")
        t0 = _time(body.get("t0")) if body.get("t0") is not None else None
        entries = [_entry(r) for r in rows] if isinstance(rows, list) else []
        if (
            not set(body) <= {"rows", "t0"}
            or not 0 < len(entries) <= identity.ADD_MAX
            or None in entries
            or (body.get("t0") is not None and t0 is None)
        ):
            return _refused(
                400,
                f"an add posts 1 to {identity.ADD_MAX} rows of email, org, role and verified, "
                "and an optional t0 with its time zone",
            )
        posted = [e for e in entries if e is not None]

        async def work(cell: str, presented: str) -> Any:
            return {"written": await identity.add(cell, presented, posted, t0)}

        return await self._call(request, work)

    def _email_org(self, body: dict[str, Any]) -> tuple[str, str] | None:
        if set(body) != {"email", "org"}:
            return None
        email, org = _email(body["email"]), cell_state.named_org(body["org"])
        return (email, org) if email is not None and org is not None else None

    async def _remove(self, request: Request, body: dict[str, Any]) -> JSONResponse:
        if (pair := self._email_org(body)) is None:
            return _refused(400, "a remove posts an email and an org")

        async def work(cell: str, presented: str) -> Any:
            return {"removed": await identity.remove(cell, presented, *pair)}

        return await self._call(request, work)

    async def _check(self, request: Request, body: dict[str, Any]) -> JSONResponse:
        if (pair := self._email_org(body)) is None:
            return _refused(400, "a check posts an email and an org")

        async def work(cell: str, presented: str) -> Any:
            return {"admission": await identity.check(cell, presented, *pair)}

        return await self._call(request, work)

    async def _reconcile_begin(self, request: Request, body: dict[str, Any]) -> JSONResponse:
        org = cell_state.named_org(body.get("org")) if set(body) == {"org"} else None
        if org is None:
            return _refused(400, "a reconcile begins with its org")

        async def work(cell: str, presented: str) -> Any:
            t0 = await identity.reconcile_begin(cell, presented, org)
            return {"t0": t0.isoformat()}

        return await self._call(request, work)

    async def _reconcile_finish(self, request: Request, body: dict[str, Any]) -> JSONResponse:
        ok = set(body) == {"org", "t0", "keep_owner"}
        org = cell_state.named_org(body.get("org")) if ok else None
        t0, keep_owner = _time(body.get("t0")), body.get("keep_owner")
        if org is None or t0 is None or type(keep_owner) is not bool:
            return _refused(400, "a reconcile finishes with its org, its t0 and keep_owner")

        async def work(cell: str, presented: str) -> Any:
            removed = await identity.reconcile_finish(
                cell, presented, org, t0, keep_owner=keep_owner
            )
            return {"removed": removed}

        return await self._call(request, work)
