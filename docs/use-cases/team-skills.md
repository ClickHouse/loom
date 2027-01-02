---
title: "How do we share, review and version agent skills across a team?"
description: "Save a team skill as a numbered draft, review it, and publish the latest revision so readers of the namespace are served that text."
seo:
  title: "How do we share, review and version agent skills across a team?"
---

# How do we share, review and version agent skills across a team?

## Short answer

"How are you sharing and versioning agent skills across a team?" is a draft in a namespace, then a review, then a publish. Each `skill.save` writes the next numbered revision, and that revision is a draft: writers can read it, and no session is served it. "My team stops passing copies around" once readers are served the published revision from the server. A folder someone already pulled, and a copy a plugin ships, do not follow a later publish.

## Save a numbered revision

`skill.save` stores a folder as the next revision of the skill named in its frontmatter. The revision number increases. The saved revision is a draft until someone publishes it. `loom skill save` without `--apply` checks the folder and prints the revision it would write. With `--apply` it sends the folder. [Save a draft](../features/skills.md#save-a-draft).

A save names the revision it was made from (`--expected-revision`, or 0 when the namespace does not hold the skill yet). The command does not fill that number in from a read. When the skill has moved past the number you send, the save stores nothing and answers a conflict.

## Review, then publish

Writers approve another person's draft with `skill.review`. Once an administrator has approved the revision, the author can publish it with `skill.review`. An administrator publishes directly with `skill.decide` (`loom skill publish`), subject to the namespace's review rule. Where `review_policy` is `independent`, a contributor to the draft cannot publish it. Where it is `off`, the default, a contributor who is signed in as themselves can publish, and the answer says `self_published: true`. Direct publication with `skill.decide` refuses a service account's token. `skill.review` is for signed-in people. [Review a draft](../features/skills.md#review-a-draft).

`loom skill publish` without `--apply` sends the decision as a dry run and writes nothing. Publish takes the revision and the SHA-256 of the text you read. The server publishes only when the revision still holds those files. A reviewer restores an earlier published revision by naming it, its content hash and why, and readers are served that revision. A revision that was never published, and is not the latest, answers HTTP 409. The revision that was served before becomes superseded.

`skill.review` and `skill.decide` are HTTP only. They are not MCP tools.

## Who sees which state

A skill is `unpublished`, `published` or `archived`. A revision is `draft`, `published`, `rejected`, `superseded` or `withdrawn`. The dashboard calls a rejected revision "Sent back".

| Who            | What they are served                                                                                 |
| -------------- | ---------------------------------------------------------------------------------------------------- |
| Below `writer` | The published revision. A draft lookup returns `found=false`. A skill that serves nothing is absent. |
| `writer`       | The same, plus drafts and earlier revisions.                                                         |
| `admin`        | The same revisions as a writer, and direct publish, reject, archive and delete.                      |

A reader below `writer` can still read a superseded revision by its number. The text comes back as unserved: it is there to read, and it is not what a session is told to follow. [Who reads what](../features/skills.md#a-namespaces-skills).

A session is offered published skills in the context pack's `skills` section, one line each. `skill.get` of a namespace skill returns the published revision. A fetch of that revision leaves a read receipt. `loom skill show` and a plan do not.

## Fork, and copies that do not follow

`loom skill fork <namespace>/<name>` without `--apply` saves nothing and prints a plan: the original's published revision and hash, the revision the fork would write, and the diff against the target. `--apply` copies that published revision into a namespace you write, as the next draft of the same name. The destination reviews it again. An approval in the source namespace does not carry over. [Fork a skill](../features/skills.md#fork-a-skill-to-another-namespace).

`loom skill pull` writes the published revision into a folder a client reads as skills, with a lock file that records the revision. That folder does not change when the server publishes another revision. Pull again to replace it. A client that already loads skills from ClickHouse Loom should not also read the pulled copy: the folder can be behind. A session that already loaded a skill keeps the text it loaded. A delete does not reach a folder someone already pulled, or a session that already loaded the skill. [Pull a skill to a folder](../features/skills.md#pull-a-skill-to-a-folder).

A coding-agent plugin ships its own copies of some built-in skills. The server catalog does not list those copies, and it cannot see which plugin release a host runs. [Skills](../features/skills.md#the-built-in-skills).

## Current limits

Deleting the published revision archives the skill: nothing is served, and no older revision is served in its place. A reviewer restores an earlier published revision with `loom skill publish`, naming that revision, its content hash and why. A revision that was never published is saved as a new draft and reviewed. [Restore an earlier revision](../features/skills.md#restore-an-earlier-revision).

A regression suite names memory keys, key prefixes and document addresses. It does not name a skill, so a change to a skill is the review on the draft, not a suite result. [Regression suites](../features/regression-suites.md).

A built-in skill has no revision number and is not forked.

## When another tool fits better

A skill that must be reviewed as a file in the repository, and must be identical in every checkout with no server, belongs in git. ClickHouse Loom is the copy readers of a namespace are served, with a draft the writers can see and a published revision everyone else gets. A pulled folder is a snapshot. It is not that live copy.

If the text has to pass a regression suite before it is served, a suite does not cover a skill. Cover the memories and documents the skill tells an agent to write, or review the skill as a draft. The suite will not fail the publish.
