"""The `pr_decisions` state row of a repository's trunk code namespace: its PR decision
switches (`server.code.domain.pr_decisions`), read by `decision.pr_block` and `code.repos`
and written by `code.repo.set_pr_decisions`."""

from __future__ import annotations

from typing import Final

from server.code.api.models_repos import CodeRepoPrDecisions, CodeRepoPrDecisionsEffects
from server.code.domain import pr_decisions as pd
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo

STATE_KEY: Final = "pr_decisions"


async def read_state(org: str, trunk: str) -> pd.PrDecisionsState:
    """The trunk's switches (DEFAULT with no row). Raises when the read fails: each caller
    chooses how a failed read degrades."""
    rows, _ = await CodeRepo().state_rows_for_keys([STATE_KEY], [(org, trunk)])
    got = rows[STATE_KEY].get((org, trunk))
    return pd.parse(got.get("value"), got.get("detail")) if got else pd.DEFAULT


async def write_state(org: str, trunk: str, state: pd.PrDecisionsState) -> None:
    await CodeRepo().set_state(
        org, trunk, STATE_KEY, "on" if state.offers else "off", detail=pd.detail_of(state)
    )


def view(
    cfg: RepoConfig, trunk: str, state: pd.PrDecisionsState, *, undecided: int | None
) -> CodeRepoPrDecisions:
    """What the card and the op answer: the offers switch, its sentence, the count."""
    return CodeRepoPrDecisions(
        namespace=trunk,
        offers=state.offers,
        effects=CodeRepoPrDecisionsEffects(
            offers=pd.offers_sentence(pd.repo_name(cfg), cfg.pr_source)
        ),
        undecided=undecided,
    )
