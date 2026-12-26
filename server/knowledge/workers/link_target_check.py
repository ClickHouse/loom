"""Records whether the target of each link a source's item asserts resolves, in
`loom.link_target_checks`. New links are checked as they settle and unresolved ones again
once they age; a link to a scheme its source declares unresolvable is never looked up
(`server.knowledge.app.link_checks`)."""

from __future__ import annotations

from server.knowledge.app.link_checks import run_pass

__all__ = ["run_pass"]
