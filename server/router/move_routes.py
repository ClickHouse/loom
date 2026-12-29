"""The routes of an org's moves between cells (`server/router/moves.py`), each for the
router's operator credential, which `loom cell move` holds:

- `POST /cells/v1/operator/moves`: open a move (`org`, `from_cell`, `to_cell`, `owner`);
- `GET /cells/v1/operator/moves?org=`: the moves, newest first;
- `GET /cells/v1/operator/moves/check?org=&from_cell=&to_cell=`: what a move of the org
  between the two cells finds (`moves.check`): the org's state and cell, each cell's state
  and deployment id, the org's move that has not ended, and what an open would refuse;
- `GET /cells/v1/operator/moves/<move>`: one move's row;
- `POST .../moves/<move>/owner`: a takeover (`expected_owner`, `owner`);
- `POST .../moves/<move>/waited`: the owners the current one outlasted (`owner`, `handled`);
- `GET .../moves/<move>/org`: the move's org as the directory holds it, and its host at
  the target;
- `POST .../moves/<move>/flipping` and `.../flipped`: the flip's first and last steps
  (`owner`); the first answers the org's directory row and its host at the target;
- `POST .../moves/<move>/abort` and `.../release`: an open or flipping move aborted, then
  its cells freed (`owner`);
- `POST .../moves/<move>/backed-up`: the target's backups (`postgres_start`,
  `postgres_backup`, `clickhouse_start`);
- `POST .../moves/<move>/removing` and `.../done`: removal's start, then the move's end
  (`owner`);
- `POST /cells/v1/operator/moves/recovery`: a restore of `cell` stops the move that names
  it (`cell`, `owner`), answering it or `null`;
- `POST .../moves/<move>/restored`: what that restore found (`owner`, `cell`, `row`,
  `postgres_point`, `clickhouse_point`);
- `POST .../moves/<move>/recovered`: `recover` ended the move, settling those records,
  with the target stores it copied again (`owner`, `copied`);
- `POST /cells/v1/operator/moves/placed` and `.../arrivals`: for a restore of `cell`, each
  org's placement, its host there, whether an ended move took it from `cell` and when the
  last ended move that named `cell` opened (`cell`, `orgs`), and the orgs a recent finished
  move left on a cell (`cell`, `before`).

`owner` is `{"owner": <32 hex>, "kind": "run" | "abort" | "remove" | "restore" | "recover",
"process": <participant tag>}`. A refusal answers 409 `MOVE_REFUSED` with the reason, a
move the directory does not hold 404 `NO_SUCH_MOVE`, and an unreadable directory 503.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from server.core import cell as cell_state
from server.core.cell_identity import is_cell_name
from server.router import bodies, directory, moves

if TYPE_CHECKING:
    from server.router.app import Router

_MOVE_ID = re.compile(r"^[0-9a-f]{32}$")


class _BadRequest(Exception):
    """A request this module refuses 400, with its reason. A ValueError from deeper down
    is no request's fault and is not answered as one."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _refused(status: int, reason: str, code: str = "") -> JSONResponse:
    return JSONResponse({"error": reason, **({"code": code} if code else {})}, status_code=status)


def _owner(value: Any) -> moves.Owner | str:
    """An owner a body names, or what is wrong with it."""
    if not isinstance(value, dict) or set(value) != {"owner", "kind", "process"}:
        return "owner is an object of owner, kind and process"
    if not all(isinstance(value[k], str) for k in value):
        return "owner's owner, kind and process are strings"
    owner = moves.Owner(value["owner"], value["kind"], value["process"])
    return owner.problem() or owner


def _id(value: Any) -> str | None:
    return value if isinstance(value, str) and _MOVE_ID.fullmatch(value) else None


def _cell(value: Any) -> str:
    if not isinstance(value, str) or not is_cell_name(value):
        raise _BadRequest("cell names a cell")
    return value


def _instant(value: Any, name: str) -> datetime:
    if (parsed := moves.instant(value)) is None:
        raise _BadRequest(f"{name} is not an ISO 8601 time with its offset")
    return parsed


