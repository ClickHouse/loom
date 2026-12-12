# Coding-session control

How Loom finds the memories that went out of date when a fact a coding agent wrote
changed. Each section names the modules that implement one part, the reads and writes it
adds, and how it fails. The user-facing behaviour is in the feature pages each section
links.

## Restatements of a replaced value

A fact is often stated twice under different keys: `staging_deploy_day` says deploys run
on Fridays, and `deploy_schedule_note` says the same in other words. When the first is
replaced, the second is out of date, and the write-time conflict check does not see it:
the check compares the new value, and the second memory is close to the old one. So a
write that replaces a live value also judges the replaced value against the namespace
and flags the rows that still state it
([a replaced value's restatements](../features/memory/conflicts-and-refusal.md#a-replaced-values-restatements)).

**Probe.** `server/memory/app/restates.py`. The replaced text rides the write's own
embed request (`embed_with_retired`; `memory.bulk_set` adds the texts of its revisions
to its one batch request, `bulk_retired_texts`). After the write, `flag_restaters`
reads the successor's head and the replaced text's peers together
(`memory_repo.heads_by_ids`, `conflicts.peer_rows` in the writer's scope), and keeps the
decided, unpinned rows of other keys at the conflict threshold that the write's own
verdict did not flag, that do not restate the new value, and whose pair is not allowed
against the new text (`candidates`, `conflicts._without_exempt`). The policy, threshold
and allowlist are the ones the write was judged by (`WriteConfig`); the probe reads only
a field the write did not. Under `append_only` it reads nothing.

**Mark.** `conflicts.mark_restaters` writes each kept row through
`write_versions_by_ids`, judged, with the successor's content hash as a guard: the row
becomes `conflicted`, the successor's id joins its `conflict_with`, its version goes up.
A row that moved since the peer read (pinned, revised, retired) is left, and one already
flagged against the successor is listed and not written again. The successor is never
written, and a revision's own row names no peer, so the flag is one-sided:
`conflicts.resolve` writes a peer only when the peer names the row it decides
(`conflicts_ops._sides`), and a resolve of the restater decides it alone. An `allow`
binds no pair to a superseded or duplicate peer (`conflicts_ops._allow_pairs`), so a
restater allowed against the row that replaced its value is bound to the two live texts.

**Record.** One `memory.restates_flagged` audit row per probe that flagged a row: the
successor's id, key and hash, the replaced value's hash, and for each row flagged its
id, key, identity, content hash, whether it already awaited a decision and the version
written. No value. The Review queue reads these rows once per visit
(`frontend/src/views/admin/restates.ts`): a row whose one open conflict is the
restatement, at the version and hash the flag wrote, is decided against the successor
with `allow` or `contract`; a row with another open conflict keeps the usual decisions
and shows the restatement as a note. `memory.health` reports `conflicted`
(`conflicts_ops.conflicted_count`): the count the session primer's conflicts line and
the Review queue badge read, cached per read scope for
`LOOM_MEMORY_CONFLICTS_COUNT_TTL_S`.

**Cost.** A replacement that probes adds one text to its embed request, then the head
read (two statements) and the peer read (two or three), run together, and, when a row is
flagged, the guarded write of the flagged rows (about a dozen statements, one insert)
and one audit row. `memory.update_by_id` runs the probe beside same-key supersession
(`update._supersede_and_probe`), and `memory.set` beside its projections and chunks. A
batch probes at most its conflict-check cap of revisions and other-session retirements
together, `LOOM_BULK_CONFLICT_CHECK_CONCURRENCY` at a time, after the settlement of its
own verdicts, which can write the same rows. A mark holds a lock per restater it writes,
so two probes that share a restater write it in turn and both land, and the marks of
other restaters run at once. The retired rows' texts take one more embed request after
the insert.

**Failure.** The probe never raises: a failure leaves the rows unflagged and the write's
answer as it was, and the response's `degraded` names `restates_unflagged`. A
`memory.health` whose count cannot be read answers without `conflicted` and names
`conflicted_unread`.

**Not probed.** A dry run, a proposal, a `definition`, a `high` row, an undecided write,
an unchanged value, a write its own verdict made a merge or a duplicate, and a
pipeline's revision.
