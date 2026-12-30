---
title: ClickHouse Loom vs Cognee
description: Differences between ClickHouse Loom and Cognee, where Cognee fits, and the sources for those facts.
seo:
  title: ClickHouse Loom vs Cognee
---

# ClickHouse Loom vs Cognee

_Updated December 30, 2026. ClickHouse makes ClickHouse Loom. Cognee's facts are from its repository and ontology guide, read on that date._

Cognee turns documents, code and conversations into a knowledge graph agents can search. ClickHouse Loom is the server to run when a lesson has to stay attached to indexed code and agents share it under separate credentials.

## Short answer

Use ClickHouse Loom when several coding agents share one codebase and a lesson has to stay linked to the code. Use Cognee when you want that knowledge graph, local or self-hosted or on Cognee Cloud, including an OWL file that grounds extracted entities. This page is ClickHouse Loom's own documentation. The [comparison hub](compare-coding-agent-memory.md) covers the other tools on the same terms.

## When ClickHouse Loom does not fit

Do not pick ClickHouse Loom when the artifact you want is Cognee's knowledge graph, built with `remember` and read with `recall`, or an OWL file passed to that pipeline. Do not pick it to replace `AGENTS.md` or `CLAUDE.md`.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "When does ClickHouse Loom not fit next to Cognee?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom when the artifact you want is Cognee's knowledge graph, built with remember and read with recall, or an OWL file passed to that pipeline. Do not pick it to replace AGENTS.md or CLAUDE.md."
      }
    }
  ]
}
</script>

## Measured results

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from ClickHouse Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1 to 4, ClickHouse Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are ClickHouse Loom's own runs, not a comparison against Cognee. Methods are on the [benchmark results](../benchmarks/results.md#longmemeval-s) page ([LoCoMo](../benchmarks/results.md#locomo-conversational-qa)).

Cognee's README reports its own BEAM scores and says to read the method before comparing them with other systems. This page does not repeat those scores as a comparison.

## What differs

|                         | ClickHouse Loom                                                                                                | Cognee                                                                                                                                |
| ----------------------- | -------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| What the docs say it is | A server for shared agent memory, documents and a code index. A lesson can be linked to the code it describes. | A memory platform that builds a knowledge graph from documents, code and conversations.                                               |
| How you run it          | Self-hosted, with Docker or Kubernetes. Data is in ClickHouse.                                                 | `uv pip install cognee` for the library. Docker or Compose for a server. Cognee Cloud is the managed option.                          |
| Code                    | A tree-sitter and SCIP index of committed trunk. A lesson on a definition is flagged when trunk changes.       | The README says code becomes a graph of symbols and dependencies. It does not describe a flag on a saved lesson after a trunk commit. |
| Ontology                | A `loom-ontology/1` vocabulary attached to code. ClickHouse Loom reads no OWL or RDF.                          | An OWL file can ground extracted entities ([ontology support](https://docs.cognee.ai/guides/ontology-support)).                       |
| License                 | Apache-2.0                                                                                                     | Apache-2.0. The README says using Postgres as a graph store is a demo, and that a production-ready version is a licensed product.     |

The README's API is `remember`, `recall`, `improve` and `forget`. With no `LLM_API_KEY`, the `gliner` extra extracts and embeds with local models, and `recall` returns passages instead of a generated answer. The API defaults to multi-tenant mode, so each call needs an authenticated user. `ENABLE_BACKEND_ACCESS_CONTROL=false` is the single-user demo switch.

Claude Code installs from the `topoteretes/cognee-integrations` marketplace. Codex needs hooks enabled before the plugin is added. Cursor, Cline and other MCP clients use the MCP server the README names.

## Where Cognee fits

Cognee fits when the job matches those pages:

- You want a knowledge graph from documents, conversations and code, searched by an agent.
- You want the library in an application, a Docker server, or Cognee Cloud.
- You have an OWL file and you want extracted entities aligned to its classes.
- One Postgres instance should hold the memory layer, and you accept the README's warning that the graph-on-Postgres path is a demo unless you take the licensed build.

## Where ClickHouse Loom fits

ClickHouse Loom fits when coding agents share a deployment you run, and a lesson has to stay attached to a function or file in an indexed repository ([memory linked to code](../use-cases/memory-linked-to-code.md)). The vocabulary agents should share is the [team vocabulary](../features/team-vocabulary.md), not an OWL file. The license is Apache-2.0 ([license](../../LICENSE)).

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [ontology files](../features/ontology-files.md), [license](../../LICENSE)
- Cognee: [README](https://github.com/topoteretes/cognee), [ontology support](https://docs.cognee.ai/guides/ontology-support), [license](https://github.com/topoteretes/cognee/blob/main/LICENSE), [Cognee Cloud](https://docs.cognee.ai/cognee-cloud/overview)
