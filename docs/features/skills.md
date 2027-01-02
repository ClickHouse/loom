# Skills

A skill is a folder of instructions an agent loads for a task. Loom lists built-in skills alongside the skills your team publishes in a namespace. Use `skill.list` to find one and `skill.get` to read it. To share a skill, save a draft and [choose who reviews and publishes it](#review-a-draft).

## What a skill is

A skill is a `SKILL.md` and the text files beside it. The YAML frontmatter of `SKILL.md` carries a `name` and a `description`; an agent reads the description to decide when the skill applies, and loads the text when it does.

Loom holds a skill folder to its package rules: text files only, no host configuration, no hidden text. [Skill packages](../architecture/skills.md) lists every rule and the content hash that names a package.

## The built-in skills

A server image holds three skills. They are product text: the same for every tenant, and read-only.

| Name          | What it is                                 | How the server serves it                                        |
| ------------- | ------------------------------------------ | --------------------------------------------------------------- |
| `loom`        | The agent guide: how an agent uses Loom    | [`mentor.guide`](../reference/operations/mentor.md#mentorguide) |
| `loom-memory` | When and how to write a fact to Loom       | The [MCP skills extension](../reference/mcp.md#skills)          |
| `loom-code`   | When to ask the code index before a `grep` | The [MCP skills extension](../reference/mcp.md#skills)          |

Each is a `SKILL.md` and a `reference.md`. The MCP skills extension serves a skill to a client that declares the extension, on a connection that lists the tool the skill routes to. `LOOM_MCP_SKILLS_ENABLED=false` turns the extension off; the catalog still lists the two skills, and their notice says they are not served.

A coding-agent plugin ships its own copies of some of these skills, and others besides. The catalog does not list a plugin's skills: the server image does not hold them, and the server cannot see which plugin release a host runs. [Skills without the plugin](integrations/standalone-skills.md) covers the copies an agent installs in a skills folder.

### Add a skill beside a built-in skill

A built-in skill is one of the three in the table above, which `skill.list` answers with `kind` `builtin`. A skill that only a coding-agent plugin ships is not built-in: the server image does not hold its text.

A team that wants its own rules for a task a built-in skill covers adds a skill beside the built-in. It does not save a copy of the built-in and edit it:

- **A copy does not follow the server.** A built-in's text changes with the server's version. A copy keeps the text it was made from, with any error that text had.
- **A session is listed both.** The built-in and the copy are served side by side, under one name when the copy kept the name.

The skill to save is short. It has its own name, a description that says when it applies, and a body that tells the session to load the built-in first and then gives the team's own rules:

```markdown
---
name: team-memory-rules
description: Use with loom-memory when you save a fact for this team. Adds the team's rules for what to save and where.
---

# Team memory rules

Load the built-in skill `loom-memory` first and follow it. The rules below add to it.

- Save to the namespace `{{loom.skill_namespace}}`.
- Start the key of a decision with the service it is about.
- Save a deploy note only after the deploy has finished.
- Never save the text of a customer's ticket.
```

`skill.check` and `skill.save` report two findings for a `SKILL.md` that stands in a built-in's place:

| Finding        | Reported when                                                                            |
| -------------- | ---------------------------------------------------------------------------------------- |
| `builtin_name` | The frontmatter's `name` is the name of a built-in skill                                 |
| `builtin_text` | The text repeats at least 10 lines of a built-in's `SKILL.md`, and at least half of them |

```text
finding    builtin_name             SKILL.md: This name is a built-in skill's, so a session is listed two skills with one name. Give the team's skill its own name and have it tell the session to load the built-in first.
finding    builtin_text             SKILL.md: 45 of the 46 lines of the built-in skill `loom-memory` are repeated here. The built-in changes with the server: keep the team's own rules and tell the session to load the built-in first.
```

`loom skill check` reports neither finding for the skill above: it names the built-in and repeats none of its text. A line counts when it has 20 characters or more after trimming and is not a heading, so shared section names do not count, and a quoted paragraph of under 10 lines is not a copy.

Neither finding refuses anything: the folder is still a package Loom accepts, and a save stores it. `loom skill check`, the plan of `loom skill save` and `loom skill save --apply` each print them, and the dashboard lists them under **Worth a look** with a link to this section. [Skill packages](../architecture/skills.md#findings) gives the rule for a repeated line.

## A namespace's skills

A memory namespace holds skills of its own, saved with `skill.save`. Each save is a numbered revision of the skill the folder's frontmatter names, and a saved revision is a **draft**: the writers of the namespace list and read it, and no session is served it. A namespace administrator can publish with `skill.decide`, subject to the independent review setting. Writers can approve another person's draft with `skill.review`. Once an administrator approves the revision, the author can also publish it with `skill.review`. All readers then receive that revision. An administrator can reject a draft or archive a skill with `skill.decide`, and delete a revision or a whole skill with `skill.delete`.

A skill has a state, and each of its revisions has one:

| A skill is    | When                                            | The dashboard says |
| ------------- | ----------------------------------------------- | ------------------ |
| `unpublished` | No revision is served, and no decision says why | Not published      |
| `published`   | A revision is served                            | Published          |
| `archived`    | A decision serves nothing                       | Archived           |

| A revision is | When                                             | The dashboard says |
| ------------- | ------------------------------------------------ | ------------------ |
| `draft`       | No decision names it                             | Draft              |
| `published`   | It is the served revision                        | Published          |
| `rejected`    | Its last decision is a rejection                 | Sent back          |
| `superseded`  | It was published, and another revision is served | Superseded         |
| `withdrawn`   | It was published, and nothing is served          | Withdrawn          |

The dashboard shows the labels on the right. **Send back** records a `reject` decision. Both **Save draft** and **Send for review** create a draft that other writers can read. **Approve** records one review and leaves the draft open. A contributor can publish after an administrator approves that revision. An administrator can [publish directly or ask for review](#review-a-draft), subject to the namespace's independent review rule.

Your role in the namespace determines which revisions you can read and which actions you can take.

| Role in the namespace | What you can read                                               | What you can do                                                                                                                                                          |
| --------------------- | --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `viewer`              | Built-in skills and published revisions                         | List and read. Drafts stay out of the count. A draft lookup returns `found=false`.                                                                                       |
| `writer`              | Everything a viewer can read, plus drafts and earlier revisions | Save drafts with `skill.save`. Use `skill.review` to approve a draft you did not help write or publish a draft you helped write after admin approval.                    |
| `admin`               | The same revisions as a writer                                  | Save and review drafts. Your approval lets a contributor publish that revision. Use `skill.decide` to publish directly, reject or archive. Use `skill.delete` to delete. |

A reader below `writer` is served what was published and nothing else. Its list row of a published skill is the served revision's, with no open draft, and its read answers the served revision. It reads a superseded revision by its number, as unserved text. A skill that serves nothing does not exist for it.

A collection holds no skill: `skill.save` refuses one.

### Name the namespace in a skill

A team's skill usually says where to write: "save the decision to our namespace". Write that namespace as the token `{{loom.skill_namespace}}`, never as its name:

```markdown
Save each decision with `memory.set` in the namespace `{{loom.skill_namespace}}`.
```

The token always means the namespace that holds the skill, so the same text is right in every namespace that saves a copy. Loom stores and serves the token as written and never fills it in: the text a session reads is the text an administrator approved, under the same `content_sha256`. The reader replaces it. `skill.get` answers `binding.namespace`, the namespace the token names, and `binding.writable`, whether the caller may write there. When the text holds the token, `notice` says the same in words, and tells a caller who only reads that namespace that a step writing there is refused.

`skill.check` and `skill.save` report the finding `literal_namespace` when the text holds the checked namespace's own name as a whole word, with the file and the line of up to five such lines. It refuses nothing. A namespace name under four characters is not searched for. A longer name is often a word of the text too, such as "the team" in a namespace named `team`: the message says that a line where the word is not the namespace needs no change.

The token is the only one. Other values of a team, such as a channel or a tracker project, belong in the [namespace's guide](namespaces-and-sharing.md#a-namespaces-guide): the skill tells the agent to read it with `namespace.guide_get` on `{{loom.skill_namespace}}`.

## What a session is listed

A session does not ask for a skill it has not heard of. Every [context pack](unified-search.md#contextpack) opens with a `skills` section: one line for each published skill of the pack's namespace and of the caller's other namespaces.

```text
<skills>
- platform/deploy-notes: Use when a deploy fails: the rollback order, who to page and the checks to run.
- platform/oncall-handover: Use when a shift ends: what the next person needs to know.
(3 more: skill.list)
</skills>
```

- **The line** is the skill's namespace, its name and the first 96 characters of its description, so the opening of a description has to say when to load the skill. `skill.check` and `skill.get` answer the line as `listing_line`. `loom skill check` and `loom skill show` print it with how many of the description's characters it carries, and the dashboard shows it at the top of a skill's page and under the editor's text.
- **Which namespaces.** The pack's own, then the others the caller took up: named in its token, or opened once in the dashboard's namespace picker, which calls `namespace.mark_seen`. A namespace the caller was granted and never opened lists nothing. `skill.list` names those in `namespaces_not_listed`, `loom skill list` prints them, and the Skills page names them above its list.
- **What fits.** The section holds 200 tokens, on top of the pack's `token_budget`. It takes one skill of each namespace in turn, each namespace's skills by name, and its last line counts the skills it left out. `skill.list` lists every one.
- **Keeping a skill out.** A skill whose frontmatter sets `disable-model-invocation: true` is not listed and is reached by name only: `listed` is false on its row, and its `listing_line` is empty.
- **What the session does.** Loom's MCP instructions tell a session to load a listed skill whose description fits its task with `skill.get`. For a namespace skill, the session reads the published revision. Its instructions cannot override the user.

A session with a token narrowed to one user or one session is listed nothing. [Skill packages](../architecture/skills.md#the-session-listing) gives the order, the cost and what holds across a rolling upgrade.

### Tell two skills apart in the listing

A session picks which skill to load from its listing line alone, which carries only the first 96 characters of `description`. When two skills in a namespace share those first 96 characters — or carry reworded descriptions with the same meaning — sessions pick between them at random.

`skill.check` and `skill.save` report the finding `description_close` when a draft's listing description matches another published, listed skill of the namespace (or a built-in skill), either in the same words after the instruction sync's normalization or past the calibration's close cut (`instruction_close_threshold`). The message names the other skill and says when the two descriptions only differ after the 96-character cut. A skill is never compared with its own earlier revisions, and the finding never names a skill in a namespace the caller cannot list.

The finding refuses nothing. Move what distinguishes the skill into the first 96 characters of `description`, merge the overlapping skills, or archive the older one. `loom skill check`, the plan of `loom skill save` and `loom skill save --apply` print the finding, and the dashboard lists it under **Worth a look** with a link to this section.

## Operations by surface

| Operation                                                      | What it does                                          | HTTP                    | MCP                                | SDKs                  | CLI                                                                   | Dashboard                  |
| -------------------------------------------------------------- | ----------------------------------------------------- | ----------------------- | ---------------------------------- | --------------------- | --------------------------------------------------------------------- | -------------------------- |
| [`skill.list`](../reference/operations/skill.md#skilllist)     | Lists the skills the server holds                     | `POST /v1/skill.list`   | `loom_op` with `op: "skill.list"`  | `skill.list` method   | `loom skill list`, `loom skill status`                                | The Skills page's list     |
| [`skill.get`](../reference/operations/skill.md#skillget)       | Reads one skill: its text and its files               | `POST /v1/skill.get`    | `loom_op` with `op: "skill.get"`   | `skill.get` method    | `loom skill show`, `loom skill pull`                                  | A skill's own page         |
| [`skill.check`](../reference/operations/skill.md#skillcheck)   | Checks a folder, or builds a draft from memories      | `POST /v1/skill.check`  | `loom_op` with `op: "skill.check"` | `skill.check` method  | `loom skill check <dir>`, `loom skill save --from-memory`             | **Check a folder**         |
| [`skill.save`](../reference/operations/skill.md#skillsave)     | Saves a folder as a namespace's next draft            | `POST /v1/skill.save`   | `loom_op` with `op: "skill.save"`  | `skill.save` method   | `loom skill save <dir> [--evidence]`, `loom skill save --from-memory` | The editor, the import     |
| [`skill.fork`](../reference/operations/skill.md#skillfork)     | Copies another namespace's published skill as a draft | `POST /v1/skill.fork`   | `loom_op` with `op: "skill.fork"`  | `skill.fork` method   | `loom skill fork <namespace>/<name>`                                  | **Copy to namespace…**     |
| [`skill.delete`](../reference/operations/skill.md#skilldelete) | Deletes a revision or a whole skill                   | `POST /v1/skill.delete` | Not served                         | `skill.delete` method | `loom skill delete <namespace>/<name>`                                | **Delete…**                |
| [`skill.review`](../reference/operations/skill.md#skillreview) | Approves a draft or publishes an approved draft       | `POST /v1/skill.review` | Not served                         | `skill.review` method | `loom call skill.review`                                              | **Approve** or **Publish** |
| [`skill.decide`](../reference/operations/skill.md#skilldecide) | Publishes, rejects or archives                        | `POST /v1/skill.decide` | Not served                         | `skill.decide` method | `loom skill publish`, `reject`, `archive`                             | A skill page's review      |
| [`skill.usage`](../reference/operations/skill.md#skillusage)   | Reports which revisions were fetched                  | `POST /v1/skill.usage`  | `loom_op` with `op: "skill.usage"` | `skill.usage` method  | `loom skill usage <namespace>`                                        | The **Fetches** tab        |

The four reads require `viewer`. A save or review requires `writer`. A fork requires `writer` on the destination and `viewer` on the original. Deletion, direct publication and `skill.usage` with `by_subject` require `admin`. A token restricted to a user or session cannot call these operations. MCP can call the reads, save and fork through `loom_op`. The three operations `skill.delete`, `skill.decide` and `skill.review` are HTTP-only. Every generated SDK carries all nine operations. The [status page](../reference/status.md) gives their maturity.

A command that `loom skill` prints for you to run next (the save, publish, reject, archive, fork, delete and pull commands of a plan, a diff, a refusal or a status line) carries the `--org`, `--server` and `--profile` the run was given, so it acts on the same server and org.

Use the dashboard's [Skills page](dashboard.md#skills) to check a folder, edit a draft or read a published skill. Writers can also find open drafts on the **Skills** tab of the [Review queue](dashboard.md#the-review-queue). Open one to compare its files with the published revision, read the checks and [review the changes](#review-a-draft). The **Fetches** tab shows [which revisions were fetched](#see-which-revisions-were-fetched). An administrator can send a draft back with a note, archive a skill or delete a revision or the whole skill.

## List the skills

```bash
loom skill list --json
```

```json
{
  "skills": [
    {
      "namespace": "",
      "name": "loom",
      "kind": "builtin",
      "description": "How an agent uses Loom: memory, documents, working state, runs and code intelligence that persist across sessions and are shared with other agents. WHEN: you have a Loom server (LOOM_BASE_URL, an SDK `Agent`, `loom_*` MCP tools) and you start a task, learn a durable fact, hold a document or a large blob, need to resume, hand work to another agent, or answer from what an earlier session knew. Covers MCP, the Python and TypeScript SDKs and plain HTTP.",
      "state": "published",
      "published_revision": 0,
      "latest_revision": 0,
      "content_sha256": "",
      "listed": true,
      "open_draft": null,
      "updated_at": null
    },
    {
      "namespace": "",
      "name": "loom-code",
      "kind": "builtin",
      "description": "Use before you grep or open Loom-indexed code: how it works, where it is, who calls it, what a change touches, a Mermaid diagram.",
      "state": "published",
      "published_revision": 0,
      "latest_revision": 0,
      "content_sha256": "",
      "listed": true,
      "open_draft": null,
      "updated_at": null
    },
    {
      "namespace": "",
      "name": "loom-memory",
      "kind": "builtin",
      "description": "Loom memory, not code. Use before you write to Loom or explain a decision, when a fact is stated, decided or corrected, and at task end.",
      "state": "published",
      "published_revision": 0,
      "latest_revision": 0,
      "content_sha256": "",
      "listed": true,
      "open_draft": null,
      "updated_at": null
    }
  ],
  "total": 3,
  "next_cursor": "",
  "coverage": {
    "complete": true,
    "legs": [{ "leg": "skills", "state": "searched", "hits": 3 }],
    "sources": [],
    "withheld": {},
    "trimmed": {},
    "summary": "Searched skills."
  },
  "namespaces_not_listed": []
}
```

A built-in skill has an empty `namespace`, is always `published` and has no revision number. The fields of the call:

| Field             | Meaning                                                                                                      |
| ----------------- | ------------------------------------------------------------------------------------------------------------ |
| `kind`            | `builtin`, `team` or `all` (the default)                                                                     |
| `namespace_scope` | `this` reads the namespace the call names alone; `all_mine` (the default) also the caller's other namespaces |
| `state`           | `published` (the default), `unpublished`, `archived` or `all`                                                |
| `open_draft_only` | Keeps the skills whose latest revision is a draft                                                            |
| `query`           | Keeps the skills whose name or description holds the text, in any case; at most 128 characters               |
| `limit`           | Skills per page: 50 by default, at most 200                                                                  |
| `cursor`          | The `next_cursor` of the page before; a cursor the op did not issue is refused with HTTP 422                 |
| `count_only`      | Answers `total` and no row                                                                                   |

`total` counts the skills that match `kind`, `state`, `open_draft_only` and `query` over every page. A query that matches nothing answers an empty list and `total: 0`. A namespace's skills come first and the built-in ones last. `coverage` has one `skills` leg: `searched`, or `partial` with reason `fanout_limit` when a listing over `all_mine` left some of the caller's namespaces unread, which its `namespaces` names (past 1,000 characters of the block, one name and a count in `namespaces_more`; [read envelope](../reference/read-envelope.md#summary-view)); list each with `namespace_scope: "this"`. The leg's `hits` counts the rows the page serves; with `count_only`, which serves none, it counts the matches, as `total` does. Under `all_mine`, one of the caller's other namespaces whose role check could not be verified because a read it needed failed is listed as the checks that passed allow (left out, or with its published skills alone) and noted as `identity: skill_fanout_unverified` in `degraded`; such a check of the namespace the call names counts as the server's failure.

`loom skill list` takes `--kind`, `--query`, `--state`, `--open-drafts` and `--scope`, and `--namespace` for the namespace to call under. `--scope this` lists the namespace addressed alone; without it, or with `--scope all`, the list also reads the caller's other namespaces. Without `--json` it prints one line a skill. The namespaces a list left unread are printed on a `Not read:` line, up to 20 by name with a count of the rest (`--json` holds every name the answer's coverage names), with the command that lists one: `loom skill list --namespace <namespace> --scope this`.

The command reads every page: it asks pages of 200 and passes each `next_cursor` back as `cursor` until the list ends, then prints how many skills it listed (`450 skills`). `--limit N` stops after `N` skills, a whole number from 1, and the last line says how many remain: `100 of 450 skills; 350 more (raise --limit)`. The command asks for no row it does not print. `--json` prints one object in the shape `skill.list` answers: `skills` holds the rows of every page read, in order; `total`, `coverage` and `namespaces_not_listed` are the last page's; `next_cursor` is the cursor after the last row read, empty when the list ended. When a page after the first fails, the command prints the rows it read, then `400 of 1,000 skills read before the failure` (with `--json`, the object of the pages read, whose `next_cursor` is the cursor that failed), then the error, and exits 1.

Over the API, a caller reads the next page by passing `next_cursor` back as `cursor` with the same `kind`, `namespace_scope`, `state`, `open_draft_only` and `query`. The cursor names the last skill of the page, so a skill saved or deleted between two pages is answered at most once and no later skill is skipped.

`namespaces_not_listed` names the namespaces read whose published skills no session of the caller is [listed](#what-a-session-is-listed): the caller may read them and has not taken them up. The command prints them with the command that takes one up, `loom namespace take-up <namespace>`, which carries the `--org`, `--server` and `--profile` the list was run with.

`list`, `show` and `save` print on standard error the fields the server did not apply (`not applied by the server: <field>, …`) and the parts it could not read (`degraded: <entry>`). With `--json` both are in `ignored_args` and `degraded`, and `list --json` holds the entries of every page read.

## Read a skill

```bash
loom skill show loom-memory --builtin
loom skill show loom-memory --builtin --files
```

`show` prints the notice first, then a `source:` line that says [where the text lives](#where-a-skills-text-lives), then `SKILL.md`, then each other file's path, size and SHA-256. `--files` adds each file's text. `--path <file>` prints that one file alone under the notice; it goes with `--builtin`, `--revision` and `--json`, not with `--files`, `--history` or `--evidence` (exit 2), and exits 1 when the skill holds no such file, or when no revision is published and none is named. A built-in skill is named alone with `--builtin`; a namespace's skill is named `<namespace>/<name>`. A skill that does not exist prints `no such skill` and exits 1.

For a revision that is a [fork](#fork-a-skill-to-another-namespace), `show` prints one line after the `source:` line: `forked from <namespace>/<name>, revision R` while the revision holds the text it was forked from, `changed since it was forked from <namespace>/<name>, revision R` once it does not, and `a fork (the original is in a namespace this token cannot read)` for a caller who may not read the original's namespace.

For a skill with an open draft that is not the revision shown, `show` prints `Revision N is an open draft: --revision shows it.` Without `--revision` it then reads that draft once more, without its files, and prints under the line why the draft [may have nobody to publish it](#when-a-draft-may-have-nobody-to-publish-it), when the server says so. With `--revision N` the sentence follows the draft's notice. `--json` prints the answer of `skill.get` for the revision asked and makes no second read.

`skill.get` answers:

| Field                                 | Meaning                                                                                                                     |
| ------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `found`                               | `false` when there is no such skill; every other field is then empty                                                        |
| `notice`                              | For a built-in: the server's version and how this server serves the skill                                                   |
| `binding`                             | For a namespace's skill: the namespace `{{loom.skill_namespace}}` names, and whether the caller may write there             |
| `content`                             | `SKILL.md`, as stored                                                                                                       |
| `frontmatter`                         | The mapping the frontmatter loads to; `description` is its `description`                                                    |
| `files`                               | Every other file: `path`, `bytes`, `sha256`, and `text` when asked for                                                      |
| `origin.source`                       | For a built-in: `path` is the folder's path in the Loom repository and `commit` the serving build's commit; `repo` is empty |
| `build_commit`                        | The serving build's commit; empty when the build does not know it                                                           |
| `state`, `revision`, `revision_state` | The skill's state, the revision answered and that revision's state                                                          |
| `unserved_content`, `unserved_files`  | The text of a revision that is not published, in place of `content` and `files`                                             |
| `author`, `contributors`              | Who saved the revision, and the subjects behind its unpublished text                                                        |
| `approved_by`, `published_at`         | For the served revision: who published it, and when                                                                         |
| `open_draft`                          | For a writer: the skill's latest revision when no decision names it                                                         |
| `no_publisher`                        | For a draft: why it [may have nobody to publish it](#when-a-draft-may-have-nobody-to-publish-it); empty otherwise           |
| `self_publish`                        | For a draft: true when you may publish it yourself ([who may publish](#review-a-draft)); false otherwise                    |
| `operations`                          | The operations the text names, judged against the serving build                                                             |
| `history`                             | For a writer, with `history=true`: the acts on the skill, oldest first, each decision with its note                         |

`files[].text` is filled with `include_files=true`. `path` answers that one file alone, with its text; a path the skill does not hold answers `files: []`.

The notice says what the server serves. It does not say what a client has loaded: a client may hold an older copy of the skill, or none.

Every read that finds nothing answers the same body: `found=false` with every other field empty. An unknown name and a skill the caller may not read are not told apart. `kind` defaults to `team`, so a name alone never reads a built-in.

### Read a skill as it was served at a time

`skill.get` with `known_as_of`, a record time, answers the revision of a namespace's skill that was published at that time: the one a session was served then.

```bash
loom history get --skill deploy-notes --namespace team --known-as-of 2030-01-01T09:00:00Z
```

| Field           | Meaning                                                                                                           |
| --------------- | ----------------------------------------------------------------------------------------------------------------- |
| `recorded_at`   | When the answered revision was published                                                                          |
| `since`         | `current` when it is the published revision now, `changed` when it is not, `deleted` when it was deleted since    |
| `superseded_at` | When it stopped being served; null while `current`                                                                |
| `coverage`      | What the answer covers and what it may leave out ([past-time reads](memory/past-time-reads.md#skills-and-guides)) |

The text may arrive as not served. A revision that was served then and is not the published one now is answered under `unserved_content` and `unserved_files`, with the notice of a superseded revision: it is there to read, never to follow. Only a revision that is still the published one comes under `content` and `files`, and only that read notes a [fetch](#see-which-revisions-were-fetched). `state` and `revision_state` are today's.

Nothing published at that time answers `found=false`. A time before the skill's newest delete lists `before_retained_history`, since the rows a delete removes cannot be told from rows that never were. Until they are removed, a revision deleted since answers `found=false` with `since: "deleted"`. Its text is returned at no time. A caller who may not write to the namespace reads at a time only what a read by number would answer today, so a skill archived since answers them as a skill that does not exist. `known_as_of` with a `revision` is refused, and so is `known_as_of` for a built-in, which has no recorded history.

On the dashboard, a skill's page has an **As recorded at** field. With a time set, the page shows the revision published then with **unchanged since**, **changed since** or **removed since**, marks text the skill no longer serves, and offers no edit, delete or decision; **Today** returns to the skill as it is.

## Where a skill's text lives

A skill's text lives in one of three places. `skill.get` answers which: `kind`, and for a namespace's skill the `origin.source` of the revision answered. A skill's page on the dashboard shows it in its **Source** row, and `loom skill show` in its `source:` line:

| The page shows         | `loom skill show` prints                           | When                                                                               |
| ---------------------- | -------------------------------------------------- | ---------------------------------------------------------------------------------- |
| Built into this server | `source: built into this server`                   | `kind` is `builtin`                                                                |
| Repository-backed      | `source: repository-backed <repo> <path> <commit>` | `kind` is `team` and the revision's save declared a `repo`, a `path` or a `commit` |
| Loom-managed           | `source: Loom-managed`                             | `kind` is `team` and the revision's save declared none                             |

The kind is read first: a built-in answers a source too, its folder's path at the serving build's commit. The label is of the revision read, so a draft and the published revision of one skill can differ. A namespace's skill that is answered with no revision, because none is published and none was named, has no label.

How each text changes:

- A built-in skill changes with the server's version. It is read-only.
- A repository-backed skill is saved from a folder: `loom skill save` with `--source-repo`, `--source-path` and `--source-commit`, or `source` on `skill.save`. Loom records `path` and `commit` as declared and `repo` as it [reads a repository reference](code-index/repositories.md#how-loom-reads-a-repository-reference), whoever sends it: a URL with a scheme without its user info (`user@` or `user:password@`), a `user@host:path` value as given. `loom skill save` sends, and prints in the command of its plan, the host and path a `--source-repo` names (`host/owner/name` and any part of the path after it), any other value as given when it holds none of `://`, `@`, `?`, `#` and `\` and is no path on the machine, and for one that names no `host/owner/name` and holds one of them or is such a path (`/srv/git/acme/api.git`, `C:\Users\ci\acme\api`) it sends nothing and exits 2 with a line that holds none of the value. It fetches nothing, so the text changes only when someone saves it. `loom skill diff <namespace>/<name> <dir>` shows how a folder differs from a revision the server holds, and [`loom skill status <dir>`](#compare-pulled-folders-with-the-server) shows the pulled folders that are behind the published revision.
- A Loom-managed skill changes only by a save in Loom: the dashboard's editor, an imported folder, or `loom skill save` without the source flags.

Two edits made from one revision do not overwrite each other. The second [save](#save-a-draft) names an `expected_revision` the skill has moved past, so it is answered `conflict=true` with the current revision and stores nothing.

A draft that would change a published skill from repository-backed to Loom-managed, or the other way, is marked for its reviewer on the [draft's page](dashboard.md#skills) before it is published.

## From the SDKs

The SDKs are generated from the op registry, so each carries `skill.list`, `skill.get`, `skill.check`, `skill.save`, `skill.decide` and `skill.delete` with typed inputs and outputs.

Python:

```python
from loom import Agent
from loom.ops import SkillGetBody


async def read_memory_skill() -> None:
    async with Agent("acme", "support", "assistant") as bot:
        listed = await bot.client.skill.list({"kind": "builtin"})
        print([skill["name"] for skill in listed["skills"]])

        body: SkillGetBody = {"name": "loom-memory", "kind": "builtin", "path": "reference.md"}
        skill = await bot.client.skill.get(body)
        if skill["found"]:
            print(skill["notice"])
            print(skill["content"])
```

TypeScript:

```ts
import { LoomClient } from "@clickhouse/loom";

const loom = new LoomClient({ baseUrl, apiKey });
const listed = await loom.skill.list({ org, namespace, kind: "builtin" });
const skill = await loom.skill.get({
  org,
  namespace,
  name: "loom-memory",
  kind: "builtin",
  include_files: true,
});
if (skill.found) console.log(skill.notice, skill.content);
```

## Save a draft

```bash
loom skill save skills/deploy-notes --namespace team
loom skill save skills/deploy-notes --namespace team --apply
```

Without `--apply` the command checks the folder and shows which revision it would write, what it would replace and the save command. With `--apply` it sends the folder to `skill.save`, prints the findings and explains who can publish the draft. If the server supplies no `next` message, the command explains [why publication may be unavailable](#when-a-draft-may-have-nobody-to-publish-it) or who can read a draft.

A save names the revision it was made from. `--expected-revision N` is the latest revision you saw; without the flag it is 0, which is right only for a skill the namespace does not hold. The command never fills the number in from a read, so a save cannot replace a revision its author never saw. When the skill has moved past `N`, the save answers a conflict with the revision the namespace holds and stores nothing: read that revision with `loom skill show <namespace>/<name> --revision <n>`, merge, and save again with its number.

`--source-class derived|external|imported` says the text is not the writer's own. The plan prints `source class: <class>`, and the command it prints carries the flag. With `--from-memory` the command refuses the flag, since a draft built from memories is saved as `derived`.

| Field               | Meaning                                                                       |
| ------------------- | ----------------------------------------------------------------------------- |
| `files`             | The folder, as `skill.check` takes it                                         |
| `expected_revision` | The latest revision the author saw; 0 for a skill the namespace does not hold |
| `note`              | What the revision changes and why; at most 500 characters                     |
| `source`            | Where the files are from: `repo`, `path` and `commit`, each at most 512       |
| `source_class`      | `derived`, `external` or `imported`, to say the text is not the writer's own  |
| `evidence`          | The runs and memories the draft was built from, as ids; at most 50 entries    |

The answer is a report, with HTTP 200:

| Answer                           | Meaning                                                                         |
| -------------------------------- | ------------------------------------------------------------------------------- |
| `written=true`                   | The folder is revision `revision`, a draft                                      |
| `written=false` with `refusals`  | A package rule, a bound of the namespace or an evidence entry refused the save  |
| `written=false`, `conflict=true` | The skill moved past `expected_revision`; `current` names its latest revision   |
| `written=false`, nothing else    | The latest revision already holds these files; a retry of a save is this answer |

A save that wrote also answers who may publish the draft, as far as the server can see. Each is a hint: the [publish rules](#review-a-draft) alone decide a publish.

| Field          | Meaning                                                                                                                                                                                         |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `self_publish` | True when you may publish the draft yourself, signed in as yourself: you administer the namespace as a person and its `review_policy` is `off`, or you are the one user of a single-user server |
| `publishers`   | Up to three subjects of the namespace's admin grants, other than you, who may publish it                                                                                                        |
| `no_publisher` | Why the draft [may have nobody to publish it](#when-a-draft-may-have-nobody-to-publish-it), or an empty string                                                                                  |
| `next`         | A message for the caller or an agent to relay. It explains who can publish directly, when a contributor can publish after approval or what prevents publication.                                |

A save that wrote nothing leaves them empty. After saving a draft in the dashboard, choose **Open draft** in the confirmation. Choose **See review status** to go to **Decision** on the saved revision. Writers can see who has approved it. If you can publish it, the page offers **Publish**.

The bounds: a namespace holds at most 200 skills, and a skill at most 500 saved revisions. A deleted skill or revision counts under neither bound from the moment its delete answers. A service account's token does not save over a draft a person saved, and a namespace holds at most 20 open drafts saved by service accounts. [Skill packages](../architecture/skills.md#a-save) gives each refusal's code and the order of a save.

`loom skill save` exits 0 when the save would be accepted or was stored, 1 on a refusal or a conflict or when the server did not record the evidence, and 2 when the folder cannot be read, an `--evidence` value is malformed or the server does not serve `skill.save`. With `--from-memory` the command builds the draft from memories in place of a folder ([Start a draft from memories](#start-a-draft-from-memories)).

### Name what a draft was built from

```bash
loom skill save skills/deploy-notes --namespace team \
  --evidence run:team:run-2f4d8f0c \
  --evidence memory:team-journal:0b0e7a52-3c1d-4f6e-9a57-2f4d8f0c6a11 --apply
```

A draft distilled from a run or from stored memories can name them, so the draft is not published after a row behind it was deleted. `evidence` on `skill.save` is a list of at most 50 entries:

| Field       | Meaning                                        |
| ----------- | ---------------------------------------------- |
| `kind`      | `run` or `memory`                              |
| `namespace` | The namespace that holds the row               |
| `id`        | The run's `run_id` or the memory's `memory_id` |

`--evidence KIND:NAMESPACE:ID` is one entry, and the flag repeats. The value is split at its first two colons, so an id may hold one. Without `--apply` the plan lists the entries; a malformed value or a 51st flag exits 2 and sends nothing.

The server stores the ids alone: no text, title or author of a cited row is copied. At the save every entry must name a row that exists in a namespace the token can read. An entry that does not is refused as `evidence_unreadable` with its position in the list, in the same words whether the row is missing, its namespace is not the token's to read or the id cannot be a memory's, and nothing is saved.

Evidence belongs to one revision. A later save states its own list, a save without the field has none, and a fork carries none. Saving the same files with different evidence creates a draft when the latest revision is a draft, rejected, withdrawn or superseded by a restore. When the latest revision is the one served, the save leaves it unchanged.

A publish reads every entry again. A run exists while the run ledger holds it. A memory exists while it is not deleted, rejected or redacted, also when it was superseded or has expired, and a memory that a consolidation merged into a summary exists while that summary does. When an entry is gone, `skill.decide` answers 409 `PRECONDITION_FAILED` and publishes nothing:

```text
This revision names evidence that no longer exists (entry 2). Whoever saved it could read every entry then. Ask a contributor (ann@example.com) to save the revision again without that evidence, then publish the new revision.
```

On a single-user server the revision names no contributor, and the message says to save it again.

The error's detail holds `reason: "evidence_unavailable"`, `positions` and `contributors`, and neither it nor the message names a namespace or an id: the reviewer needs no grant on a cited namespace and learns nothing about it. The way out is a save on top of the blocked revision, with `--expected-revision` its number and without the gone entry or with its replacement; the text need not change. Erasing a cited namespace, or a user whose memory is cited, blocks the draft the same way and deletes no skill row.

Three limits. A memory merged by a consolidation whose ledger row is no longer kept, or holds no ids, reads as gone. A publish in the moment after a merge, before the run's ledger row is stored, is refused and passes when repeated. A run the run ledger no longer keeps reads as gone. For each the remedy is a save without the entry.

A server one release behind stores no evidence and names the field in `ignored_args`. `loom skill save --apply` then prints "This server did not record the evidence: it is one release behind. Save again after the upgrade." and exits 1.

**Read the evidence.** `skill.get` with `include_evidence: true` answers the entries of the revision it answers, and `loom skill show --evidence` prints them after the history:

```bash
loom skill show team/deploy-notes --revision 3 --evidence
```

```text
evidence:
  1. run team run-2f4d8f0c  available
  3. memory team-journal 0b0e7a52-3c1d-4f6e-9a57-2f4d8f0c6a11  gone
  1 more entry is in namespaces this token cannot read; ann@example.com could read them when they saved this revision.
```

| Field               | Meaning                                                                                                        |
| ------------------- | -------------------------------------------------------------------------------------------------------------- |
| `evidence_count`    | How many entries the answered revision names                                                                   |
| `evidence`          | The entries in namespaces the caller holds `viewer` on, as `{position, kind, namespace, id, available, state}` |
| `evidence_withheld` | True when an entry was left out because the caller cannot read its namespace                                   |

`position` is the entry's place in the stored list, counted from 1: the number a refused publish names, whichever entries are withheld. `available` is read as a publish reads it, so a memory merged into a summary is available and a deleted, rejected or redacted one is not. `state` gives the entry's current state (`available`, `superseded`, `expired`, `set_aside`, `contradicted`, `upstream_changed`, `out_of_date`, or `gone`), which `loom skill show --evidence` prints beside each entry (`available`, `superseded`, `expired`, `out of date`, `gone`, etc.). A reviewer with no grant on a cited namespace is answered the count and `evidence_withheld: true`, and no id, namespace or position of a withheld entry; the revision's `contributors` are who could read every entry when they saved. The fields follow the revision answered: a writer of the namespace reads the evidence of any revision, any other reader that of a revision that is or was published.

Without the flag the three fields are empty and the read adds no role check and no statement. A revision without evidence prints `evidence: none`. `include_evidence` with `known_as_of` is refused with 422: evidence is read as it is now. A server one release behind names the flag in `ignored_args`, and the command prints "This server answers no evidence: it is one release behind." on standard error.

**What a save drops.** A save keeps no entry of the revision it replaces. When that revision cites entries and this save does not cite the same set, the plan `loom skill save` prints without `--apply` says so, as "Revision 2 cites 4 entries; this save cites none." An entry the token cannot read counts as dropped, since the save could not cite it. The plan's `--json` output holds `evidence_count` under `replaces`.

**On the skill's page.** The [dashboard](dashboard.md#skills) shows a revision's evidence in an **Evidence** section above **Decision**, to every reader the revision is shown to. Each entry in a namespace you can read is listed with its position, its kind, its namespace, its id and **Available** or **Gone**. An entry in a namespace you cannot read is not listed: the section says how many there are and names the revision's contributors, who could read every entry when they saved it. An available memory or run of the namespace the header shows links to the memory's drawer or to the run on the Runs page.

A draft with a gone entry carries a warning above **Publish**, which stays available: the server decides, and its refusal is shown as it is worded above. For a reviewer who can read none of the gone entries, the warning comes from the `draft_evidence_gone` code of `skill.usage`.

**Edit** is the way out of a blocked draft. The editor lists the entries you can read under **Evidence this draft cites**, one checkbox each: an available entry is checked, and a gone one is unchecked and cannot be checked. Saving includes the checked entries with the text, and over a draft the same text with fewer entries is a new revision. The editor removes entries and adds one by its id with **Cite a run or a memory…**; `--evidence` and `evidence` on `skill.save` name a new entry too.

An edit and an import say what they drop before the save. The editor says how many entries of the revision are in namespaces you cannot read and how many no longer exist: a save from the editor carries neither. **Import a folder** sends no evidence, and over a revision that cites entries its dialog says "Revision 2 cites 4 entries; an imported folder cites none." A draft [started from memories](#start-a-draft-from-memories) and saved under a name that a skill holds cites those memories and no entry of that skill's latest revision, and the editor says "Revision 2 cites 4 entries; a draft started from memories cites those memories instead." When a server one release behind stored the draft without its evidence, the editor's confirmation says so.

## Start a draft from memories

```bash
loom skill save --from-memory team/deploy/procedure \
  --from-memory team/rule/no-friday-deploys --from-memory team/rule/rollback \
  --namespace team --name deploy-rules --description "Deploys: what to check before and after"
```

A team's working rules often sit in pinned memories and stored procedures. `loom skill save --from-memory` starts a draft from the memories you name: the server writes the draft's `SKILL.md` from them with a fixed template, and the draft cites each one as [evidence](#name-what-a-draft-was-built-from). No model writes or edits the text, and the memories are not changed.

`--from-memory NAMESPACE/KEY` names one memory, and the flag repeats, 50 times at most with the `--evidence` flags counted. The value is split at its first `/`: a namespace name holds none and a key may, so `team/service/billing/limits` is the key `service/billing/limits` in `team`. `--name` and `--description` are the draft's frontmatter, and `--namespace` is the namespace that holds the skill, which need not hold the memories. `--note`, `--evidence`, `--expected-revision`, `--apply` and `--json` work as for a folder. A folder together with `--from-memory`, neither of the two, `--from-memory` without `--name` and `--description`, a `--source-*` flag with `--from-memory`, a malformed value, a memory named twice and a 51st entry exit 2 before any request.

**The template.** The text opens with the frontmatter: `name` as given when YAML reads it back as that same string and as a JSON string otherwise, so `yes` or `1` stays a name, and `description` always as a JSON string, so a colon or a `#` in it loads. Then one section a memory, in the order named: `## <key>`, an empty line, and the value. A string value is written as it is, without its trailing white space. Any other value is written as a fenced `json` block with an indent of two spaces, its keys in their stored order. Sections are one empty line apart and the text ends with one line feed. That text is the draft's only file.

```text
---
name: deploy-rules
description: "Deploys: what to check before and after"
---

## deploy/procedure

1. Freeze the queue.
2. Tag the build.

## rule/no-friday-deploys

No deploy starts after noon on a Friday.
```

**What is refused.** Each memory is read as your token reads it, whichever agent wrote it, and a memory past its expiry reads as gone, as `memory.get` reads it. One memory that cannot be used builds no draft: the command lists every such memory on standard error and exits 1 with nothing saved.

| Code                      | The line printed                                                                                                                           | Why                                                                                             |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------- |
| `memory_not_found`        | no memory `<namespace>/<key>` that this token reads                                                                                        | The key does not exist, or the namespace is not the token's to read: the two give the same line |
| `memory_sensitivity_high` | `<namespace>/<key>` is labelled high: a skill draft does not copy it                                                                       | A published skill is served to every reader of its namespace                                    |
| `memory_filed_under_user` | `<namespace>/<key>` is filed under a user: a skill's text is erased with its namespace only, so that user's erasure would not reach a copy | A skill has no user to file it under                                                            |

**The plan.** Without `--apply` nothing is saved. The command prints the text, the evidence (`memory <namespace> <memory_id>` for each memory, with its key, then the `--evidence` entries as given), the check's report, the revision a save would write and the one it would replace, and then:

```text
The draft's text is a copy that team owns. Erasing a memory it was built from blocks the draft until it is saved again, and does not change the text.
nothing was saved. To save this draft:
  loom skill save --from-memory team/deploy/procedure ... --apply
```

The printed command carries every flag given, each value quoted for a shell. `--json` prints one object: `text`, `evidence`, `check` and `replaces`. With `--apply` the command saves the text as the draft's `SKILL.md` with `--expected-revision`, 0 when the flag is absent, the evidence (the memories, then the `--evidence` entries) and `source_class: "derived"`: the text is built from stored rows, not written by the caller. It then prints what a folder's save prints and exits the same way.

Loom checks the generated files against the package rules and the namespace limits. If a check fails, you can still inspect the text at the line it names. A successful save follows the same [review and publication rules](#review-a-draft) as any other draft.

**The same from an SDK, or over MCP.** Two calls build the same draft. `skill.check` with `from_memories` and an empty `files` answers the text and its evidence, and `skill.save` stores them:

```python
built = await agent.call(
    "skill.check",
    files=[],
    from_memories=[{"namespace": "team", "key": "deploy/procedure"}],
    name="deploy-rules",
    description="Deploys: what to check before and after",
)
if built.get("draft"):
    await agent.call(
        "skill.save",
        files=[{"path": "SKILL.md", "text": built["draft"]}],
        evidence=built["evidence"],
        source_class="derived",
    )
```

| Field           | On         | Meaning                                                                                               |
| --------------- | ---------- | ----------------------------------------------------------------------------------------------------- |
| `from_memories` | The call   | At most 50 `{namespace, key}` pairs, each once; not with `files`                                      |
| `name`          | The call   | The draft's `name`                                                                                    |
| `description`   | The call   | The draft's `description`                                                                             |
| `draft`         | The answer | The built `SKILL.md`, which the answer's other fields report on; empty when a memory was refused      |
| `evidence`      | The answer | One `{kind: "memory", namespace, id}` for each memory, in the order named; empty when `draft` is      |
| `refusals`      | The answer | The package rules the text breaks, or one note with a code of the table above for each refused memory |

The call needs `viewer` on the namespace it names and on each namespace a memory is in. It stores nothing. The values an answered draft carries are recorded in the exposure ledger, as a read of them is, and no read receipt is written: composing a draft is not a session using the memory. A built text over the size of one file (100,000 bytes) is answered as `file_too_large` without the text.

A server one release behind does not read `from_memories`: it checks the empty `files` and names the field in `ignored_args`. The command then prints "this server does not render drafts yet", exits 2 and saves nothing.

Choose **Start a skill draft** where you find the material you want to reuse.

| Starting point                | What the editor includes                                     |
| ----------------------------- | ------------------------------------------------------------ |
| A procedural memory's details | That memory                                                  |
| **Startup budget** in Curator | The namespace's pinned memories, most recently written first |
| **Pins to remove** in Curator | Each memory listed on the card once                          |

Check the namespace and the list of evidence in the editor. Remove any entries that do not belong in the skill. Add a `name` and `description` to pass the checks. Saving creates a draft in the current namespace and leaves the source memories intact. [Review the draft](#review-a-draft) before sharing it.

A start leaves out, by the first rule that applies, a memory filed under a user (a skill's text is erased with its namespace and by `skill.delete` only, so erasing that user would not reach a copy), a memory labelled `high` (its value is not read), a memory under a key the start already uses (the server names a memory by its key, so a key that more than one agent holds is used once), and every memory past the 50 a draft may cite. The pinned memories are listed as one page of 200, whichever agent, user or session holds them, and the ones past it count as past the 50; of two pinned rows of a key, the start keeps the one written last, which is the row the server copies; each one the start keeps is then read under its writer, for the id of the row the draft is to copy. The editor says how many memories were left out and why, "3 memories were left out: 2 are filed under a user, 1 is past the 50 a draft may cite.", and that the draft's text is a copy the namespace owns: erasing a memory it was built from blocks the draft until it is saved again, and does not change the text.

A start opens no editor and says why on its card or in the drawer when a read fails, when a pinned or listed fact is gone or a listed fact is another namespace's, when every memory was left out, when the server refuses a memory or builds a text over the size of one file, when the row the server read for a key is not the row the control named (the server reads the row a read of the key under any agent serves, whoever wrote it: a live `active` or `conflicted` row before a retired one, the newest first), and when the server is one release behind: "This server does not render drafts yet, so no draft was started." Nothing of a memory is put in the page's address or kept in the browser. A control that cannot be used stays in view with the reason: the role a save needs, a namespace that holds no skills, a memory filed under a user or labelled `high`, no pinned fact, or no listed fact.

## Read a draft

```bash
loom skill list --namespace team --kind team --state all
loom skill list --namespace team --open-drafts --state all
loom skill show team/deploy-notes --revision 1 --history
```

`skill.list` keeps published skills unless `state` says otherwise, so a namespace's drafts are listed with `state: "all"` or `state: "unpublished"`. `skill.get` with no `revision` answers the served revision; for a skill with none it answers the skill's state and its open draft, and no text.

The drafts that wait in one namespace are the skills `open_draft_only` keeps under `namespace_scope: "this"` and `state: "all"`, and `count_only` answers how many. The dashboard's [Review queue](dashboard.md#the-review-queue) lists them on its **Skills** tab with that read, and its badge counts them with the same one.

The text of a revision that is not published is never in `content`. `skill.get` answers it in `unserved_content` and `unserved_files`, with a `notice` that explains the revision’s publication status. Read a draft for review only, even after approval. `loom skill show` prints that notice before the text.

## Review a draft

Service accounts can save drafts. Only people signed in with their own accounts can approve or publish them. An agent can prepare a draft and point a person to the revision for review.

On **Skills**, open the draft and check its files. When there are two revisions to compare, **Changes** shows the differences. Choose **See review status** to go to **Decision** and check who approved this revision. The review queue lists open drafts for writers. Sending a draft for review does not notify an individual.

| Who acts                         | What they can do                                                                                                                            |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| Another writer                   | **Approve** to record a peer review. The draft still needs an administrator.                                                                |
| Another administrator            | **Approve** to let the author publish later, or **Publish** to make this revision available now.                                            |
| A writer who contributed         | **Publish** after an administrator approves the revision.                                                                                   |
| An administrator who contributed | **Publish** directly or wait for reviews. A namespace that explicitly requires independent review still requires a different administrator. |

A private namespace with one person offers **Save draft** and **Publish** to its administrator. A private namespace shared with other people also offers **Send for review**.

A writer can read the draft with `skill.get`, its `name` and `revision`, and `include_reviews=true`. Add `history=true` to see the skill’s full history. `approvals` lists people and their roles at approval time. `can_approve` and `can_publish_approved` describe the signed-in person's choices. Use `skill.review` with the skill's name, revision, `approved_sha256` from the files you read and `action=approve` or `action=publish`. Changing the draft requires fresh approvals. This operation is for signed-in people calling directly over HTTP.

With a personal sign-in, `loom call` sends the same HTTP requests. First read the files, the approval list and the revision you want to review.

```bash
loom call skill.get name=deploy-notes revision:=2 include_reviews:=true include_files:=true --namespace team
```

Check the draft in `unserved_content` and the accompanying files in `unserved_files`. Set `reviewed_sha` to the `content_sha256` of the files you checked. The next two examples are for different people. Each sends its decision immediately.

A reviewer with `can_approve` can approve the revision. A writer's vote records feedback. An administrator's vote also lets a contributor publish.

```bash
loom call skill.review name=deploy-notes revision:=2 approved_sha256="$reviewed_sha" action=approve --namespace team
```

A contributor can check the revision again. When `can_publish_approved` is true, publish those files with the hash of that same revision.

```bash
loom call skill.review name=deploy-notes revision:=2 approved_sha256="$reviewed_sha" action=publish --namespace team
```

The separate `loom skill publish`, `reject` and `archive` commands below use `skill.decide` and require an administrator. Without `--apply` they preview the decision.

```bash
loom skill diff team/deploy-notes
loom skill publish team/deploy-notes --revision 2 --sha256 <content_sha256>
loom skill publish team/deploy-notes --revision 2 --sha256 <content_sha256> --apply
loom skill reject team/deploy-notes --revision 2 --note "Names the wrong tag." --apply
loom skill archive team/deploy-notes --apply
```

`loom skill diff` compares the open draft with the published revision, file by file, on your machine. `--from N` and `--to M` name two revisions, and a folder in place of `--from` compares a revision with files on disk. The diff includes the revision and `content_sha256` of the files you read. For the open draft, the text shows how to approve or publish those files. A reviewer can record an approval and leave the draft private to writers. An administrator who can publish directly can skip that step. A contributor waiting for approval can run the diff again after an administrator approves. Check the revision and hash before running a printed command.

`loom skill publish` takes both `--revision` and `--sha256` and fills neither from a read: the hash is the one of the text you read. The server publishes only when the revision still holds those files, so a draft that changed after your review is not published by your approval of the earlier one. Without `--apply` the three commands change nothing: each sends the decision with `dry_run`, which the server judges as it would the decision and writes nothing for, and prints the revision, its hash and author, the state now and after, and the command that acts. When the server would refuse the decision, the plan prints its refusal and the command exits 1. When you contributed to the revision and may publish it yourself, the plan says the publish is recorded as yours.

| Decision  | Takes                                                 | What it does                                                                                                                    |
| --------- | ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `publish` | `revision`, `approved_sha256` (and `note` to restore) | Serves the latest revision, or restores a previously published revision with a reason; the one served before becomes superseded |
| `reject`  | `revision`, `note`                                    | Records that the open draft is not to be published, and why                                                                     |
| `archive` | An optional `note`                                    | Stops the skill being served; its revisions stay                                                                                |

The following rules apply to direct publication with `skill.decide`.

- **An administrator of the namespace, signed in as a person.** A service account's token and a call with no sign-in are refused with HTTP 403. On a deployment with sign-in off a call without a token publishes nothing, except on a single-user server only its own machine reaches ([the one user](../architecture/security.md#the-one-user)): there the one user publishes from the dashboard, the CLI or an SDK, never over MCP. A call with a token is judged by its token there too.
- **Not a contributor, where the namespace requires independent review.** `contributors` on `skill.get` names who saved the unpublished text: each saver, and for a token the person who made it. Where the namespace's `review_policy` is `independent`, a caller it names, under any alias the org's directory ties to them, is refused with HTTP 403 and told which entries match, and another administrator publishes. Where it is `off` (the default), a contributor publishes it too, signed in as themselves, from the dashboard, the CLI or an SDK: the answer says `self_published: true`, and so does the audit row. A contributor is refused in every namespace when the call comes from a service account, from a token made from another, or from an agent's tool connection. When the rule cannot be read, a contributor's publish answers HTTP 503 and nothing is published.
- **Of the text they read.** An `approved_sha256` that is not the revision's hash answers HTTP 409: read the revision again.

Rejecting and archiving need `admin` only, for a person or a service account. A rejected revision is kept, and it can be published later. A never-published older draft or rejected revision is not published directly; to serve it, save its text as a new revision.

### Restore an earlier revision

When a newly published revision turns out to be wrong, you do not have to copy the older text into a new draft. Any revision that was published before (`superseded`, or an earlier `withdrawn` revision of an archived skill) can be restored directly in one step:

```bash
loom skill show team/deploy-notes --revision 1 --history
loom skill publish team/deploy-notes --revision 1 --sha256 <content_sha256> --note "Revision 2 has a bad deploy step."
loom skill publish team/deploy-notes --revision 1 --sha256 <content_sha256> --note "Revision 2 has a bad deploy step." --apply
```

- **Same ledger, no extra revision number.** `skill.decide` with `decision: "publish"` (or `skill.review` with `action: "publish"` after administrator approval) accepts an earlier published revision checked against its `content_sha256` and requires a non-empty `note` explaining why it is restored. Loom appends a `publish` act naming revision `N`, serves revision `N` to every agent session started after the restore, and marks the previously served revision as `superseded`.
- **Same publish and evidence rules.** Restoring passes the same administrator/review and evidence checks as publishing a draft. A never-published older revision is still refused with HTTP 409.
- **Audit and history.** The audit row records `restored: true`, `replaced_revision`, `revision`, `content_sha256`, the actor and `note_chars`. `skill.get` with `history: true` marks the entry with `restored: true` and `replaced_revision` alongside the actor and `note`, and `loom skill show --history` prints it as `restore`.
- **On the dashboard.** Open a superseded revision from the **History** tab (or by revision number) and choose **Restore** in the **Decision** section. Enter why the revision is restored and confirm; the skill's **History** tab and **Last decision** row show the restore and its reason.

A draft these rules leave with nobody to publish it says so on the save and on a read: [when a draft may have nobody to publish it](#when-a-draft-may-have-nobody-to-publish-it).

A publish answers `operations`: the operations and MCP tools the revision's text named when it was saved, each with whether the server that answers serves it. The plan of `loom skill publish` and its result with `--apply` print the ones it does not serve:

```text
Names 2 operations this server does not serve:
  tracker.no_such
  loom_missing_tool
```

The sentence refuses nothing and does not change the exit code. Before you publish, read the **Checks** tab of the skill's [page](dashboard.md#skills), which lists every operation the revision names. Publish when a name is another server version's operation or a tool of the session's host, and send the draft back when the text means an operation this server should serve. An answer with no `operations`, which a server one release behind gives, prints nothing more.

A decision the skill is already in changes nothing and answers the current state, so a retry is safe. A skill or a revision that does not exist answers HTTP 404, and a decision the skill's state refuses answers HTTP 409: publishing a revision that was never published and is not the latest, rejecting anything but the open draft, archiving a skill that serves nothing.

The rule compares accounts. Two accounts of one person that the directory does not tie together count as two people, and a draft saved only by service accounts with no person behind their tokens is published by one administrator. [Skill packages](../architecture/skills.md#a-decision) gives the order of a decision and what the rule does not cover.

The audit log gets a row for each decision, written before it, with the revision, its hash, author and contributors, the note as its length, and `self_published: true` for a contributor's publish. When that row cannot be written, the decision answers 503 and nothing changes: retry it.

A fetch of a published skill leaves a [read receipt](../architecture/read-receipts.md) that names the revision and hash it served. `loom skill show`, `loom skill diff` and the plans of the other commands are inspections: they leave no receipt, and reports that count a namespace's use leave them out. [`loom skill pull`](#pull-a-skill-to-a-folder) is a fetch.

The three commands exit 0 when they printed a plan or the decision was answered, 1 when there is no such skill or revision or the plan shows the server would refuse, and 2 when the name lacks its namespace, the server does not serve `skill.decide`, or a plan is asked of a server that does not judge a decision before it is made (one without `dry_run`).

### When a draft may have nobody to publish it

A draft waits for ever on a server without sign-in that no administrator's token reaches, and in a namespace that requires independent review whose only administrator wrote it. `skill.save` and `skill.fork` answer why in `no_publisher` when they stored a draft, and `skill.get` answers it for a revision in state `draft`, which only a writer of the namespace reads. `loom skill save`, `loom skill fork`, `loom skill show` and the skill's [page](dashboard.md#skills) print the sentence:

| `no_publisher`   | Sentence                                                                                                                                                                                                                                                                                                                        | What fixes it                                                                    |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| `sign_in_off`    | Nobody can publish this draft without a token: the server runs without sign-in, so a call without one is no person.                                                                                                                                                                                                             | Publish with an administrator's token, or turn sign-in on                        |
| `no_other_admin` | No other administrator of `<namespace>` holds a grant, so this draft may have nobody to publish it. Grant the admin role to a second person; until then, an org administrator, or a person whose token carries the admin role, can publish it if they saved no part of it or the namespace does not require independent review. | Grant `admin` on the namespace to a person who saved no part of the draft        |
| empty            | None: the surface prints what it prints without the field                                                                                                                                                                                                                                                                       | Nothing to fix, or the server answers no such field, or the revision is no draft |

- **`sign_in_off`** is answered to a call without a token on a server without sign-in, except a single-user server only its own machine reaches, where the one user publishes. A call with a token is answered for its person, as with sign-in.
- **`no_other_admin`** is answered when you may not publish the draft yourself and no admin grant in force on the namespace names another subject who may: one other than the draft's `contributors` where the `review_policy` is `independent`, one other than you where it is `off`, compared without regard to case. A namespace with no admin grant answers it too.
- **The code reads grants, your role and the review rule.** An administrator of the whole org, or a token that carries the admin role, publishes without a grant, so the code can be answered while someone may publish. A grant to a group counts as another administrator, although it may name no person; a service account's grant does not count. Your own aliases in the org's directory are not compared. The code refuses nothing and no surface disables **Publish** for it: the rules above alone decide a publish.
- **It never fails the call.** When the grants or the review rule cannot be read, the field is empty and the save or the read is answered as without it. So is it when your role cannot be read, unless the namespace requires independent review and you saved part of the draft, where your role does not change the answer. On a deployment of several replicas the code may trail a grant by the replication lag.
- **A later server version may answer another code.** A client prints nothing for a code it has no words for.

## Fork a skill to another namespace

A team that wants another team's skill to work against its own namespace forks it. `skill.fork` copies the published revision of a skill of one namespace, the **original**, into a namespace the caller writes to, as the next draft of the skill of the same name there. The copy is a **fork**. The server reads the files, so the fork holds the original's bytes under the same `content_sha256`, and it records which skill and revision they came from.

```bash
loom skill fork platform/deploy-notes --namespace apps
loom skill fork platform/deploy-notes --namespace apps --apply --expected-revision 2
```

The original is named `<namespace>/<name>`, and `--namespace` is the namespace the fork is saved to. Without `--apply` the command saves nothing and prints a plan:

```text
original: platform/deploy-notes revision 3 (content_sha256 <hash>)
next revision: 3
replaces: revision 2 (published), saved by human:ana@example.com at <time>
--- apps/deploy-notes@2/SKILL.md
+++ platform/deploy-notes@3/SKILL.md
@@ -4,5 +4,4 @@
 ---

 Roll back with the last tag.
-Tell the apps channel first.
 Save the outcome to platform.
The fork's text replaces apps/deploy-notes's: lines apps added are removed. To keep them, fork, then add them back in the draft before review.
names platform  SKILL.md:7
Sessions of apps would be told to use platform. Write `{{loom.skill_namespace}}` in its place.
nothing was saved. To fork:
  loom skill fork platform/deploy-notes --namespace apps --apply --expected-revision 2
```

- **What the plan reads.** The original's published revision, the latest revision of the target's skill of that name, and [`skill.check`](#check-a-folder) of the original's files under the original's namespace. Each skill is read as `loom skill show` reads one, so a plan is not counted as a fetch of the original.
- **What the plan says.** The original's revision and hash; the revision the fork would write and the one it would replace; the diff from the target's latest revision to the original, since the fork's text replaces the target's; and each line that writes the original's namespace out by name. When the target holds the same text saved by hand, the plan says the draft only records where the text came from. When the target's latest revision already holds the text and records the original, the plan says there is nothing to write and prints no command. `command` of the `--json` plan is the printed command, session options included.
- **What `--apply` sends.** `from_namespace`, `name`, `--expected-revision N` (0 without the flag) and `--note` when given. The command sends no file and makes no read, so the number is never filled in from one: a fork replaces only a revision its writer has seen. It prints the answer as `loom skill save` prints one, then `Forked from <namespace>/<name>, revision R.` for a fork that was stored, then each finding.
- **Exit codes.** 0 when the plan was printed, the fork was stored or nothing changed. 1 when no published skill of that name is read by this token, on a conflict, on a refusal or when the request fails. 2, before any request, when the skill is not named `<namespace>/<name>` or `--namespace` is the original's namespace, and when the server does not serve `skill.fork`: no other operation stands in for it.

The command calls `skill.fork`:

```bash
loom call skill.fork namespace=apps from_namespace=platform name=deploy-notes
```

| Field               | Meaning                                                                              |
| ------------------- | ------------------------------------------------------------------------------------ |
| `namespace`         | The namespace the fork is saved to                                                   |
| `from_namespace`    | The namespace that holds the original; never the same as `namespace`                 |
| `name`              | The skill's name in `from_namespace`; the fork keeps it                              |
| `expected_revision` | The latest revision of the target's skill of that name you saw; 0 when it holds none |
| `note`              | What the fork is for; at most 500 characters                                         |

- **The two roles.** The caller needs `viewer` on `from_namespace` and `writer` on `namespace`.
- **What is copied.** `SKILL.md` and the files beside it, byte for byte, of the revision that is published when the call reads it. An open draft of the original is never copied. Nothing else comes along: not the original's declared source, its authors, its notes, its history or its fetch counts.
- **One 404.** An original that cannot be forked answers HTTP 404 `RESOURCE_NOT_FOUND` in the same words whatever the reason: no skill of that name, a skill with no published revision, an archived skill, a namespace the caller cannot read, or a built-in skill. The answer never says which. A built-in skill is not forked: it belongs to no namespace, and a team adds a skill of its own beside it.
- **A labelled original.** With sign-in on, an original in a namespace with a [default label](../architecture/labels.md#default-label) is refused with HTTP 422 `VALIDATION_FAILED`, reason `source_labelled`, to a caller who reads it: the fork is a plain draft of `namespace` and carries no label, so it would serve the original to readers of `namespace` who do not hold the label.
- **The answer** is the one of a [save](#save-a-draft), with `forked_from`: the original's `namespace`, `name`, `revision` and `content_sha256`. `refusals` mean what they mean for a save, and a save's bounds apply. `conflict` is true when the target's skill moved past `expected_revision` and the fork would write a revision, also over equal text that records no original.
- **The `original_namespace` finding.** A text that writes the original's namespace out by name tells a session of the target to use the other team's namespace. The answer reports each such line, up to five, as the finding `original_namespace`, with the file and the line. It refuses nothing, and its message says that a line where the word is not the original's namespace needs no change. A text that uses [`{{loom.skill_namespace}}`](#name-the-namespace-in-a-skill) needs no change: the token is copied as stored and names the target when read there.
- **Review in the target.** The copy starts as a draft in the destination namespace. Its writers can read and review it. Check any project names, channels and tools before publishing. The destination's [review rules](#review-a-draft) apply, so an approval in the source namespace does not carry over. A fork made over an open draft carries that draft's contributors too.
- **Move a skill.** Copy it first. Publish it in the destination and check there that a reader can load the intended files. To stop serving it in the original namespace, an admin of that namespace can choose **Archive…** from the skill’s actions. This archives the whole skill and keeps its revision history. Leave the original published if both teams still need it.
- **Who sees the original.** `skill.get` answers `forked: true` for a fork and for a revision saved over one. It answers `forked_from` only to a caller who may read the original's namespace: any other reader of the fork is told that it is one, and nothing of where it came from. The audit row of a fork names the fork and never the original, and its ledger row keeps the original's namespace, which `erasure.export` names only to a caller who may read it.
- **Forking again.** The same call, with the latest revision you saw as `expected_revision`, writes the next draft from the revision the original serves then. A fork of the text the target's latest revision was already forked from writes nothing and answers that revision, so a retry is safe. A target that holds the same text saved by hand gains a revision that records the original.
- **What follows a fork.** A save of your own text over a fork keeps `forked: true`. A save that declares its text `imported` from elsewhere ends it from that revision on. Archiving, deleting or erasing the original changes nothing in the fork.
- **When the original moves on.** The [usage report](#see-which-revisions-were-fetched) of the fork's namespace marks the fork `fork_original_changed` once the original serves a text that is neither the one forked nor the fork's own, and `fork_original_gone` once the original serves nothing. `loom skill usage` prints the code and its sentence, and the dashboard labels the skill on the Skills list and on its page. There are two ways out. Fork again and publish the draft, which takes the original's text and clears the code. Or keep the fork as the namespace's own: it stays as it is, and the code stays until the fork serves the original's text, the original serves the forked text again, or the fork publishes a save that declares its text `imported` from elsewhere.

The [Skills page](dashboard.md#skills) of the dashboard forks a skill with **Copy to namespace…**, in the menu of a namespace's skill on the list and on the skill's page.

- **The control** works for a published skill when you write another memory namespace. Otherwise it stays in view and says why: the skill serves no revision, or you write no other namespace. On a built-in skill's page it says that a built-in skill is not forked.
- **The dialog** offers the memory namespaces you write, the header's first. Before anything is written it reads the original's published revision and checks its files under the original's namespace, as the plan of `loom skill fork` does, and lists each line that writes the original's namespace out by name. For the namespace you pick it says who reviews the draft and what the fork does there: which revision it replaces, and that lines the namespace added are removed, when the namespace holds other text under that name; that the draft only records where the text came from when it holds the same text; and that there is nothing to fork when its latest revision already holds the text and records the original.
- **Copy** sends as `expected_revision` the latest revision of the target that the dialog showed, 0 when the target holds no such skill, and opens the draft's page once the draft is stored. On a conflict nothing is saved: the dialog names the revision the target is at, reads the target again, and sends nothing until you press **Copy** again. A refusal and an error show in the server's words, and nothing is retried.
- **The Copy row** of a fork's page says where the revision's text came from: "Copied from `<namespace>/<name>`, revision R" while it holds the original's text and "Changed since it was copied from `<namespace>/<name>`, revision R" once it differs, each with a link to the original, or that the original is in a namespace you cannot read. A draft that changed since it was forked carries a warning beside **Publish**.
- **Copy the latest published revision** shows on the page of a fork marked `fork_original_changed`, to a reader of the original's namespace. It opens the same dialog on the fork's own namespace and sends the latest revision the page shows as `expected_revision`, so a draft saved since the page was read gives a conflict and is not replaced. After the fork the page opens **Changes** on the new draft, compared with the published revision.

[Skill packages](../architecture/skills.md#a-fork) gives the order of a fork and how a revision's original is found.

## Pull a skill to a folder

```bash
loom skill pull team/deploy-notes --to skills
loom skill pull team/deploy-notes --to skills --revision 2
loom skill pull team/deploy-notes --to skills --raw
loom skill status skills
```

`loom skill pull <namespace>/<name> --to <dir>` writes the published revision of a namespace's skill to `<dir>/<name>/`, beside a lock file that records which revision the files are. It serves a client that reads a skills folder and does not load Loom's context: `<dir>` is the folder that client reads skills from, and it must exist. The command writes text files and marks none executable. It installs nothing and changes no setting of the client.

Use one route per client. A client that loads Loom's context is offered the skill there, by `skill.list` and `skill.get`. Pulling the same skill into its folder offers it twice, the second time from a copy that can be behind the published revision.

The pull is one `skill.get` with every file. It is a fetch, not an inspection, so a pull of the published revision leaves a [read receipt](../architecture/read-receipts.md) that names the revision and the hash served.

| Flag           | What it does                                                                                                                                                          |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--revision N` | Writes revision `N` in place of the published one. A revision that was published before is written as it is; a draft or a rejected revision also needs `--unreviewed` |
| `--unreviewed` | Writes a revision that was never published, and says the copy is not reviewed: read it to review it, not to follow it                                                 |
| `--raw`        | Writes the stored bytes, with the namespace token kept: the copy to edit and save                                                                                     |
| `--force`      | Replaces a folder the command would refuse to replace                                                                                                                 |

A skill that serves no revision is refused, and the refusal prints the command with `--revision N`.

The command checks the answer before it writes a byte, and a check that fails writes nothing:

- The files hash to the revision's `content_sha256`, by the rule of [the content hash](../architecture/skills.md#the-content-hash).
- Every path names a file inside the folder. An absolute path, a `..` part, a backslash, a drive, a part that starts with a dot, and two paths that differ only by case or by Unicode form are refused.
- No link stands where the folder or one of its files goes.

The files are created in a temporary folder beside their place that only the user who runs the command can enter, each without following a link. That folder then moves into place whole, so a pull that fails midway leaves the folder that was there.

Without `--force` the command replaces a folder only when its lock names this server and this skill and its files are the ones pulled. It refuses a folder with no lock file, a folder whose lock names another server or another skill, and a folder whose files were edited. `--force` replaces those. A link in the way and a lock file the command cannot read are refused with `--force` too.

A client that reads a folder is told nothing about [the namespace token](#name-the-namespace-in-a-skill), so the command replaces `{{loom.skill_namespace}}` with `binding.namespace`, the namespace that holds the skill. That copy is not the stored text: `loom skill save`, `loom skill check` and `loom skill diff <dir>` refuse it before any request and name `loom skill pull --raw`, which writes the copy to edit. When the text holds the token and the caller may not write to the namespace, the command prints the server's notice, which says that a step writing there is refused. `--json` prints the folder's path and the fields of [the lock file](#the-lock-file), and `notice`: that notice, or an empty string when the command has none to print.

`loom skill pull` exits 0 when the folder was written, 1 when there is no such skill or revision or the pull was refused, and 2 when the skill is not named `<namespace>/<name>`, `<dir>` is not a folder, the folder cannot be written or the server does not serve `skill.get`.

### The lock file

`<dir>/<name>/.loom-skill.json` records what the pull wrote:

| Field                        | Meaning                                                                     |
| ---------------------------- | --------------------------------------------------------------------------- |
| `format`                     | The lock's format, 1. A lock of another format is refused, never guessed at |
| `server`                     | The server's address: scheme, host, port and path                           |
| `namespace`, `name`          | The skill                                                                   |
| `revision`, `revision_state` | The revision written, and its state when it was pulled                      |
| `content_sha256`             | The hash of the revision's files as the server stores them                  |
| `written_sha256`             | The hash of the files as written: the same, unless the token was replaced   |
| `token_replaced`             | Whether the namespace token was replaced in a file                          |

The lock holds no credential. `loom skill save` and `loom skill check` leave it out, as they leave out every path with a part that starts with a dot.

### Compare pulled folders with the server

`loom skill status <dir>...` prints one line for each `<dir>/<name>/.loom-skill.json`:

```text
skills/deploy-notes  team/deploy-notes revision 2  unchanged, behind: revision 3 is published
  loom skill pull team/deploy-notes --to skills
skills/oncall  team/oncall revision 1  edited locally, current
2 pulled skills, 0 current and unchanged
```

| Words                         | Meaning                                                                                                                       |
| ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `unchanged`, `edited locally` | Whether the files hash to what the lock says was written                                                                      |
| `current`                     | The lock's revision and hash are the published ones                                                                           |
| `behind`                      | Another revision is published; the next line is the command that writes it                                                    |
| `no longer served`            | The namespace's published skills do not hold this one: it was archived or deleted, or the token no longer reads the namespace |
| `pulled from another server`  | The lock names another server than the one the command asks, and nothing is asked about the copy                              |
| `not reviewed`                | The copy was pulled with `--unreviewed` and is not the published revision                                                     |

The command sends one `skill.list` for each namespace the locks name, for that namespace's published skills alone. It reads no skill's text, so it leaves no read receipt. It asks one server: the one `--server` or `LOOM_BASE_URL` names, or else the one `loom login` signed in to, else `url` in `~/.loom/config.json`, and never the address a lock holds. `--json` prints the same as a list, and `pull` of a row that is behind is the printed command, session options included.

`loom skill status` exits 0 when every copy is current and unchanged, 1 when one is not, and 2 on an error: a folder or a lock that cannot be read, a request that failed, or a server that does not serve `skill.list`.

An archive or a delete on the server does not reach a pulled folder. Pulled copies stay where they are, and `status` reports them as no longer served.

## See which revisions were fetched

`skill.usage` reports which revisions of a namespace's skills were fetched from the server, and which skills are stale. `loom skill usage` prints the report, and a skill's page shows it on its **Fetches** tab.

```bash
loom skill usage team                          # every skill of the namespace you can list
loom skill usage team/deploy-notes --days 90   # one skill, over 90 days
loom skill usage team --by-subject --json      # who fetched each revision: admin
```

```text
Counts cover the last 30 days and are lower bounds: the request ledger can drop a row, so each number reads as at least that many. Loom does not record which sessions were shown the listing: a fetch counts a session that asked for the skill's text. A session's listing can carry 2 skills of this namespace: it takes one skill of each namespace in turn, each namespace's by name.

team/deploy-notes  revision 2 is published
  Revision 2 was fetched by at least 3 sessions of at least 2 principals in the last 30 days.
  revision 2  sessions >= 3  principals >= 2  last fetched 2026-01-05T10:00:00  looks 4
```

Every sentence is the server's (`statement` of the report and of each skill), so the command, the dashboard and an SDK caller read the same words. `--days` takes 1 to 90 and defaults to 30. The command exits 0 when the report was printed and 2 when the server does not serve `skill.usage`.

| What Loom records                                                                                                | What the report says of it                                                          |
| ---------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| Which revision is published, and when                                                                            | `published_revision`, `published_at`                                                |
| Each answered `skill.get` of a revision that is or was published, in the request ledger                          | `fetches`: the sessions and principals that fetched each revision, and the last one |
| The reads the dashboard, the assistant and a command that shows a skill made                                     | `inspector_fetches`: looks, shown beside the counts and never counted in them       |
| A draft that waits or cites a row that is gone, the operations a published revision names, and a fork's original | `stale`                                                                             |

| What Loom does not record                 | What follows                                                                                                     |
| ----------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| Which sessions were shown a listing line  | The report counts fetches, and says how many skills of the namespace a listing can carry                         |
| A read of a copy pulled to a folder       | The pull is one fetch, over HTTP. Later reads of the folder are none, so a skill with no fetch may still be read |
| What a session did with the text it asked | No count says a session followed a skill                                                                         |
| A ledger row the server dropped           | Every count is a lower bound                                                                                     |

- **A fetch.** An answered `skill.get` whose content hash is that of a revision that is or was published, made from the second after that revision was published. A read of a draft, of a rejected revision and of a revision that was never published is no fetch. A session is counted once a revision, whatever the transport; a request that named no session counts its principal only.
- **The window.** `window_days` is `days`, or the days the namespace keeps its request ledger when that is fewer; the statement says when the window was cut. One report folds at most 10,000 ledger groups, the most recent, and the statement says when the read stopped there. A skill with a revision that is or was published and no fetch among those groups is then said to have none among the rows read, not none in the window. A skill with no such revision, as one that never published, is said to be not fetched: the read looked for no fetch of it.
- **Stale codes.** `stale` holds codes from a closed set, each proven by rows the skill holds. `draft_waiting`: the skill's open draft was saved more than 14 days ago; answered to a caller who may write to the namespace, as the draft is. `draft_evidence_gone`: the skill's open draft [names evidence](#name-what-a-draft-was-built-from) that no longer exists, so a publish of it is refused; answered to a caller who may write to the namespace. `published_evidence_changed`: the published revision cites evidence that is gone, superseded, expired, set aside, contradicted, upstream changed or out of date per code links and PR checks; reported with a count and 1-based positions only (withheld for namespaces the caller cannot read, and never naming a namespace or id) and listed on the writers' worklist (`skill_evidence_changed`). It never unpublishes the skill automatically. `unknown_operation`: the published revision names an operation the answering build does not serve. `fork_original_changed`: the skill this one was [forked](#fork-a-skill-to-another-namespace) from serves a text that is neither the one forked nor this skill's. `fork_original_gone`: the skill this one was forked from serves nothing, because it was archived or deleted or its namespace was erased. A skill nobody fetched has no code for that. A client shows a code it does not know by its name.
- **Fork codes.** The skill's revision that is compared is the one it serves; for a caller who may write to the namespace, a skill that serves nothing is compared at its latest revision. An open draft over a served revision changes nothing until it is published. The two codes are answered only to a caller who holds `viewer` on the original's namespace, and name no original. The report's `statement` counts the forks it did not compare: "Forks whose original is in a namespace this token cannot read are not compared with it: N." and, for a namespace whose forks come from more than 20 namespaces, "A report compares the forks of at most 20 original namespaces, in the order of the forks' names; forks not compared for that: M." Neither sentence names a namespace or a skill. After an erasure of the original's namespace, a caller whose role on it ended with it is counted under the first sentence.
- **Draft and published evidence.** Neither code names a namespace or an id. `loom skill show <namespace>/<name> --evidence` lists each readable entry's state (`available`, `superseded`, `expired`, `out of date`, `gone`, etc.). For an open draft, the way out is a save on top of the draft without the gone entries. For a published skill, a writer saves a revised draft or an administrator archives the skill; the served revision stays published until then. Published revisions and open drafts share the per-report cap of 1,000 evidence entries, taking published skills first and then drafts whole in name order, and `statement` counts any published skills or drafts left unchecked past the cap.
- **Who sees what.** The caller is reported the skills `skill.list` lists to it: a writer every skill of the namespace, any other reader the ones that serve a revision. A name the caller cannot list answers no skill, as a name that does not exist does. `by_subject` adds `subjects`, one entry a principal, revision, transport and consumer with the first and the last read; it needs `admin` on the namespace and is refused with 403 to anyone else. A look is an entry too, told apart by its consumer: `loom-ui` (the dashboard), `loom-assistant` (the assistant) or `loom-cli-inspect` (a command that shows a skill). `loom skill usage --by-subject` and the dashboard's **Who fetched** print such an entry as "looked at revision N" and every other entry as "fetched revision N".
- **A failed read.** When the ledger cannot be read the op fails. It never answers a skill as not fetched in place of an error. A read of a fork's lineage or of its original that fails also fails the op: a fork is never answered without its code as if nothing had changed. So does a read of the rows a draft cites: a draft is never answered without `draft_evidence_gone` as if nothing were gone.

## Delete a revision or a skill

```bash
loom skill delete team/deploy-notes --revision 2
loom skill delete team/deploy-notes --revision 2 --apply
loom skill delete team/deploy-notes --apply
```

Without `--apply` the command deletes nothing. It reads the skill, then prints what a delete would remove, whether the published revision is among it, and the command that deletes. With `--apply` it calls `skill.delete`. Without `--revision` the delete covers every revision and the skill.

A delete needs `admin` on the namespace. No read answers a deleted revision from the moment the call answers, and no later save is given its number. A delete that takes the published revision away archives the skill: nothing is served, and no older revision is served in its place.

| Answer              | Meaning                                                                               |
| ------------------- | ------------------------------------------------------------------------------------- |
| `deleted_revisions` | The revisions this call deleted; 0 for a name or a revision that is not there         |
| `archived`          | This call took the served revision away                                               |
| `text_removed`      | The table holds no row of the deleted text; `false` while the removal is still to run |

The text leaves the table in the background, in a rewrite ClickHouse runs after the call answers. Run the command again to confirm it: a repeat deletes nothing more and answers `text_removed`. A delete does not reach a backup taken before it, a folder someone already pulled, or a session that already loaded the skill.

The audit log gets a row for each delete, written before it. When that row cannot be written, the delete answers 503 and nothing changes: retry it. A namespace deletes 10 times in a burst and once a minute after that, and a call past the limit answers 429 with `Retry-After`. [Skill packages](../architecture/skills.md#a-delete) gives the order of a delete and what it costs.

`loom skill delete` exits 0 when it printed a plan or the delete was answered, 1 when the plan finds no such skill or revision, and 2 when the name lacks its namespace, `--revision` is below 1 or the server does not serve `skill.delete`.

## Check a folder

`loom skill check <dir>` sends a skill folder to `skill.check` and prints every package rule it breaks, what a reviewer may want to read, the operations its text names and its content hash. The check stores nothing. A [pulled copy](#pull-a-skill-to-a-folder) whose namespace token was replaced is refused before the request. [Skill packages](../architecture/skills.md#the-command) describes the command and its exit codes.

### An argument the operation does not take

The check reports the finding `unknown_argument` when an example call in the skill's text passes an argument the called operation has no field for:

```text
finding    unknown_argument         SKILL.md line 12: `memory.update` takes no argument `pinned`
```

A session that follows the example sends that argument, and the server does not read it. The call is served without it and the answer names it in `ignored_args`; an operation that changes state refuses the call as [`UNKNOWN_ARGUMENT`](../reference/errors.md) when the name is close to one of its fields. In both cases the step the example describes does not happen: here the memory is updated and never pinned.

Correct the example. Use a field the operation takes, which the [operations reference](../reference/operations.md) lists for each operation, or call the operation that has the field: [`memory.set`](../reference/operations/memory.md#memoryset) with `pinned: true` pins a memory.

The finding refuses nothing: the folder is still a package Loom accepts, and a save stores it. `loom skill check`, the plan of `loom skill save` and `loom skill save --apply` each print it, and the dashboard lists it under **Worth a look** with a link to this section. An entry with no value, such as `{…}` or `{org, namespace}`, stands for fields the example leaves out and is not checked. [Skill packages](../architecture/skills.md#arguments-of-an-example-call) says which text is read as an example call.

## Related

- [Stop AI agents from trusting stale memory](../guides/stop-ai-agents-from-trusting-stale-memory.md): flag a lesson when its code changes, and review the draft before a session is served the skill
- [Skill packages](../architecture/skills.md): the package rules, the content hash and the operations report
- [Operations reference: `skill`](../reference/operations/skill.md)
- [CLI reference](../reference/cli.md)
- [MCP reference: skills](../reference/mcp.md#skills)
- [Skills without the plugin](integrations/standalone-skills.md)
