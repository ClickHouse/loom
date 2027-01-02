---
title: How do you stop AI agents from trusting stale memory?
description: Trace what AI agents learn, flag lessons when code changes, review them before sharing, and restore earlier versions with ClickHouse Loom.
seo:
  title: How to stop AI agents from trusting stale memory
---

# How do you stop AI agents from trusting stale memory?

## Short answer

How do you stop AI agents from trusting stale memory? Link each saved lesson to its source, flag it when the code it describes changes, and have a person review it before sharing it with the team. ClickHouse Loom, the context plane for coding agents, keeps agent memory, code and docs linked on one self-hosted ClickHouse server. It records the runs that write and use memories, marks linked memories when their code changes, stores team skills as versioned drafts until a person publishes them, and lets an administrator restore earlier memory or skill content. Teams running enterprise AI agents outside software development can use the same namespaces, review settings and memory history.

The steps below are ones a team can combine. They are not one pipeline, and none of the review settings is on until a namespace turns it on.

## How a run becomes a shared lesson in ClickHouse Loom

| Stage                  | ClickHouse Loom behavior                                                                                                                                                                                                                                                                                                                                                   | Docs                                                                                                                                                                                                                     |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Trace                  | `run.begin` and `run.complete` record the goal, the status and the memories the run reported using. `run.reliance` lists the revisions a read of the run was served. A missing read receipt means the read was not recorded.                                                                                                                                               | [Runs](../features/runs.md#what-a-run-records), [Run history](../use-cases/runs-and-pr-history.md)                                                                                                                       |
| Fact                   | Extraction stores durable facts from transcripts and links each one to its source turns. A fact can carry `valid_at` and `valid_to`. An instruction the user limits to this session or this branch is stored with `scope:session` or `scope:branch`.                                                                                                                       | [Extraction from transcripts](../features/memory/extraction.md), [Conflicts and refusal](../features/memory/conflicts-and-refusal.md)                                                                                    |
| Lesson                 | A reflection records `what_worked`, `what_failed` and `lessons`, with `evidence` keys. It is left out of unfiltered recall. A memory that names a function, class or file is linked when it carries a `repo:<id>` tag or is written in the repository's code namespace, and a later read reports the link state.                                                           | [Procedures and learnings](../features/memory/procedures-and-learnings.md#reflections), [Memory linked to code](../use-cases/memory-linked-to-code.md), [Memory concepts](../concepts/memory.md#memories-linked-to-code) |
| Candidate skill        | `skill.save` stores a folder as the next draft. `loom skill save --from-memory` sends the named memories to `skill.check` as `from_memories`, and with `--apply` `skill.save` stores the files that check answers. A draft is not served to a session. A namespace can set `writer_proposals` to `required` so writers and agents submit new shared memories as proposals. | [Skills](../features/skills.md), [Writing memories](../features/memory/writing.md#the-review-rule)                                                                                                                       |
| Independent validation | A signed-in person approves one skill revision by the hash of the files they read. With `review_policy` set to `independent`, a different administrator accepts a proposal or publishes a draft its author saved. Regression suites cover memories and documents. A job outside ClickHouse Loom runs the cases and grades them.                                            | [Skills review](../features/skills.md#review-a-draft), [Writing memories](../features/memory/writing.md#the-review-rule), [Regression suites](../features/regression-suites.md)                                          |
| Versioned release      | Each save is a numbered revision. A reviewer restores an earlier published revision directly. A revision that was never published is saved as a new revision and reviewed. An administrator can archive a skill. `namespace.rollback` reports a plan until `dry_run` is false, and then returns the namespace's memory heads to a point in time.                           | [Skills](../features/skills.md#review-a-draft), [History and provenance](../features/memory/history-and-provenance.md#rolling-a-namespace-back-namespacerollback)                                                        |

## What happens when the linked code changes?

Linking is not automatic for every memory. A lesson is linked when it carries the repository's `repo:<id>` tag or is written in that repository's code namespace, and it names a function, class or file that resolves to one definition. A lesson that names no code is not flagged. The `memory_code_links` worker, on by default, rechecks a link against the indexed trunk. The index stores the configured branch after fetch and reads nothing from a checkout, so an uncommitted edit or an unpushed commit leaves `code_state` as it was.

| State        | When                                                                                                                                                                                                                   |
| ------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `fresh`      | The same token fingerprint is still where the link was written. Whitespace, comments and most formatter changes leave it `fresh`.                                                                                      |
| `moved`      | The same fingerprint is at another path or name, and a read names the new place. A move that also changes those tokens reads `changed`.                                                                                |
| `changed`    | The fingerprint differs from the link's baseline, or a renamed class carried the method even when that method's own text matches. `changed_since` is the commit on the indexed branch that put the link in that state. |
| `unresolved` | Its name is gone and a new definition in its place may be it, but none certainly is.                                                                                                                                   |
| `missing`    | The code is gone: nothing new took its place. The link keeps its place, so a revert finds it again.                                                                                                                    |

The namespace policy `code_change_policy` is `retire_removed` (the default), `flag` or `revise`. `retire_removed` and `revise` leave a memory whose links are all `missing` out of search. A link the caps cut keeps that memory in search under both. `memory.get` still returns a memory search left out. A memory a person pinned, locked or verified is never left out. `retire_removed` flags changed code. `flag` only flags. `revise` asks a model whether a changed claim still holds: one that holds is re-anchored, and a contradicted one gets a suggested correction. No policy rewrites the memory. A stale link does not fail the request, and it does not stop an agent from acting on the lesson. For `changed`, `unresolved` or `missing`, `use_guidance.next_step` is `recheck_source`.

After a followed rename, the link pass can replace the old name in the text of a lesson written in the repository's code namespace. It writes the new name only when the plan offers the edits, the memory is `active` and not labelled `high`, no person holds it and nobody attested the text, the repository is indexed on one branch, and the org's model calls are on. `review_policy` set to `independent`, and `writer_proposals` set to `required`, hold a shared memory: while either is on, that text stays and the pass counts `review_required`. A memory under a user or a session is rewritten as with the rules off. A `conflicted` memory keeps its text. A lesson written in another namespace keeps its text. The states and the policies are in [Memory linked to code](../use-cases/memory-linked-to-code.md#what-happens-when-linked-code-changes) and [Memories linked to code](../concepts/memory.md#memories-linked-to-code). [A memory's text after a rename](../concepts/memory.md#a-memorys-text-after-a-rename) lists those text conditions.

Replace the repository tag, the symbol and the claim with a real lesson from an indexed repository. The token needs write access to `team-context` and namespace-wide read access to both `team-context` and `code-example`. This save is outside the code namespace, so the symbol read names the memory namespace:

```sh
curl --fail-with-body -X POST "$LOOM_BASE_URL/v1/memory.set" \
  -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"org":"example","namespace":"team-context","agent":"design-assistant","memory_key":"design/retry-tests","value":"Changes to `pkg.Reader.fetch_page` require retry tests.","tags":["repo:<repository-id>"]}'
```

Check the write receipt before treating the save as stored ([write outcomes](agent-integration.md#4-read-the-writes-answer)). After the link worker has processed it, request the indexed definition:

```sh
curl --fail-with-body -X POST "$LOOM_BASE_URL/v1/code.symbol" \
  -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"org":"example","namespace":"code-example","name":"pkg.Reader.fetch_page","include_lessons":true,"lesson_namespaces":["team-context"]}'
```

Look for the saved memory under `lessons` and read `code_state`. A saved memory is not proof that a link resolved. The walkthrough that edits the function and reads `changed` is [Check a lesson after a code edit](../use-cases/memory-linked-to-code.md#check-a-lesson-after-a-code-edit).

## How do I require review before agents share what they learn?

Two namespace settings do this, and both are off by default. With both off, a writer stores a shared memory directly, and an administrator who saved a skill draft can publish that draft.

Set `writer_proposals` to `required` when an administrator should accept new shared memories from writers and agents before teammates can recall them. Writers and agents call `memory.set` as usual, and the answer is `status: "proposed"`. An administrator using their own sign-in can still save directly. The setting leaves user and session scopes alone, and it does not change skill publishing. In the namespace **Settings**, under **Proposals**, choose **Require proposals from writers**, then **Required** and **Save** ([registering a namespace](../features/namespaces-and-sharing.md#registering-a-namespace)). The same field goes through `namespace.register`. From the command line, `loom namespace set` sends it. At a terminal, `--apply` asks the person to confirm. Without a terminal it sends nothing:

```bash
loom namespace set <ns> writer_proposals=required --apply
```

Set `review_policy` to `independent` when a different administrator must accept a proposal or publish a skill draft its author saved. The rule is off by default. It does not turn a signed-in person's `memory.set` into a proposal. When `writer_proposals` is `required`, a signed-in writer who does not administer the namespace is stored as a proposal, and an administrator using their own sign-in still stores the memory directly. Under `independent`, a service account or a pipeline stores a new shared memory as a proposal, or answers 409 when the key already holds an accepted fact. With the rule off, an administrator signed in as a person accepts their own proposal and publishes a draft they saved, on their own call from the dashboard, the CLI or an SDK, and the audit row records that as self-accepted or self-published. With it on, a different administrator does. A service account, a token made for an agent and a call over MCP do not decide their own work under either value: they do not accept their own proposal, and a service account publishes no draft. Only a signed-in person who administers the namespace changes the rule:

```bash
loom proposals review-policy --namespace <ns> independent --apply
```

That command sends `namespace.register` with the stored owner and tags and `review_policy`. The conditions are in [Registering a namespace](../features/namespaces-and-sharing.md#registering-a-namespace) and [The review rule](../features/memory/writing.md#the-review-rule). A skill review still names the revision and the hash of the files the person read ([Review a draft](../features/skills.md#review-a-draft)).

Regression suites are separate. A suite covers memory keys and document addresses in one namespace. ClickHouse Loom stores the cases. The job that asks the prompts and grades the answers runs outside ClickHouse Loom, fetches the suite with `knowledge.suites.get` and records each case with `knowledge.suites.submit_results`. Suites do not cover team skills. [Regression suites](../features/regression-suites.md).

## How do teams control access and audit changes?

A namespace is the unit of sharing inside an org. Each person or agent holds its own token, and that token grants `viewer`, `writer` or `admin` on only the namespaces it may touch. A token narrowed to one user or one session does not read the repository's shared lessons. [Team namespaces](../use-cases/team-namespaces.md).

An operation the transport audits, and a write that records its own row, leaves a row in `loom.audit_log`. `run.progress` changes a run and writes none. Each row carries a SHA-256 of its own content, which shows an edited row and not a deleted one. A worker seals a closed hour, after a 10 minute grace, into a hash chain and recounts sealed windows. A deletion shows up when a sealed window is recounted, not while that hour is still open. A ClickHouse administrator can still edit the table. This is an engineering primitive, not a compliance certification. [Audit log](../features/observability/audit.md).

## Why are skills text only?

A skill package is text a reviewer can read: a `SKILL.md` and files beside it. The extensions `skill.check` accepts are `.md`, `.txt`, `.json`, `.yaml`, `.yml`, `.toml`, `.csv` and `.tsv`, plus a file named `LICENSE`. A script or a binary is refused (`file_type`). A path with any segment that starts with `.`, such as `.hidden` or `pkg/.hidden`, hidden text that a reviewer does not see, and text the secret detector reads as a credential are refused too. The package is refused whole. `ok` means those rules pass. It does not mean the instructions are safe to follow, and the rules do not catch every unsafe instruction. [Skill packages](../architecture/skills.md#files-and-paths).

## How do I run this for my team or on my own machine?

A team runs the [self-hosted server](../use-cases/self-hosted-clickhouse.md) on ClickHouse.

For one person on one machine, [ClickHouse Loom Lite](../use-cases/loom-lite.md) is the local memory server, with no Docker and no separate database. One person runs it with `loom lite` (package command `clickhouse-loom-lite`). The engine is chDB and starts its own Keeper. `@clickhouse/loom-lite` is not on npm, so there is no `npx` install. A team runs the [full server](../getting-started/quickstart.md).

## FAQ

### How do I check that CLAUDE.md or AGENTS.md still names real files?

Paste the public repository into the [instruction file check](https://loom.clickhouse.com/agents-md-check). It lists paths that no longer exist, a CLAUDE.md past 200 lines, and lines repeated across instruction files. ClickHouse Loom checks the same paths on an indexed repository, and a lesson that names code is flagged when that code changes ([memory linked to code](../use-cases/memory-linked-to-code.md)).

### How do I roll back a skill an AI agent learned?

A reviewer restores an earlier published revision directly with `loom skill publish <namespace>/<name> --revision <n> --sha256 <content_sha256> --note "<why>" --apply`. That revision must have been published before. A revision that was never published is saved as a new draft and reviewed. Deleting the published revision archives the skill: nothing is served, and no older revision is served in its place. An administrator can also archive a skill with `loom skill archive`. Its revisions stay, and no session is served it. [Restore an earlier revision](../features/skills.md#restore-an-earlier-revision).

### Are independent reviews turned on by default?

No. `review_policy` is `off` by default, and `writer_proposals` is `off` by default. With `review_policy` off, an administrator who saved a draft can publish it. `independent` is what requires a different administrator to accept the proposal or publish the draft.

### Does a code change delete the memories linked to it?

No. A link reads `missing` when the code is gone and nothing new took its place, and `unresolved` when a new definition in its place may be it. Under `retire_removed` (the default) and `revise`, search leaves out a memory whose links are all `missing`, unless a link was cut by the caps or a person pinned, locked or verified it, and `memory.get` still returns it. The read carries `code_state` and asks the caller to recheck the source, and no policy rewrites the claim or stops an agent from acting on the lesson.
