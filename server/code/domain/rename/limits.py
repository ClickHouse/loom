"""The caps of one rename plan. They are constants rather than settings: each one bounds
what a single reply or cache row can hold, and a plan past one is answered `capped` with
the advice to use an editor, which no larger value would make safer."""

from __future__ import annotations

MAX_EDIT_FILES = 200  # not a setting: past it, capped; a partial rename does not compile
MAX_EDITS = 2_000  # not a setting: past it, capped; a partial rename does not compile
MAX_GREP_PATHS = 2_000  # not a setting: the mirror grep's path cap; past it, candidates_capped
MAX_CANDIDATE_FILES = 600  # not a setting: code files one build parses
MAX_READ_BYTES = 32 * 2**20  # not a setting: blob bytes one build reads; past it, bytes_capped
MAX_UNRESOLVED = 200  # not a setting: page 1 lists all unresolved sites; past it, unresolved_capped
MAX_MENTIONS = 200  # not a setting: mentions a plan keeps; mentions_count holds the rest
MAX_MENTION_FILES = 200  # not a setting: text files read for mentions, in path order
MAX_SAME_NAME_DEFS = 500  # not a setting: edges_for_symbols reads at most 500 ids
MAX_EDGE_ROWS = 20_000  # not a setting: edge rows one build reads; at it, edges_capped
MAX_RECEIVER_ROOTS = 64  # not a setting: receiver root names searched beside the old name
MAX_FAMILY = 200  # not a setting: classes read into a member target's hierarchy
FAMILY_DEPTH = 3  # inherits edges followed from the owner
MAX_FOLLOW = 50  # not a setting: files outside the candidates read to follow re-exports
MODULE_ROUNDS = 4  # rounds of the module-set fixpoint
MAX_CANDIDATES = 20  # not a setting: definitions an ambiguous reply lists
MAX_CONFLICTS = 20  # not a setting: conflicting sites a shadowing reply lists
PAGE_TOKENS = 8_000  # diff tokens one page carries
FIRST_PAGE_MIN_TOKENS = 2_000  # diff tokens page 1 keeps however long its lists are
SITE_TEXT_MAX = 100  # not a setting: characters of line text in a site or mention
UNRESOLVED_MAX_CHARS = 20_000  # not a setting: the serialized unresolved list page 1 holds
MENTIONS_MAX_CHARS = 8_000  # not a setting: the serialized mentions list page 1 holds
PARSE_WINDOW_S = 2.5  # not a setting: parse time one build spends; the rest is parse_deadline
BUILD_DEADLINE_S = 4.0  # not a setting: under code.rename_plan's 5,000 ms p99 budget
