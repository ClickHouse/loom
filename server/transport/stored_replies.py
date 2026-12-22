"""The answer a cut stores for its continuation, of an op whose shape resumes `STORED`.

An op whose call a replay must not repeat (it asks a model, carries a credential or sends
the content it checks) runs its handler once however many pages its answer takes. When the
transport cuts its reply and names a `next` (`reply_budget.fit_reply`), it stores the
handler's answer (`store`) as a version 5 page blob in `loom.context_blobs`
(`search_pages.store_page`), under the call's org, namespace and identity, bound to the op
and to the digest of who asked (`principal_of`), and kept `search_page_ttl_s`. The blob's
key is the digest of what it holds, which the `next` sends as `reply_set`. The call that
`next` makes passes the gates as any call does, and is then served the stored answer in
place of its handler (`stored_answer`, from `gates.handled`): the transport serves it
from the position the call's `reply_offset` names, as it serves a replayed answer.

A call whose stored answer is unknown, not yet written (the insert is not waited for),
expired, of another op or stored for another principal is refused alike, with `reason`
`reply_not_stored`, so none tells whether an answer exists.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final, TypedDict

from pydantic import BaseModel

from server.auth.context import principal_of
from server.auth.jwt import AuthInfo
from server.core.ch import get_client
from server.core.errors import ValidationError
from server.core.read_envelope import continues
from server.memory.app import search_pages
from server.operations.base import Operation
from server.operations.reply_shape import STORED

# The stored answer of a cut: a version no page reader serves, so a page handle that names
# one answers as an unknown page.
STORED_VERSION: Final = 5
# Why a call that continues a stored answer is refused when there is none for it.
NOT_STORED: Final = "reply_not_stored"


def continues_stored(op: Operation, input_obj: Any) -> bool:
    """Whether the call `input_obj` continues a cut of `op` whose answer is stored."""
    shape = op.reply_shape
    return shape is not None and shape.resume == STORED and continues(input_obj)


class _KeptUnder(TypedDict):
    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    run_id: str


def _kept_under(input_obj: BaseModel) -> _KeptUnder:
    """The org, namespace and identity the call `input_obj`'s answer is stored under: the
    call's own, '-' (an agent '*') for one it does not name."""

    def named(field: str, absent: str = "-") -> str:
        return str(getattr(input_obj, field, "") or absent)

    return _KeptUnder(
        org=named("org"),
        namespace=named("namespace"),
        agent=named("agent", "*"),
        user_id=named("user_id"),
        session_id=named("session_id"),
        run_id=named("run_id"),
    )


async def store(op: str, result: Any, input_obj: BaseModel, auth: AuthInfo | None) -> str:
    """Store `result`, the answer `op`'s handler gave the call `input_obj`, for the pages
    `auth` reads of it; the digest a `next` names it by (`reply_set`). Raises when it
    cannot be stored: the fit then cuts the reply with no `next`."""
    answer = result.model_dump(mode="json") if isinstance(result, BaseModel) else result
    content = json.dumps(
        {"v": STORED_VERSION, "op": op, "principal": principal_of(auth), "answer": answer},
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.blake2b(content.encode("utf-8"), digest_size=16).hexdigest()
    await search_pages.store_page(
        get_client(),
        **_kept_under(input_obj),
        content=content,
        summary=f"{op} reply budget cut",
        blob_key=search_pages.PAGE_PREFIX + digest,
    )
    return digest


async def stored_answer(op: Operation, input_obj: BaseModel, auth: AuthInfo | None) -> Any:
    """The answer stored for the cut the call `input_obj` continues (its `reply_set`), as
    `op`'s output; refused `reply_not_stored` when none is stored for this caller."""
    digest = getattr(input_obj, "reply_set", None)
    kept = _kept_under(input_obj)
    found = None
    if digest is not None:
        handle = search_pages.make_handle(search_pages.PAGE_PREFIX + digest, 0)
        found = await search_pages.read_page(
            get_client(), kept["org"], kept["namespace"], handle, version=STORED_VERSION, op=op.name
        )
    blob = found[2] if found is not None else {}
    if blob.get("op") != op.name or blob.get("principal") != principal_of(auth):
        raise ValidationError(
            f"the answer this {op.name} call continues is not stored, or no longer: send "
            "its cut.next again in a moment, or call again without reply_offset and reply_set",
            reason=NOT_STORED,
        )
    return op.output_model.model_validate(blob["answer"])
