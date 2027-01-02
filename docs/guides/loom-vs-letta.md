---
title: ClickHouse Loom vs Letta
description: Differences between ClickHouse Loom and Letta, where Letta fits, and the sources for those facts.
seo:
  title: ClickHouse Loom vs Letta
---

# ClickHouse Loom vs Letta

_Updated January 1, 2027. ClickHouse makes ClickHouse Loom. Letta's facts are from the letta-code repository and its license, read on that date._

Letta Code is a harness for stateful agents. The agents rewrite their own memory, and Letta Cloud stores them by default. ClickHouse Loom is the server to run when a lesson has to stay attached to indexed code and agents share it under separate credentials.

## Short answer

Use ClickHouse Loom when several coding agents share one codebase and a lesson has to stay linked to the code. Use Letta when the thing you are running is the agent: a harness, Letta Cloud as the default store, or `letta backend local` when you want the local backend. This page is ClickHouse Loom's own documentation. The [comparison hub](compare-coding-agent-memory.md) covers the other tools on the same terms.

## When ClickHouse Loom does not fit

Do not pick ClickHouse Loom when you want a stateful-agent harness whose default store is Letta Cloud, or the local backend the README saves with `letta backend local`. Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "When does ClickHouse Loom not fit next to Letta?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom when you want a stateful-agent harness whose default store is Letta Cloud, or the local backend the README saves with letta backend local. Do not pick it to replace AGENTS.md or CLAUDE.md."
      }
    }
  ]
}
</script>

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from ClickHouse Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1 to 4, ClickHouse Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are ClickHouse Loom's own runs, not a comparison against Letta. Methods are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

## What differs

|                         | ClickHouse Loom                                                                                                | Letta                                                                                                                                                                                           |
| ----------------------- | -------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| What the docs say it is | A server for shared agent memory, documents and a code index. A lesson can be linked to the code it describes. | A stateful agent harness. Agents rewrite their memory, skills and prompts.                                                                                                                      |
| How you run it          | Self-hosted, with Docker or Kubernetes. Data is in ClickHouse.                                                 | Letta Cloud is the default. On first launch you sign in or proceed locally. `letta backend local` changes the saved default. `letta server` connects a machine to agents stored in Letta Cloud. |
| What is stored          | Facts, documents, the code index, decisions and run history.                                                   | The README describes memory blocks, and MemFS, which tracks context including those blocks in git.                                                                                              |
| License                 | Apache-2.0                                                                                                     | Apache-2.0                                                                                                                                                                                      |

The README's install is `npm install -g @letta-ai/letta-code`, or `uv tool install letta`. Remote computers and secrets require signing in with Letta. Hooks run custom scripts at points in the agent's execution. The same README does not describe a tree-sitter or SCIP index of a team's repositories, or a lesson flagged when a committed definition changes.

## Where Letta fits

Letta fits when the job matches that README:

- You want the agent to rewrite its own memory and keep that state across machines.
- Letta Cloud should store the agents, and Letta Code runs on a laptop, a sandbox or a remote computer.
- You want the local backend instead, and you set it with `letta backend local`.
- Messaging the same agent from Slack, Telegram, Discord or the browser is the client, which the README documents as channels.

## Where ClickHouse Loom fits

ClickHouse Loom fits when coding agents share a deployment you run, and a lesson has to stay attached to a function or file in an indexed repository ([memory linked to code](../use-cases/memory-linked-to-code.md)). The license is Apache-2.0 ([license](../../LICENSE)). One person on one machine runs Loom Lite with `loom lite` (package command `clickhouse-loom-lite`). The engine is chDB and starts its own Keeper ([Loom Lite](../use-cases/loom-lite.md)).

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [license](../../LICENSE)
- Letta: [letta-code README](https://github.com/letta-ai/letta-code), [license](https://github.com/letta-ai/letta-code/blob/main/LICENSE)
