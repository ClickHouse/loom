---
title: Trim a rules file
description: Shorten or audit AGENTS.md, AGENTS.override.md or CLAUDE.md and keep the link from each line Loom wrote back to its memory.
---

# Trim a rules file

Shorten or audit `AGENTS.md`, `AGENTS.override.md` or `CLAUDE.md` and keep the link from
each line Loom wrote back to its memory. `memory.instructions_plan` turns rules a person
stated in coding sessions into proposed edits for one of those files. The op writes
nothing. The client applies the edit, and a person reviews it. The checks, the file the
client loads and the limits are on
[repository instruction files](../features/memory/repo-instructions.md).

## Ask for the edit

In Claude Code or Codex, ask to put Loom's rules for the repository into its instruction
file. The `loom-promote` skill runs `loom-instructions plan`. The script applies the
edits to the file the client loads and commits nothing. Review them with
`git diff <file>`.

The same script with `--ci` leaves the checkout alone and opens one pull request on the
`loom/instructions` branch
([from GitHub Actions](../features/memory/repo-instructions.md#from-github-actions)).

A plan that adds nothing can still rewrite or remove lines Loom wrote earlier. Each
added rule, rewrite, removal and close match is numbered, from one on a new plan. A
later plan that reads the text the last plan wrote continues those numbers. Say
`decline N` or `keep N` with that number, not with the file's line number.

The plugin prints a removal as `<N> - Line <file line> removed: <reason>.` A rewrite
prints `<N> ~ Line <file line> rewritten: that memory changed since it was added.`
That reason is a rewrite: the line stays, with the memory's current text.

## Read a removal

A line whose marker names a memory the caller can read comes back as a removal when that
memory no longer stands as a rule. The `reason` is:

| The memory now                                               | `reason`                                 |
| ------------------------------------------------------------ | ---------------------------------------- |
| Deleted, or another memory under its key                     | `deleted in Loom`                        |
| Rejected                                                     | `rejected in Loom`                       |
| Superseded, or marked a duplicate                            | `replaced by a newer memory`             |
| Expired                                                      | `expired in Loom`                        |
| Holds contact or secret details                              | `holds contact or secret details`        |
| A procedure                                                  | `is a procedure now; save it as a skill` |
| Said by the assistant alone                                  | `no longer a rule a person stated`       |
| Undecided                                                    | `no longer a decided rule`               |
| No longer one line of text                                   | `no longer one line of text`             |
| Waiting on a pull request or issue that has merged or closed | `out of date: <what happened>`           |

The words after `out of date:` name what happened:
`PR #<n> merged <day>`, `PR #<n> closed without merging <day>`,
`issue <ref> closed <day>`, `issue <ref> closed as not planned <day>`, or
`branch <name> merged in PR #<n> <day>`. The day is the calendar day it merged or
closed. The same strings, and the memory state behind each one, are under
[Lines Loom wrote earlier](../features/memory/repo-instructions.md#lines-loom-wrote-earlier).

In a checkout the script applies that removal before you answer, and `keep N` puts the
line back. On the rules pull request the removal is a diff line until the file is edited
or the pull request merges.

## Keep the marker

Every line Loom writes ends with an HTML comment. The comment's text is
`loom:`, 12 hex digits, a dot and 8 hex digits:

```markdown
- Run make check before a push. <!-- loom:3f2a9c1e7b4d.9e1c22ab -->
```

The 12 digits are the first 12 of the memory id with the dashes removed. The 8 are the
first 8 of its content hash. `server/memory/domain/instruction_lines.py` (`marker_for`)
builds `loom:<12 hex>.<8 hex>`, and the line matches
`<!-- loom:<12 hex>.<8 hex> -->`.

To see the source memory, paste `loom:3f2a9c1e7b4d.9e1c22ab` into the search on the
dashboard's Memories page. Paste the marker, not the comment around it. That exact shape
lists the one memory it names in the current namespace. A namespace that has no such
memory says `No memory in <namespace> carries this marker.` Switch namespace and paste
the marker again.

When you shorten a line yourself, leave the comment on it. The file wins on wording, and
the marker is how the next plan and the dashboard find the memory. Deleting the comment
leaves a line the dashboard cannot trace, and a later plan can add the rule again.

## Say decline or keep

The Claude Code and Codex plugins take the same words, in the session that ran the plan
or a later one, while the checkout still holds that plan. The `loom-promote` skill runs
`loom-instructions decline` and `loom-instructions keep`.

| You say                         | What happens                                                                                                                         |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `decline N`                     | Records the decline and removes rule N. For a rewrite, the old line comes back. N is the plan's number.                              |
| `decline loom:<12 hex>.<8 hex>` | Records the same decline for a marker, including a line you already deleted and a line that has merged.                              |
| `keep N`                        | Records that you keep removal N and puts that line back. `keep` takes the plan's number. A marker is not a removal of the last plan. |

`decline` on a removal answers `Loom: <N> is a removal; say "keep <N>" to keep the line.`
`keep` on anything but a removal of the last plan answers
`Loom: <N> is not a removal of the last plan; nothing to keep.`

A numbered decline or keep is recorded in the namespace the rule came from, and the file
changes only after that record succeeds. While the recorded keep matches the line's
marker, the next plan does not remove the line, including when the memory is later
rejected or out of date. A later change to the memory's text, while it is still an
active rule, is still a rewrite.

## What the plan will not add

A memory the assistant said, with no person in its role tags, is refused
`said_by_assistant`. So is a memory with no role tag, unless the request names it in
`memory_ids`. A memory a person said passes that check: `source_role:user`, including
when the tags also hold `source_role:assistant`. The plugin prints
`x Not added <id>: the assistant suggested it; no person stated it.`

A line already in the file whose memory is now said by the assistant alone is a removal,
with reason `no longer a rule a person stated`, not a new refusal.

## Related

- [Check a public repository's CLAUDE.md and AGENTS.md](https://loom.clickhouse.com/agents-md-check) for paths that no longer exist, a file past 200 lines, and lines repeated across instruction files.
- [Repository instruction files](../features/memory/repo-instructions.md)
- [Agent instruction files](../features/integrations/agent-instructions.md): the Loom setup block, which a plan does not edit.
- [Dashboard](../features/dashboard.md#the-pages): the Memories page search that takes a marker.
