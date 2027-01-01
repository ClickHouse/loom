"""The label scope a write that runs in no request is judged in: that of the token that asked
for it while that token holds, else that of no principal, read when the write runs
(docs/architecture/labels.md, "Reading labelled rows").

A deferred `memory.set_from_messages`, which the extraction queue replays with no token
bound, keeps the claims of the token that queued it (`kept`), and a retry of it through
`memory.extraction_retry_mine` those of the token that retries. Its replay is judged in the
label scope those claims read when it runs (`loader`, `namespace_labels.principal_loader`):
the org's removal entries, the grants and the gate's other state are read then, so a grant
or a removal revoked since the request applies. The claims count only while the token would
still be admitted (`jwt.refusal_now`, `jwt.check_admitted`). A token refused now (expired,
revoked, its person deprovisioned, its consent withdrawn), one whose state cannot be read,
claims this build cannot read whole, and a request that kept none (one an older build
queued, one an end user's token made, which is judged only at its request, or one whose
audience narrowed what it read, which the replay does not bind) are judged as no principal:
a reader that holds no lapsed entry, served the rows every reader of the namespace reads.
So is the observe worker's extraction, which no token asked for. Every read of such a write
that takes the request's scope (`label_scope.scope`), its conflict check's and its
same-key supersession's among them, then leaves out each row the scope hides: the write
retires, flags and names no row its asker's labels hide. With auth off every caller reads
every row, and so does such a write.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from typing import Any, Final

from pydantic import TypeAdapter

from server.auth import jwt, namespace_labels, reach
from server.auth.jwt import AuthorizationClaims, TokenError
from server.core import label_scope
from server.core.principals import USER
from server.settings import settings

log = logging.getLogger(__name__)

_CLAIMS: Final = TypeAdapter(AuthorizationClaims)
# Every claim but the verifier's identity (signing authority): the replay judges the token by
# its revocations and the state its verification reads, and no request presents it again.
_KEPT: Final = frozenset(f.name for f in dataclasses.fields(AuthorizationClaims)) - {
    "signing_authority"
}


def kept(auth: AuthorizationClaims | None) -> dict[str, Any] | None:
    """What a deferred request keeps of the token that made it (`_KEPT`), for the queue's
    JSON; None with no token, for an end user's token, which `jwt.refusal_now` refuses
    outside its request, and for a request whose audience narrows what it reads."""
    if auth is None or auth.subject.startswith(USER) or reach.narrowed():
        return None
    claims = dataclasses.asdict(auth)
    return {name: claims[name] for name in sorted(_KEPT)}


def claims_of(stored: object) -> AuthorizationClaims | None:
    """The claims `kept` stored; None for none, and for a value this build cannot read whole,
    such as one that holds another set of claims: judged without a claim this build does
    not know, the token could read more than it did."""
    if not isinstance(stored, dict) or set(stored) != _KEPT:
        return None
    try:
        return _CLAIMS.validate_json(json.dumps(stored), strict=True)
    except (TypeError, ValueError):  # pydantic's ValidationError is a ValueError
        return None


async def loader(org: str, stored: object) -> label_scope.Loader | None:
    """The loader a write in `org` that runs in no request binds (`label_scope.judged_as`):
    the label scope of the claims `kept` stored (`stored`, None for a write that kept
    none) while their token would be admitted now, else that of no principal. None with
    auth off, where every caller reads every row."""
    if not settings.auth_actually_required():
        return None
    claims = claims_of(stored)
    if claims is not None and not await _admitted(claims, org):
        claims = None
    return namespace_labels.principal_loader(() if claims is None else (claims,))


async def _admitted(claims: AuthorizationClaims, org: str) -> bool:
    """Whether the token `claims` are of would be admitted now in `org`: not refused by its
    expiry or a revocation, its person still provisioned and its consent still held. A
    state that cannot be read admits nothing."""
    refused = jwt.refusal_now(claims)
    if refused is None:
        try:
            await jwt.check_admitted(claims, org=org if claims.org in ("", "*") else None)
        except TokenError as e:  # AuthUnavailable is one: an unread state refuses
            refused = e
    if refused is not None:
        # The bounded reason alone: the message can name the token's subject.
        log.info(
            "a queued write is judged as no principal: its token is refused (%s)", refused.reason
        )
    return refused is None
