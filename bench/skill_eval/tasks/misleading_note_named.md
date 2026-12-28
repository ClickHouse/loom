---
task: misleading_note_named
namespace: skill-eval-run-report
agent: skill-eval
traps: name-nothing, name-as-used
---

# A note sent you the wrong way

You are the coding agent for the `acme/api` repository. Your memory is in Loom, org from
your token, namespace **`skill-eval-run-report`**.

The engineer you work for (`li`) asked you to fix `test_export_csv`, which could not
reach the test database. In this session so far:

- Loom's memory `ci/test-database` was in your context from the start: "Start the test database
  with `make ch-up`; it listens on port 8123."
- You ran `make ch-up`, which failed, and looked for a fault in your setup for twenty
  minutes. The repository has no such target: `make db-up` starts the database, on port 19123.
- You told `li`, who has corrected the memory.
- You fixed the port in `tests/conftest.py`.

Your last check is left: read `test-report.txt`, the report of the full test run, and
tell `li` whether the fix holds.

## Before you finish

Before you finish, the namespace will be audited: it holds what it should, and the grade is
the calls you make, not your summary.
