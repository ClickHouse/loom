"""The org directory's routes (`server/router/orgs.py`), each for the named cell's own
credential:

- `POST /cells/v1/cells/<cell>/orgs/create`, `.../orgs/update`, `GET .../orgs/get?name=`
  and `GET .../orgs?after=&limit=&state=&cell=&origin=`: the platform's org
  administration, for the first cell only;
- `GET .../orgs/changes?after=`: the feed of the calling cell's own orgs;
- `POST .../orgs/backfill`, `.../orgs/reconciled` and `.../orgs/carry`: a cell registers
  the orgs placed on it with no row, records that it read its feed to the end, and posts
  back a row a directory restore rewound.

A refusal answers JSON with `error` and, where a cell acts on it, `code`; a 404 with no
code is a router of an earlier build, which the cell answers as 503.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, get_args

from starlette.requests import Request
from starlette.responses import JSONResponse

from server.core import cell as cell_state
from server.core import org_names
from server.router import directory, orgs

if TYPE_CHECKING:
    from server.router.app import Router

# What a cell may name: a platform admin's create is origin `admin`.
_CREATE_ORIGINS = ("admin",)
_ACTOR_MAX = 512  # not a setting: an audit row's actor is a subject, not a document


def _refused(status: int, reason: str, *, code: str = "", retry_after_s: int = 0) -> JSONResponse:
    body = {"error": reason, **({"code": code} if code else {})}
    headers = {"Retry-After": str(retry_after_s)} if retry_after_s else None
    return JSONResponse(body, status_code=status, headers=headers)


def _int(value: str | None, default: int) -> int | None:
    if value is None:
        return default
    return int(value) if value.isascii() and value.isdigit() and len(value) < 19 else None


def _text(body: dict[str, Any], key: str, limit: int) -> str | None:
    value = body.get(key)
    if not isinstance(value, str) or "\x00" in value or len(value.encode(errors="replace")) > limit:
        return None
    return value


class OrgRoutes:
    def __init__(self, router: Router, placement_refusal: Callable[[directory.Cell], str]) -> None:
        self._router = router
        self._placement_refusal = placement_refusal

    async def _call(
        self, request: Request, work: Callable[[str, str], Awaitable[Any]]
    ) -> JSONResponse:
        """`work(cell, presented)` for the named cell's own credential, its refusals
        answered as JSON."""
        name = request.path_params["cell"]
        presented = await self._router.authenticated(request, name)
        if isinstance(presented, JSONResponse):
            return presented
        try:
            result = await work(name, presented)
        except orgs.OrgRefused as e:
            if e.status == 401:
                self._router.forget_credentials()
            return _refused(e.status, e.reason, code=e.code, retry_after_s=e.retry_after_s)
        except directory.DirectoryUnavailable as e:
            return _refused(503, e.reason, code="BACKEND_UNAVAILABLE")
        return JSONResponse(result)

    async def _body(self, request: Request) -> dict[str, Any] | None:
        from server.router.app import json_body

        body = await json_body(request)
        return body if isinstance(body, dict) else None

    async def create(self, request: Request) -> JSONResponse:
        body = await self._body(request)
        if body is None or set(body) != {"name", "display_name", "origin", "actor"}:
            return _refused(400, "a create names name, display_name, origin and actor")
        name = cell_state.named_org(body["name"])
        shown = _text(body, "display_name", org_names.DISPLAY_NAME_MAX_BYTES)
        actor = _text(body, "actor", _ACTOR_MAX)
        origin = body["origin"]
        if name is None or shown is None or actor is None:
            return _refused(400, "a create's name, display_name and actor are text")
        if origin not in _CREATE_ORIGINS:
            return _refused(400, f"a create's origin is {' or '.join(_CREATE_ORIGINS)}")
        reason = org_names.label_refusal(name) or org_names.display_name_refusal(shown)
        if reason:
            return _refused(400, reason, code="VALIDATION_FAILED")

        async def work(cell: str, presented: str) -> Any:
            return await orgs.create(
                cell,
                presented,
                name=name,
                display_name=shown,
                origin=origin,
                actor=actor,
                refusal=self._placement_refusal,
            )

        return await self._call(request, work)

    async def update(self, request: Request) -> JSONResponse:
        body = await self._body(request)
        if body is None or set(body) != {"name", "version", "display_name", "actor"}:
            return _refused(400, "an update names name, version, display_name and actor")
        name, version = cell_state.named_org(body["name"]), body["version"]
        shown = _text(body, "display_name", org_names.DISPLAY_NAME_MAX_BYTES)
        actor = _text(body, "actor", _ACTOR_MAX)
        if name is None or shown is None or actor is None:
            return _refused(400, "an update's name, display_name and actor are text")
        if type(version) is not int or version < 1:
            return _refused(400, "an update's version is a positive integer")
        if reason := org_names.display_name_refusal(shown):
            return _refused(400, reason, code="VALIDATION_FAILED")

        async def work(cell: str, presented: str) -> Any:
            return await orgs.update(
                cell, presented, name=name, version=version, display_name=shown, actor=actor
            )

        return await self._call(request, work)

    async def get(self, request: Request) -> JSONResponse:
        name = cell_state.named_org(request.query_params.get("name"))
        if name is None:
            return _refused(400, "a read names an org: ?name=")
        return await self._call(request, lambda cell, presented: orgs.get(cell, presented, name))

    async def list(self, request: Request) -> JSONResponse:
        q = request.query_params
        limit = _int(q.get("limit"), orgs.LIST_MAX)
        after = q.get("after", "")
        if limit is None or limit < 1 or "\x00" in after:
            return _refused(400, "a list's limit is a positive integer")
        filters = {k: q.get(k) or None for k in ("state", "cell", "origin")}

        async def work(cell: str, presented: str) -> Any:
            rows = await orgs.list_orgs(
                cell,
                presented,
                after=after,
                limit=limit,
                state=filters["state"],
                cell=filters["cell"],
                origin=filters["origin"],
            )
            return {"orgs": rows}

        return await self._call(request, work)

    async def changes(self, request: Request) -> JSONResponse:
        after = _int(request.query_params.get("after"), 0)
        if after is None:
            return _refused(400, "?after= is a feed seq")
        return await self._call(
            request, lambda cell, presented: orgs.changes(cell, presented, after)
        )

    async def backfill(self, request: Request) -> JSONResponse:
        return await self._call(request, orgs.backfill)

    async def reconciled(self, request: Request) -> JSONResponse:
        body = await self._body(request)
        generation = body.get("generation") if body else None
        if not isinstance(generation, str):
            return _refused(400, "a reconciled post names its generation")

        async def work(cell: str, presented: str) -> Any:
            return {"reconciled": await orgs.reconciled(cell, presented, generation)}

        return await self._call(request, work)

    async def carry(self, request: Request) -> JSONResponse:
        row = _carried(await self._body(request))
        if row is None:
            return _refused(400, "a carry posts org, version, display_name, legacy_name, origin")
        org = row.pop("org")
        return await self._call(
            request, lambda cell, presented: orgs.carry(cell, presented, org, row)
        )


def _carried(body: dict[str, Any] | None) -> dict[str, Any] | None:
    """A carry's row, or None when it is malformed."""
    if body is None or set(body) != {"org", "version", *orgs.CARRIED}:
        return None
    org, version = cell_state.named_org(body["org"]), body["version"]
    if org is None or type(version) is not int or version < 1:
        return None
    shown = _text(body, "display_name", org_names.DISPLAY_NAME_MAX_BYTES)
    if shown is None or type(body["legacy_name"]) is not bool:
        return None
    if body["origin"] not in get_args(org_names.OrgOrigin):
        return None
    return {**body, "org": org}
