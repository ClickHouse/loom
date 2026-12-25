"""An org deletion's receipt (docs/architecture/cells.md, "Deleting an org"). org.delete
answers a secret, of which the org's directory row keeps only the sha256, and posting it to
`/org/deletion` with the org's name answers where the deletion is, with no token: the org's
own tokens are refused from the request on. Scheduled, when it starts; then the org_delete
job's step and when its stop wait ends; once its count found nothing left, the rows it found
in each store, all zero, the org's final usage sums and when it counted. The deleted org's
row keeps the hash, so the receipt answers to the end. The org's own cell serves it, at its
host; with no router, every process. `GET /org/deletion` answers the form a person posts
it with: the secret goes in a post, never in a link."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from server.auth import org_claims, tenancy
from server.auth.attempts import Attempts, address_key, client_address
from server.core import org_admins
from server.core.errors import LoomServerError, NotFoundError
from server.core.naming import sent_name_refusal
from server.erasure.app import org_delete
from server.settings import settings

log = logging.getLogger(__name__)
router = APIRouter()

RECEIPT_PATH = "/org/deletion"
_TITLE = "An org's deletion"
# Receipts posted that matched none, per address: each costs a directory read, and a
# receipt is 256 bits, so this bounds the reads, not the guessing.
_failed_by_address = Attempts("org.deletion_receipt", 30, 900)


def _refused(status: int, error: str) -> JSONResponse:
    return JSONResponse({"error": error}, status_code=status)


def _unknown() -> JSONResponse:
    return _refused(404, "no deletion of that org has this receipt here")


@router.get(RECEIPT_PATH)
async def receipt_form(request: Request) -> Response:
    """The form a receipt is posted with."""
    from server.auth.oauth import html_page

    return html_page(
        _TITLE,
        f"""<h2>{_TITLE}</h2>
<form method="post" action="{html.escape(RECEIPT_PATH)}">
<input name="org" placeholder="org" required autocomplete="off">
<input name="receipt" placeholder="receipt" required autocomplete="off">
<button type="submit">Show</button></form>""",
    )


async def _posted(request: Request) -> dict[str, str]:
    """The post's `org` and `receipt`, sent as JSON or as the form's fields."""
    from server.auth.oauth import form_body

    if not request.headers.get("content-type", "").startswith("application/json"):
        return await form_body(request)
    try:
        body = json.loads(await request.body())
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    return {k: v for k, v in body.items() if isinstance(v, str)}


@router.post(RECEIPT_PATH)
async def open_receipt(request: Request) -> JSONResponse:
    """Where the deletion of the posted org is, for the receipt its org.delete answered;
    404 for an org or a receipt that matches none here."""
    if not settings.cell and not org_admins.local():
        return _refused(404, "this deployment has no org directory")
    address = address_key(client_address(request))
    if await _failed_by_address.blocked(address):
        return _refused(429, "too many receipts that matched none from here: try again later")
    posted = await _posted(request)
    org, secret = posted.get("org", "").strip(), posted.get("receipt", "").strip()
    try:
        # An org name past the bound a call may send is no org's: nothing is read for it.
        named = bool(org and secret) and not sent_name_refusal("org", org)
        row = None
        if named and await tenancy.is_held(org, unread_raises=True):
            row = await org_claims.directory_row(org)
        digest = hashlib.sha256(secret.encode()).hexdigest()
        kept = (row or {}).get("delete_receipt_sha256") or ""
        if row is None or row["cell"] != settings.cell or not hmac.compare_digest(kept, digest):
            await _failed_by_address.record(address)
            return _unknown()
        answer = await org_delete.receipt(row)
    except NotFoundError:
        await _failed_by_address.record(address)
        return _unknown()
    except LoomServerError as e:
        log.warning("org deletion receipt of %r: not read: %s", org, e.code)
        return _refused(e.status_code if e.status_code >= 500 else 503, "try again later")
    if answer is None:  # no deletion is asked any more
        return _unknown()
    return JSONResponse(answer.model_dump())


def attach(app: Any) -> None:
    app.include_router(router)
