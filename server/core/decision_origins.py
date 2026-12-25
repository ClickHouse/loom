"""The origins a mined decision comes from, and the ones Loom ships decision mining on for."""

from typing import Final

# The order every report, setting and page lists them in.
STRATUM_ORIGINS: Final = ("meeting", "chat", "email", "issue", "document")
# The origins whose public decision stratum passed the quality gate at the last release: the
# default origins of decision mining. Written by `bench/decision_strata.py gate --write` and kept
# equal to docs/benchmarks/decision-strata.json by tests/unit/test_decision_strata_release.py.
# Empty until an origin passes.
RELEASED_DEFAULT_ORIGINS: Final[tuple[str, ...]] = ()
