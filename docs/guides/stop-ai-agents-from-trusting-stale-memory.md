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

| Stage                  | ClickHouse Loom behavior                                                                                                                                                                                                                                                                                                        | Docs                                                                                                                                                                                                                     |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Trace                  | `run.begin` and `run.complete` record the goal, the status and the memories the run reported using. `run.reliance` lists the revisions a read of the run was served. A missing read receipt means the read was not recorded.                                                                                                    | [Runs](../features/runs.md#what-a-run-records), [Run history](../use-cases/runs-and-pr-history.md)                                                                                                                       |
| Fact                   | Extraction stores durable facts from transcripts and links each one to its source turns. A fact can carry `valid_at` and `valid_to`. An instruction the user limits to this session or this branch is stored with `scope:session` or `scope:branch`.                                                                            | [Extraction from transcripts](../features/memory/extraction.md), [Conflicts and refusal](../features/memory/conflicts-and-refusal.md)                                                                                    |
| Lesson                 | A reflection records `what_worked`, `what_failed` and `lessons`, with `evidence` keys. It is left out of unfiltered recall. A memory that names a function, class or file is linked when it carries a `repo:<id>` tag or is written in the repository's code namespace, and a later read reports the link state.                | [Procedures and learnings](../features/memory/procedures-and-learnings.md#reflections), [Memory linked to code](../use-cases/memory-linked-to-code.md), [Memory concepts](../concepts/memory.md#memories-linked-to-code) |
| Candidate skill        | `skill.save` stores a folder as the next draft, and `skill.save --from-memory` starts a draft from named memories. A draft is not served to a session. A namespace can set `writer_proposals` to `required` so writers and agents submit new shared memories as proposals.                                                      | [Skills](../features/skills.md), [Writing memories](../features/memory/writing.md#the-review-rule)                                                                                                                       |
| Independent validation | A signed-in person approves one skill revision by the hash of the files they read. With `review_policy` set to `independent`, a different administrator accepts a proposal or publishes a draft its author saved. Regression suites cover memories and documents. A job outside ClickHouse Loom runs the cases and grades them. | [Skills review](../features/skills.md#review-a-draft), [Writing memories](../features/memory/writing.md#the-review-rule), [Regression suites](../features/regression-suites.md)                                          |
| Versioned release      | Each save is a numbered revision, and only the latest can be published. To serve earlier skill text, save it as a new revision and publish that. An administrator can archive a skill. `namespace.rollback` returns the namespace's memory heads to a point in time.                                                            | [Skills](../features/skills.md#review-a-draft), [History and provenance](../features/memory/history-and-provenance.md#rolling-a-namespace-back-namespacerollback)                                                        |

## What happens when the linked code changes?

Linking is not automatic for every memory. A lesson is linked when it carries the repository's `repo:<id>` tag or is written in that repository's code namespace, and it names a function, class or file that resolves to one definition. A lesson that names no code is not flagged. The `memory_code_links` worker, on by default, rechecks a link against the indexed trunk. An uncommitted edit in a checkout is not in the index, so it leaves `code_state` as it was.

| State        | When                                                                                      |
| ------------ | ----------------------------------------------------------------------------------------- |
| `fresh`      | The definition is where it was, with the text the memory was written against.             |
| `moved`      | Its file moved, or it was renamed with nothing else changed, or it moved to another file. |
| `changed`    | Its text changed after the memory was written. `changed_since` names that commit.         |
| `unresolved` | Its name is gone and a new definition in its place may be it, but none certainly is.      |
| `missing`    | The code is gone. The link keeps its place, so a revert finds it again.                   |

The namespace policy `code_change_policy` is `retire_removed` (the default), `flag` or `revise`. `retire_removed` leaves a memory whose links are all `missing` out of search, and flags changed code. `memory.get` still returns it. A memory a person pinned, locked or verified is never left out. `flag` only flags. `revise` also asks a model whether a changed claim still holds: one that holds is re-anchored, and a contradicted one gets a suggested correction. No policy rewrites the memory. A stale link does not fail the request, and it does not stop an agent from acting on the lesson. For `changed`, `unresolved` or `missing`, `use_guidance.next_step` is `recheck_source`.

After a followed rename, the link pass can replace the old name in the text of a lesson written in the repository's code namespace, when the swap is certain, nobody holds the lesson and the repository is indexed on one branch. A lesson written in another namespace keeps its text. The states, the policies and that rewrite are in [Memory linked to code](../use-cases/memory-linked-to-code.md#what-happens-when-linked-code-changes) and [Memories linked to code](../concepts/memory.md#memories-linked-to-code).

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

Set `review_policy` to `independent` when a person other than the author must accept a new shared memory or publish a skill draft the author saved. The rule is off by default. With it off, an administrator signed in as a person accepts their own proposal and publishes a draft they saved, and the audit row records that as self-accepted or self-published. A service account, a token made for an agent and a call over MCP do not publish their own draft under either value. Only a signed-in person who administers the namespace changes the rule:

```bash
loom proposals review-policy --namespace <ns> independent --apply
```

That command sends `namespace.register` with the stored owner and tags and `review_policy`. The conditions are in [Registering a namespace](../features/namespaces-and-sharing.md#registering-a-namespace) and [The review rule](../features/memory/writing.md#the-review-rule). A skill review still names the revision and the hash of the files the person read ([Review a draft](../features/skills.md#review-a-draft)).

Regression suites are separate. A suite covers memory keys and document addresses in one namespace. ClickHouse Loom stores the cases. The job that asks the prompts and grades the answers runs outside ClickHouse Loom, fetches the suite with `knowledge.suites.get` and records each case with `knowledge.suites.submit_results`. Suites do not cover team skills. [Regression suites](../features/regression-suites.md).

## How do teams control access and audit changes?

A namespace is the unit of sharing inside an org. Each person or agent holds its own token, and that token grants `viewer`, `writer` or `admin` on only the namespaces it may touch. A token narrowed to one user or one session does not read the repository's shared lessons. [Team namespaces](../use-cases/team-namespaces.md).

State-changing operations write a row to `loom.audit_log`. Each row carries a SHA-256 of its own content, and a worker seals closed hourly windows into a hash chain, so an edit or a deletion of the log is detectable on the next verifier pass. A ClickHouse administrator can still edit the table. This is an engineering primitive, not a compliance certification. [Audit log](../features/observability/audit.md).

## Why are skills text only?

A skill package is text a reviewer can read: a `SKILL.md` and files beside it. The extensions `skill.check` accepts are `.md`, `.txt`, `.json`, `.yaml`, `.yml`, `.toml`, `.csv` and `.tsv`, plus a file named `LICENSE`. A script or a binary is refused (`file_type`). A path that starts with a dot, hidden text that a reviewer does not see, and text the secret detector reads as a credential are refused too. The package is refused whole. `ok` means those rules pass. It does not mean the instructions are safe to follow, and the rules do not catch every unsafe instruction. [Skill packages](../architecture/skills.md#files-and-paths).

## How do I run this for my team or on my own machine?

A team runs the [self-hosted server](../use-cases/self-hosted-clickhouse.md) on ClickHouse.

For one person on one machine, [ClickHouse Loom Lite](../use-cases/loom-lite.md) is the local memory server, with no Docker and no separate database. The package is not on PyPI yet. A final release publishes it to PyPI and npm once the Pillow release Lite pins is on PyPI, and a release candidate does not. Until then, run the [full server](../getting-started/quickstart.md).

## FAQ

### How do I roll back a skill an AI agent learned?

Read the earlier revision with `loom skill show <namespace>/<name> --revision <n>`, save that text as a new revision, and publish the new revision. Only the latest revision can be published, so deleting the published one does not bring the previous text back: the skill is archived and nothing is served. An administrator can also archive a skill with `loom skill archive`. Its revisions stay, and no session is served it. [Review a draft](../features/skills.md#review-a-draft).

### Are independent reviews turned on by default?

No. `review_policy` is `off` by default, and `writer_proposals` is `off` by default. With `review_policy` off, an administrator who saved a draft can publish it. `independent` is what requires a different administrator to accept the proposal or publish the draft.

### Does a code change delete the memories linked to it?

No. A link reads `missing` when the code is gone, and `changed` when its text changed. Under the default `retire_removed`, search leaves out a memory whose links are all `missing`, unless a person pinned, locked or verified it, and `memory.get` still returns it. The read carries `code_state` and asks the caller to recheck the source. No policy rewrites the claim or stops an agent from acting on the lesson. A followed rename can replace the old name in a lesson written in the repository's code namespace.
