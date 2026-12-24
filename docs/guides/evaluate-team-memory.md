---
title: Evaluate team memory with one command
description: Run loom evaluate memory to check that agents share, change, protect and export one decision, with the curl call behind each step and what it does not prove.
seo:
  title: Evaluate shared memory for coding agents in one command
---

# Evaluate team memory with one command

`loom evaluate memory` plays two agents that share one decision, and checks each claim against your server. On the [quickstart](../getting-started/quickstart.md) stack, run it in the container:

```bash
docker compose --project-directory "$HOME/.loom" exec loom loom evaluate memory
```

Where `loom` is installed on the host, `loom evaluate memory` runs the same steps against the server it is configured for, or the one `--server-url` names.

```text
Loom memory evaluation on http://localhost:7777 (dev/evaluate-3fa9c01b, removed at the end)
pass  1 Agent A recorded a pinned decision about src/retry.py
pass  2 Agent B found it by search and by opening the file
pass  3 The decision changed, and recall returns only the new one
pass  4 What did we believe before? "waits 2 seconds", from 23:18:28 to 23:18:29 UTC
pass  5 Another agent's write to the pinned key was refused (409 PINNED_CONFLICT)
        A plain write cannot replace a pinned memory. To stop agents changing what a person
        pinned, turn on Protected memories in a namespace where people sign in.
pass  6 Exported to Markdown and read back: text, pin and file link are the same
pass  Control: a question no memory answers got "nothing found"
Removing what the run made takes up to a minute.
7 of 7 passed in 3 s. ...
```

A failed step prints what it expected and what the server answered, and the run goes on. The exit code is 0 when every step passed, 1 when one failed and 2 when the run could not start. `--json` prints one object for a script, and `--keep` leaves the data for you to look at.

## What it does

- It creates two namespaces, `evaluate-<id>` and `evaluate-<id>-copy`, writes only there, and erases both at the end, also after a failure or Ctrl-C. When the server refuses the erasure, the command prints the line that removes them.
- It needs no model key. The numbered steps match keys and words exactly, so they do not depend on the embedder. The control does: it passes when the server's own abstain rule finds every score too low.
- It reads and changes no memory you already have.
- On a server with sign-in, it needs a person's token that may create a namespace and write in it: your sign-in, a **My coding agent** token, or one made with `loom mint-token --user-token`. A Standard token is a bot's: the command reads `evaluate-<id>` with that token before writing the copy, `evaluate-<id>-copy`, and part two's repository namespace, `code-evaluate-<id>`, so each of those writes has a [label](../architecture/labels.md#computing-a-writes-label) that names `evaluate-<id>`. This build stores no labelled write, so under a Standard token step 6 and part two are refused 422 `VALIDATION_FAILED` with reason `label_too_wide` and cause `unstored`, and step 6's failure names the tokens to use.

The sections below send the same calls by hand, in a namespace of their own. They need `curl` and `jq`. On a server with sign-in, add `-H "Authorization: Bearer $LOOM_API_KEY"` to each call and name your organization in place of `dev`. The commands that run in the container do not see your shell's variables: export `LOOM_API_KEY` and pass it with `exec -e LOOM_API_KEY loom loom ...`. Create the namespace first:

```bash
curl -s http://localhost:7777/v1/namespace.register -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand", "kind": "bench",
  "owner_email": ""
}' | jq '{registered}'
```

## 1. Agent A records a pinned decision

One agent stores a decision, pins it and names the file it is about.

```bash
curl -s http://localhost:7777/v1/memory.set -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand", "agent": "agent-a",
  "memory_key": "payments/retry-policy",
  "value": "retry_delay() in src/retry.py waits 2 seconds between attempts.",
  "memory_type": "semantic", "pinned": true, "files": ["src/retry.py"]
}' | jq '{status, pinned}'
```

**Proves it:** `status` is `active` and `pinned` is `true`.

## 2. Agent B finds it

A second agent, which never saw the first one's session, finds the decision by asking and by opening the file.

```bash
curl -s http://localhost:7777/v1/memory.search -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand", "namespace_scope": "this",
  "query": "how long does retry_delay wait"
}' | jq '.results[0] | {memory_key, agent, content_excerpt}'

curl -s http://localhost:7777/v1/memory.for_file -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand", "path": "src/retry.py"
}' | jq '.hits[] | {memory_key, agent}'
```

**Proves it:** both answers name `payments/retry-policy`, written by `agent-a`. The search names no `agent`, since an `agent` limits it to that agent's own memories.