class MoveRoutes:
    def __init__(self, router: Router) -> None:
        self._router = router

    async def _call(
        self, request: Request, work: Callable[[dict[str, Any]], Awaitable[Any]]
    ) -> JSONResponse:
        """`work(body)` for the operator credential (a GET's body is `{}`), its refusals
        answered as JSON."""
        if refusal := self._router.operator_refusal(request):
            return refusal
        body: dict[str, Any] = {}
        if request.method == "POST":
            parsed = await bodies.json_body(request)
            if not isinstance(parsed, dict):
                return _refused(400, "this call's body is a JSON object")
            body = parsed
        try:
            return JSONResponse(await work(body))
        except moves.NoSuchMove as e:
            return _refused(404, e.reason, "NO_SUCH_MOVE")
        except moves.MoveRefused as e:
            return _refused(409, e.reason, "MOVE_REFUSED")
        except directory.DirectoryUnavailable as e:
            return _refused(503, e.reason, "BACKEND_UNAVAILABLE")
        except _BadRequest as e:
            return _refused(400, e.reason)

    def _move_id(self, request: Request) -> str:
        move_id = _id(request.path_params["move"])
        if move_id is None:
            raise _BadRequest("a move id is 32 lower-case hex digits")
        return move_id

    async def open_move(self, request: Request) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            if set(body) != {"org", "from_cell", "to_cell", "owner"}:
                raise _BadRequest("an open names org, from_cell, to_cell and owner")
            org, from_cell, to_cell = body["org"], body["from_cell"], body["to_cell"]
            if not isinstance(org, str) or cell_state.named_org(org) is None:
                raise _BadRequest("org names an org")
            if not all(isinstance(c, str) and is_cell_name(c) for c in (from_cell, to_cell)):
                raise _BadRequest("from_cell and to_cell name cells")
            owner = _owner(body["owner"])
            if isinstance(owner, str):
                raise _BadRequest(owner)
            return (await moves.open_move(org, from_cell, to_cell, owner)).answer()

        return await self._call(request, work)

    async def list_moves(self, request: Request) -> JSONResponse:
        async def work(_body: dict[str, Any]) -> dict[str, Any]:
            org = request.query_params.get("org")
            if org is not None and cell_state.named_org(org) is None:
                raise _BadRequest("org names an org")
            return {"moves": [m.answer() for m in await moves.moves_of(org)]}

        return await self._call(request, work)

    async def check(self, request: Request) -> JSONResponse:
        async def work(_body: dict[str, Any]) -> dict[str, Any]:
            asked = request.query_params
            org, from_cell, to_cell = asked.get("org"), asked.get("from_cell"), asked.get("to_cell")
            if org is None or cell_state.named_org(org) is None:
                raise _BadRequest("org names an org")
            if not all(c is not None and is_cell_name(c) for c in (from_cell, to_cell)):
                raise _BadRequest("from_cell and to_cell name cells")
            return await moves.check(org, str(from_cell), str(to_cell))

        return await self._call(request, work)

    async def get(self, request: Request) -> JSONResponse:
        async def work(_body: dict[str, Any]) -> dict[str, Any]:
            return (await moves.read(self._move_id(request))).answer()

        return await self._call(request, work)

    async def org(self, request: Request) -> JSONResponse:
        async def work(_body: dict[str, Any]) -> dict[str, Any]:
            return await moves.org_of(self._move_id(request))

        return await self._call(request, work)

    async def owner(self, request: Request) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            expected, owner = _id(body.get("expected_owner")), _owner(body.get("owner"))
            if set(body) != {"expected_owner", "owner"} or expected is None:
                raise _BadRequest("a takeover names expected_owner and owner")
            if isinstance(owner, str):
                raise _BadRequest(owner)
            return (await moves.take_over(self._move_id(request), expected, owner)).answer()

        return await self._call(request, work)

    async def waited(self, request: Request) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            owner, handled = _id(body.get("owner")), body.get("handled")
            if (
                set(body) != {"owner", "handled"}
                or owner is None
                or not isinstance(handled, list)
                or not all(_id(h) for h in handled)
            ):
                raise _BadRequest("waited names owner and handled, a list of owner ids")
            return (await moves.waited(self._move_id(request), owner, handled)).answer()

        return await self._call(request, work)

    async def _ending(
        self, request: Request, step: Callable[[str, str], Awaitable[moves.Move | dict[str, Any]]]
    ) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            owner = _id(body.get("owner"))
            if set(body) != {"owner"} or owner is None:
                raise _BadRequest("this call names owner, an owner id")
            done = await step(self._move_id(request), owner)
            return done if isinstance(done, dict) else done.answer()

        return await self._call(request, work)

    async def flipping(self, request: Request) -> JSONResponse:
        return await self._ending(request, moves.flipping)

    async def flipped(self, request: Request) -> JSONResponse:
        return await self._ending(request, moves.flipped)

    async def abort(self, request: Request) -> JSONResponse:
        return await self._ending(request, moves.abort)

    async def release(self, request: Request) -> JSONResponse:
        return await self._ending(request, moves.release)

    async def removing(self, request: Request) -> JSONResponse:
        return await self._ending(request, moves.removing)

    async def done(self, request: Request) -> JSONResponse:
        return await self._ending(request, moves.done)

    async def backed_up(self, request: Request) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            if set(body) != {"postgres_start", "postgres_backup", "clickhouse_start"}:
                raise _BadRequest(
                    "backed-up names postgres_start, postgres_backup, clickhouse_start"
                )
            label = body["postgres_backup"]
            if not isinstance(label, str) or not 0 < len(label) <= moves.LABEL_MAX:
                raise _BadRequest(
                    f"postgres_backup is a label of 1 to {moves.LABEL_MAX} characters"
                )
            backups = moves.Backups(
                _instant(body["postgres_start"], "postgres_start"),
                label,
                _instant(body["clickhouse_start"], "clickhouse_start"),
            )
            return (await moves.backed_up(self._move_id(request), backups)).answer()

        return await self._call(request, work)

    async def recovery(self, request: Request) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            if set(body) != {"cell", "owner"}:
                raise _BadRequest("recovery names cell and owner")
            owner = _owner(body["owner"])
            if isinstance(owner, str):
                raise _BadRequest(owner)
            move = await moves.recovery(_cell(body["cell"]), owner)
            return {"move": move.answer() if move is not None else None}

        return await self._call(request, work)

    async def restored(self, request: Request) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            fields = {"owner", "cell", "row", "postgres_point", "clickhouse_point"}
            owner = _id(body.get("owner"))
            if set(body) != fields or owner is None:
                raise _BadRequest("restored names " + ", ".join(sorted(fields)))
            row = body["row"]
            if row is not None and (
                not isinstance(row, dict)
                or set(row) != {"state", "move_id", "owner"}
                or not all(v is None or isinstance(v, str) for v in row.values())
            ):
                raise _BadRequest("row is null or an object of state, move_id and owner")
            found = {"cell": _cell(body["cell"]), "row": row}
            for name in ("postgres_point", "clickhouse_point"):
                point = body[name]
                found[name] = None if point is None else _instant(point, name).isoformat()
            return (await moves.restored(self._move_id(request), owner, found)).answer()

        return await self._call(request, work)

    async def recovered(self, request: Request) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            owner, copied = _id(body.get("owner")), body.get("copied")
            if (
                set(body) != {"owner", "copied"}
                or owner is None
                or not isinstance(copied, list)
                or not all(c in ("postgres", "clickhouse") for c in copied)
            ):
                raise _BadRequest("recovered names owner and copied, a list of target stores")
            return (await moves.recovered(self._move_id(request), owner, copied)).answer()

        return await self._call(request, work)

    async def placed(self, request: Request) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            orgs = body.get("orgs")
            if set(body) != {"cell", "orgs"} or not isinstance(orgs, list):
                raise _BadRequest("placed names cell and orgs, a list of orgs")
            if not all(isinstance(o, str) and cell_state.named_org(o) is not None for o in orgs):
                raise _BadRequest("orgs lists orgs")
            if len(orgs) > moves.SETTLED_MAX:
                raise _BadRequest(f"a call names at most {moves.SETTLED_MAX} orgs")
            return {"orgs": await moves.placed(_cell(body["cell"]), orgs)}

        return await self._call(request, work)

    async def arrivals(self, request: Request) -> JSONResponse:
        async def work(body: dict[str, Any]) -> dict[str, Any]:
            if set(body) != {"cell", "before"}:
                raise _BadRequest("arrivals names cell and before")
            before = None if body["before"] is None else _instant(body["before"], "before")
            return {"arrivals": await moves.arrivals(_cell(body["cell"]), before)}

        return await self._call(request, work)
