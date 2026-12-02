"""How many PRs one answer reads review comments for: `code.history` answers at most
this many PRs, so every row it returns has its `review_count`."""

# not a setting: the wire bound on code.history's `limit`, and the review read's PR cap
MAX_PRS = 50
