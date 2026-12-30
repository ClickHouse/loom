"""An org deletion's receipt (docs/architecture/cells.md, "Deleting an org"). org.delete
answers a secret, of which the org's directory row keeps only the sha256, and posting it to
`/org/deletion` with the org's name answers where the deletion is, with no token: the org's
own tokens are refused from the request on. Scheduled, when it starts; then the org_delete
job's step and when its stop wait ends, and on a cell when the org's sealed content became
unreadable and when its shards' last backup expires; once its count found nothing left, the
rows it found in each store, all zero, the org's final usage sums and when it counted. The
deleted org's row keeps the hash, so the receipt answers to the end. The org's own cell
serves it, at its host; with no router, every process. `GET /org/deletion` answers the form
a person posts it with, and a form's post answers a page: the secret goes in a post, never
in a link. A JSON post answers JSON."""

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
from server.identity.api.models_org import OrgDeletion
from server.settings import settings

log = logging.getLogger(__name__)
router = APIRouter()

RECEIPT_PATH = "/org/deletion"
_TITLE = "An org's deletion"
# Receipts posted that matched none, per address: each costs a directory read, and a
# receipt is 256 bits, so this bounds the reads, not the guessing.
_failed_by_address = Attempts("org.deletion_receipt", 30, 900)
_UNKNOWN = "No deletion of that org has this receipt here."
# What the page shows of a deletion (`OrgDeletion`), in this order, when set.
_SHOWN = (
    ("state", "State"),
    ("delete_after", "Deletion starts"),
    ("deleting_at", "Deletion started"),
    ("step", "Step"),
    ("wait_ends_at", "Erasing may start"),
    ("unreadable_at", "Sealed content unreadable"),
    ("backups_expire_at", "Last backup expires"),
    ("verified_at", "Counted nothing left"),
    ("deleted_at", "Deleted"),
)


def _form(error: str = "", status: int = 200, headers: dict[str, str] | None = None) -> Response:
    from server.auth.oauth import html_page

    message = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return html_page(
        _TITLE,
        f"""<h2>{_TITLE}</h2>{message}
<form method="post" action="{html.escape(RECEIPT_PATH)}">
<input name="org" placeholder="org" required autocomplete="off">
<input name="receipt" placeholder="receipt" required autocomplete="off">
<button type="submit">Show</button></form>""",
        status,
        headers,
    )


def _progress(deletion: OrgDeletion) -> Response:
    """The page of where the deletion is."""
    from server.auth.oauth import html_page

    shown = [(label, getattr(deletion, field)) for field, label in _SHOWN]
    counts = deletion.counts or {}
    shown.append(("Rows left", ", ".join(f"{store}: {n}" for store, n in counts.items())))
    for month, meters in (deletion.final_sums or {}).items():
        shown.append((f"Usage, {month}", ", ".join(f"{m}: {n}" for m, n in meters.items())))
    items = "".join(
        f"<dt>{html.escape(label)}</dt><dd>{html.escape(str(value))}</dd>"
        for label, value in shown
        if value
    )
    return html_page(_TITLE, f"<h2>{_TITLE}: {html.escape(deletion.org)}</h2><dl>{items}</dl>")


@router.get(RECEIPT_PATH)
async def receipt_form(request: Request) -> Response:
    """The form a receipt is posted with."""
    return _form()


def _posts_json(request: Request) -> bool:
    return request.headers.get("content-type", "").startswith("application/json")


async def _posted(request: Request) -> dict[str, str]:
    """The post's `org` and `receipt`, sent as JSON or as the form's fields."""
    from server.auth.oauth import form_body

    if not _posts_json(request):
        return await form_body(request)
    try:
        body = json.loads(await request.body())
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    return {k: v for k, v in body.items() if isinstance(v, str)}


async def _opened(request: Request) -> OrgDeletion | tuple[int, str]:
    """The posted org's deletion, or the status and reason that refuse it: 404 for an org
    or a receipt that matches none here."""
    if not settings.cell and not org_admins.local():
        return 404, "This deployment has no org directory."
    address = address_key(client_address(request))
    if await _failed_by_address.blocked(address):
        return 429, "Too many receipts that matched none from here: try again later."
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
            return 404, _UNKNOWN
        answer = await org_delete.receipt(row)
    except NotFoundError:
        await _failed_by_address.record(address)
        return 404, _UNKNOWN
    except LoomServerError as e:
        log.warning("org deletion receipt of %r: not read: %s", org, e.code)
        return (e.status_code if e.status_code >= 500 else 503), "Try again later."
    if answer is None:  # no deletion is asked any more
        return 404, _UNKNOWN
    return answer


@router.post(RECEIPT_PATH)
async def open_receipt(request: Request) -> Response:
    """Where the deletion of the posted org is, for the receipt its org.delete answered: JSON
    for a JSON post, else a page."""
    opened = await _opened(request)
    if isinstance(opened, OrgDeletion):
        return JSONResponse(opened.model_dump()) if _posts_json(request) else _progress(opened)
    status, error = opened
    headers = {"Retry-After": str(_failed_by_address.window_s)} if status == 429 else None
    if _posts_json(request):
        return JSONResponse({"error": error}, status_code=status, headers=headers)
    return _form(error, status, headers)


def attach(app: Any) -> None:
    app.include_router(router)