**Does not prove:** how well search finds a memory asked about in other words. [Measure recall](../getting-started/evaluate.md#2-evaluate-your-workload) on your own questions.

## 3. The decision changes

```bash
curl -s http://localhost:7777/v1/memory.update -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand", "agent": "agent-a",
  "memory_key": "payments/retry-policy",
  "value": "retry_delay() in src/retry.py waits 5 seconds between attempts."
}' | jq '{updated}'

curl -s http://localhost:7777/v1/memory.search -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand", "namespace_scope": "this",
  "query": "how long does retry_delay wait"
}' | jq '[.results[].content_excerpt]'
```

**Proves it:** the search answers 5 seconds and nothing says 2 seconds.

**Does not prove:** what happens when an agent saves the new value under another key. [Conflicts and refusal](../features/memory/conflicts-and-refusal.md) covers that.

## 4. What did we believe before?

```bash
curl -s http://localhost:7777/v1/memory.history -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand", "agent": "agent-a",
  "memory_key": "payments/retry-policy"
}' | jq '.rows[] | {written_at, value}'
```

The history lists both texts, newest first, each with the time it was written. Put the `written_at` of the older one in the next call:

```bash
curl -s http://localhost:7777/v1/memory.get -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand",
  "memory_key": "payments/retry-policy", "known_as_of": "<written_at>"
}' | jq '{value, recorded_at, superseded_at}'
```

**Proves it:** `value` says 2 seconds, and `superseded_at` is when the new text replaced it. `known_as_of` asks what Loom held at that time; `as_of` asks what was true then ([past-time reads](../features/memory/past-time-reads.md)).

## 5. Another agent cannot replace the pinned memory

```bash
curl -s http://localhost:7777/v1/memory.set -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand", "agent": "agent-b",
  "memory_key": "payments/retry-policy",
  "value": "retry_delay() in src/retry.py waits 9 seconds between attempts."
}' | jq '.detail | {code, message}'
```

**Proves it:** the server answers 409 `PINNED_CONFLICT`, and `memory.get` still answers 5 seconds.

**Does not prove:** that no agent can ever change it. This is a plain write; an agent that sends `"pinned": true` itself, or unpins the memory first, is not stopped by the pin. To stop agents changing what a person pinned, turn on [Protected memories](../features/memory/conflicts-and-refusal.md#protected-memories) in a namespace where people sign in.

## 6. Export to Markdown and read it back

The export runs in the container, and so do the check and the import. Run them with a person's token. The calls above and the export read `evaluate-by-hand` with the token, so under a Standard token the copy would carry that namespace's label, and the import is refused 422 `VALIDATION_FAILED` with reason `label_too_wide` and cause `unstored`.

```bash
docker compose --project-directory "$HOME/.loom" exec loom loom export --org dev --namespace evaluate-by-hand --out /tmp/evaluate-by-hand
docker compose --project-directory "$HOME/.loom" exec loom loom lint /tmp/evaluate-by-hand
docker compose --project-directory "$HOME/.loom" exec loom loom import /tmp/evaluate-by-hand --org dev --namespace evaluate-by-hand-copy
```

```bash
curl -s http://localhost:7777/v1/memory.get -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand-copy",
  "memory_key": "payments/retry-policy"
}' | jq '{value, pinned, files}'
```

**Proves it:** the copy has the same `value`, `pinned` and `files`. The folder holds one Markdown file for each memory, which you can read and commit without Loom.

**Does not prove:** that a bundle is a backup. It has no version history, no runs and no links to code; use [backup and recovery](../operations/backup-and-recovery.md) for those.

## Control: a question no memory answers

```bash
curl -s http://localhost:7777/v1/memory.search -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand", "namespace_scope": "this",
  "query": "what is the wifi password of the Lisbon office"
}' | jq '{abstain, abstain_reason}'
```

**Proves it:** `abstain` is `true`, so an agent is told that nothing it got is close enough to answer from. A store that returns its nearest text for every question would fail here.

## Remove what you made

```bash
curl -s http://localhost:7777/v1/erasure.request -H 'Content-Type: application/json' -d '{
  "org": "dev", "scope_type": "namespace", "scope_value": "evaluate-by-hand",
  "requester": "you@example.com"
}' | jq '{status}'

curl -s http://localhost:7777/v1/namespace.delete -H 'Content-Type: application/json' -d '{
  "org": "dev", "namespace": "evaluate-by-hand"
}' | jq '{deleted}'
```

Send both again for `evaluate-by-hand-copy`. The erasure deletes the rows; the second call takes the empty namespace off the list.

## Part two: the code changes

A memory that names code is linked to it once the repository is indexed, and reads `changed` when that code changes. `--part-two` runs the steps above, then checks this one:

```bash
docker compose --project-directory "$HOME/.loom" exec loom loom evaluate memory --part-two
```

```text
pass  7 The code changed, and the memory reads Code changed since 4be1c22
```

It makes a small Git repository with `src/retry.py`, indexes it as `code-evaluate-<id>`, saves the decision there and waits until its code reads `fresh`. Then it commits a change to `retry_delay()` and waits until `memory.get` reads `changed`, with that commit in `changed_since`, and `memory.for_file` says so too. The repository, its index and the memory in it are removed at the end.

A part-two run that is killed, or run with `--keep`, leaves the repository `code-evaluate-<id>`. Remove it on the dashboard's Repositories page, which also erases its memory, then delete its directory under the repository root (`LOOM_CODE_REPOS_ROOT`) in the container.

It waits for the server's own workers, usually 5 to 8 minutes with the default intervals. It indexes a path on the server's disk, so it runs only in the container, with `LOOM_CODE_INGEST_ENABLED`, `LOOM_CODE_SELF_SERVICE_ENABLED` and `LOOM_MEMORY_CODE_LINKS_ENABLED` on. To see the same on your own repository, follow [memory linked to code](../use-cases/memory-linked-to-code.md).

## Not covered

The command checks that the parts work on your server. It measures no recall quality, no scale and no cost. For those, [evaluate your workload](../getting-started/evaluate.md#2-evaluate-your-workload) with your own questions and a real model.
