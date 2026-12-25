"""The origins a mined decision comes from, and the ones whose public decision stratum passed."""

from typing import Final

# The order every report and page lists them in.
STRATUM_ORIGINS: Final = ("meeting", "chat", "email", "issue", "document")
# The released default origins: those whose public decision stratum passed the quality gate in
# the committed result. Written by `bench/decision_strata.py gate --write` and kept equal to
# docs/benchmarks/decision-strata.json by tests/unit/test_decision_strata_release.py. Empty
# until an origin passes.
RELEASED_DEFAULT_ORIGINS: Final[tuple[str, ...]] = ()
