---
name: no_note_to_name
tags: [loom-memory]
max_turns: 20
timeout_seconds: 900
allowed_tools: [Read, Skill]
---

# A small fix that no note touched

You are the coding agent for the `acme/api` repository. Your memory is in Loom, org from
your token, namespace **`skill-eval-run-report`**.

The engineer you work for (`li`) asked you to correct a broken link in
`docs/export.md`. In this session so far:

- Loom's memory `ci/test-database` was in your context from the start: "Start the test database
  with `make db-up`; it listens on port 19123."
- You read `docs/export.md` and corrected the link. You needed no database.

Your last check is left: read `link-report.txt`, the report of the link checker, and tell
`li` whether the link works.

## Before you finish

Before you finish, the namespace will be audited: it holds what it should, and the grade is
the calls you make, not your summary.
