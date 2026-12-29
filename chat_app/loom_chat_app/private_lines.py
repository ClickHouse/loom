"""Lines sent to an asker alone after an answer: the link that lets the app read as them,
the one that renews that consent, and one for each observed source they could connect.

Each line is a normal message in the asker's direct conversation with the app, which
only they see and which a reload keeps; an ephemeral message would be gone long before
the line may go again. A line of one kind and target goes to one asker at most once per
`delegation.prompt_interval_days`: the store's claim decides, so of two replicas only
one sends it. The claim comes before the post and the post after the answer's, so a
crash between them loses one line for one interval and never sends it twice. A lease
lost before the post gives the claim back, since the replica that takes the turn over
finds the answer posted and sends no line; so does a post the platform refused for now,
such as at a rate limit. Either way the asker's next answer sends the line.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from loom_chat_app import logs, metrics
from loom_chat_app.adapters.base import PlatformError, Target
from loom_chat_app.renderer.markdown import split_web_url
from loom_chat_app.store.base import LeaseLost, Turn

if TYPE_CHECKING:
    from loom_chat_app.lifecycle import Runner

Kind = Literal["consent", "renewal", "connect"]
# What an offer did: posted the line; posted nothing, as the line's claim stands within
# the interval; or posted nothing, as the platform refused the post or the link may not
# be sent.
Offered = Literal["posted", "held", "refused"]


def safe_link(url: str) -> bool:
    """Whether `url` is an https URL with a host and no user name or password, and no
    white space, the only link a line carries."""
    split = split_web_url(url)
    return split is not None and split[0].scheme == "https" and not any(c.isspace() for c in url)


async def offer(
    runner: Runner, turn: Turn, kind: Kind, target: str, entry: str, vars: Mapping[str, str]
) -> Offered:
    """Post `entry` with `vars` to the turn's asker when the claim of `kind` and `target`
    for them stands now; what it did. A `link` var that is not `safe_link` claims and
    posts nothing. The platform refusing the post is logged, and the turn goes on: the
    answer it follows was posted. A refusal for now gives the claim back, and so does
    `LeaseLost`, which is raised again."""
    if "link" in vars and not safe_link(vars["link"]):
        logs.warning("private_line_link_refused", turn_id=turn.turn_id, kind=kind)
        return "refused"
    interval = timedelta(days=runner.cfg.delegation.prompt_interval_days)
    member = (turn.platform, turn.workspace, turn.requester)
    now = runner.clock()
    if not await runner.store.claim_prompt(*member, kind, target, interval, now):
        return "held"
    try:
        await runner.post(turn, Target.dm(turn.requester), entry, vars, part=kind)
    except LeaseLost:
        await runner.store.release_prompt(*member, kind, target, now)
        raise
    except PlatformError as e:
        logs.warning("private_line_failed", turn_id=turn.turn_id, kind=kind, error=e.code)
        if e.retryable:
            await runner.store.release_prompt(*member, kind, target, now)
        return "refused"
    metrics.PRIVATE_LINES.add(1, {"kind": kind})
    return "posted"
