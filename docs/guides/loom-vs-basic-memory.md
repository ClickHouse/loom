---
title: ClickHouse Loom vs Basic Memory
description: Differences between ClickHouse Loom and Basic Memory, where Basic Memory fits, and the sources for those facts.
seo:
  title: ClickHouse Loom vs Basic Memory
---

# ClickHouse Loom vs Basic Memory

_Updated December 30, 2026. ClickHouse makes ClickHouse Loom. Basic Memory's facts are from its repository and license, read on that date._

Basic Memory stores notes as Markdown that a person and an MCP client both edit, locally or in a hosted workspace. ClickHouse Loom is the server to run when a lesson has to stay attached to indexed code and agents share it under separate credentials.

## Short answer

Use ClickHouse Loom when several coding agents share one codebase and a lesson has to stay linked to the code. Use Basic Memory when the notes should be Markdown files, on disk or in the hosted team workspace the README describes. This page is ClickHouse Loom's own documentation. The [comparison hub](compare-coding-agent-memory.md) covers the other tools on the same terms.

## When ClickHouse Loom does not fit

Do not pick ClickHouse Loom when you want Markdown files on disk, or the hosted workspace Basic Memory's README leads with. Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "When does ClickHouse Loom not fit next to Basic Memory?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom when you want Markdown files on disk, or the hosted workspace Basic Memory's README leads with. Do not pick it to replace AGENTS.md or CLAUDE.md."
      }
    }
  ]
}
</script>

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from ClickHouse Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1 to 4, ClickHouse Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are ClickHouse Loom's own runs, not a comparison against Basic Memory. Methods are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

## What differs

|                          | ClickHouse Loom                                                                                                | Basic Memory                                                                                                                      |
| ------------------------ | -------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| What the docs say it is  | A server for shared agent memory, documents and a code index. A lesson can be linked to the code it describes. | Markdown notes a person and an AI both read and write, with a knowledge graph of observations and wikilinks.                      |
| How you run it           | Self-hosted, with Docker or Kubernetes. Data is in ClickHouse.                                                 | `uv tool install basic-memory` for files on disk. A hosted workspace needs no local install.                                      |
| Who else can read a note | Anyone whose token grants the namespace.                                                                       | Locally, whoever has the files. In the cloud, the README says a teammate's note is available to the team and to their assistants. |
| License                  | Apache-2.0                                                                                                     | AGPL-3.0                                                                                                                          |

The README's cloud plans start at $19 a month. It says Cloud includes 2 members, Pro includes 10 with invite-only projects, and Business includes 25. Those numbers are the README's, read on the date above. The local install is the same product on Markdown. An optional extra, `basic-memory[milvus]`, stores semantic vectors in Milvus. The README does not describe a code index of a git repository, or a lesson flagged when a function changes.

## Where Basic Memory fits

Basic Memory fits when the job matches that README:

- You want the notes as Markdown you can open, diff and edit.
- One machine, with the files on disk, is enough. The README calls that path free and air-gapped.
- A team should share one hosted workspace, and Claude, Codex or Cursor connect without a local install.
- Observations and wikilinks are the graph you want, not a parse of committed source.

## Where ClickHouse Loom fits

ClickHouse Loom fits when coding agents share a deployment you run, and a lesson has to stay attached to a function or file in an indexed repository ([memory linked to code](../use-cases/memory-linked-to-code.md)). Documents can be Markdown too, and a section that names a definition is flagged when trunk changes ([docs and code](keep-docs-in-sync-with-code.md)). The license is Apache-2.0 ([license](../../LICENSE)).

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [license](../../LICENSE)
- Basic Memory: [README](https://github.com/basicmachines-co/basic-memory), [license](https://github.com/basicmachines-co/basic-memory/blob/main/LICENSE)
