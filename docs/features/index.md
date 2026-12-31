---
seo:
  description: Find Loom features for agent memory, knowledge documents, code search, work records, and governance.
mode: wide
---

# Features

Loom gives agents memory, source material, and records of prior work in a namespace they can access.

## Find and share context

- [Write and revise memory](memory/writing.md)
  Save facts, import records, and review conflicts.
- [Repository instruction files](memory/repo-instructions.md)
  Turn rules a person stated into reviewed lines of `AGENTS.md` or `CLAUDE.md`.
- [Link and kind suggestions](memory/link-suggestions.md)
  Accept or reject the links and kinds Loom suggests for what a coding session saved.
- [Retrieve context](unified-search.md)
  Search across memory, profile data, documents, and past conversations.
- [Search and cite documents](knowledge.md)
  Ingest files and document sources, then retrieve cited passages.
- [Live queries](live-queries.md)
  Read current rows from another ClickHouse through operations a namespace admin approved.
- [Living documents](living-documents.md)
  See which document sections may be stale after the code they describe changed, and where to fix them.
- [Index repositories](code-index/overview.md)
  Find definitions, callers, and code revisions. Link memory to the source it describes.
- [List and read skills](skills.md)
  See the skills a server holds, read one, and check a skill folder.

## Track work across sessions

- [Conversations and sessions](conversations-and-sessions.md) cover transcript capture and session briefs.
- [Runs](runs.md) record task execution and the memories it used, and an active run's live state, checks and overlaps with other runs.
- [Tasks and decisions](tasks-and-decisions.md) give agents a shared inbox, a decision record, and questions an agent asks a person.
- [Plans and handoffs](plans-and-handoffs.md) show where a plan, a progress note and a handoff go.
- [Tracker](tracker/overview.md) connects issues, pull requests, and CI history.
- [Entity graph](entity-graph.md) relates entities from namespace data.
- [Team vocabulary](team-vocabulary.md) gives a namespace's terms usage notes, code refs and aliases.
  [Ontology for AI coding agents](../guides/ontology-for-ai-coding-agents.md) says when to use it.
- [Ontology files](ontology-files.md) export a namespace's vocabulary as one YAML or JSON file.

## Govern use

- [Namespaces and sharing](namespaces-and-sharing.md) explains what readers and writers can access.
- [Provenance of copied text](provenance.md) says who wrote a document's text and how its writer knows it, and keeps copied text from steering an agent.
- [Memory lifecycle](memory/lifecycle.md) follows a memory from a save through a code change, a review and removal.
- [History and provenance](memory/history-and-provenance.md) shows who wrote a memory and how it changed.
- [Past-time reads](memory/past-time-reads.md) answer what a key held at an earlier time, with what the answer covers.
- [Provenance, assumption invalidation, and conflicts](../architecture/provenance-and-conflicts.md) maps non-code invalidation, dependency chains, branch freshness, and multi-agent conflict handling.
- [Retention and erasure](memory/retention-and-erasure.md) covers expiry and scoped deletion.
- [Credential inventory](credentials.md) lists every stored credential to the admins who answer for it, with its age and uses and never its value.
- [Regression suites](regression-suites.md) keep the cases a change to selected memory keys must not break, for administrators only.
- [Deployment decision strata](memory/decision-strata.md) draw a namespace's own sample of mined decisions and documents per origin, for administrators to measure decision mining on.
- [Audit](observability/audit.md), [cost and usage](observability/cost-and-usage.md), and [telemetry](observability/telemetry.md) show what the server did and what model calls cost.

Connect via an [integration](integrations/index.md) or review activity and records in the [dashboard](dashboard.md).
See [what's included](../getting-started/whats-included.md) for the full capability inventory.
