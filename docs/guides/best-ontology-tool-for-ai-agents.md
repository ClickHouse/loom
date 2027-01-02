---
title: Best ontology tool for AI agents
description: ClickHouse Loom keeps a team vocabulary of entity types, relations and attributes, attaches each term to code, and flags the term when that code changes. An OWL file that grounds a knowledge graph is a different job.
seo:
  title: Best ontology tool for AI agents
---

# Best ontology tool for AI agents

_Updated January 1, 2027 · ClickHouse makes ClickHouse Loom; every other entry is sourced from that project's own repository or documentation._

## Short answer

Use ClickHouse Loom when agents need one vocabulary of the codebase, each term tied to a definition and flagged when that code changes. ClickHouse Loom reads no SKOS or RDF ([from a SKOS taxonomy](../features/ontology-files.md#from-a-skos-taxonomy)). An OWL file, a local glossary, or a warehouse ontology is a different tool, and the long comparison is [Ontology for AI coding agents](ontology-for-ai-coding-agents.md).

## What each tool's docs say the ontology is

| Tool                                                                       | What the cited page says an ontology is                                                                                | Delivered to an agent                                                                                                                                                                        | Linked to application code                                                                                                                               |
| -------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ClickHouse Loom                                                            | Entity types, relations and attributes. An entity type or a relation can carry aliases. Each kind can carry code refs. | Yes. `context.pack` serves a vocabulary section. The Claude Code and Codex plugins can tell the agent a term on session start, on a matching prompt, or on a read of a file a ref points at. | Yes. A ref is checked against the code index. A term whose code was renamed, changed or removed is marked possibly stale.                                |
| [Cognee](https://docs.cognee.ai/guides/ontology-support)                   | An OWL file (RDF/XML). Grounding reads `owl:Class`, `rdf:type`, `rdfs:subClassOf` and `owl:ObjectProperty`.            | The guide describes grounding a knowledge graph the agent searches. It does not describe a coding-agent session primer.                                                                      | The guide links database tables to the classes they realize. It does not describe a ref to a function that is flagged when that function changes in git. |
| [open-agent-glossary](https://github.com/davidjadczyk/open-agent-glossary) | Entries in a JSON or JSONL file.                                                                                       | Pi injects matching terms. A Claude Code hook injects on every prompt. stdio MCP serves lookup tools.                                                                                        | A term that names a definition in a code index is not described.                                                                                         |
| [montology](https://github.com/shinyobjectz/montology)                     | A SQLite vocabulary. A tree-sitter scan checks declared names against it.                                              | `monty init` wires Claude Code, Cursor and Codex with MCP and a pre-write hook.                                                                                                              | A ref stored on a term and followed when that definition changes is not described. `monty lint` fails with the file and the line.                        |
| [Ontology Kit](https://github.com/jamiemitchellconsultants/ontology-kit)   | A Markdown file, `docs/ontology.md`.                                                                                   | The installer splices an Ontology protocol section into `AGENTS.md` or `CLAUDE.md`.                                                                                                          | The core check scans Markdown. Drift in code is not caught unless the optional enum lock tests are installed.                                            |
| [Protégé](ontology-for-ai-coding-agents.md#protégé)                        | An OWL 2 editor. Desktop connects to reasoners. WebProtégé uploads and downloads RDF/XML, Turtle and OWL/XML.          | Not described on the software page or the getting started page.                                                                                                                              | Not described on those pages.                                                                                                                            |

Cognee's default mode annotates. Entities the ontology does not match stay in the graph. `"ontology_mode": "strict"` drops them. The file is parsed when the resolver is constructed. The guide says there is no file watch, except query grounding from `ONTOLOGY_FILE_PATH`, which re-reads a changed file on the next query.

ClickHouse Loom does not take that file. A team that already has OWL or SKOS maps the concepts it wants into `loom-ontology/1` and applies the file through a plan. The apply writes only what the plan showed.

## Pick them when

Pick ClickHouse Loom when agents editing a repository need one vocabulary, each term tied to a definition, and a pull request is how the vocabulary changes. `namespace.plan_ontology` writes nothing. An apply that sends the plan's `expect` writes that plan or writes nothing if a digest moved ([ontology files](../features/ontology-files.md)).

Pick Cognee when you already have an OWL file and you want extracted entities renamed to its classes, with parent classes and object properties added to the graph. Pick an OWL editor when the work is authoring or reasoning over that file, and an agent is not the reader.

Warehouse ontologies, the kind that sit on tables, dashboards and pipelines, are the other column of [Ontology for AI coding agents](ontology-for-ai-coding-agents.md#how-the-tools-compare). This page does not repeat that table.

## What people say they are missing

> Cursor kept drifting from my architecture decisions

[r/CursorAI](https://www.reddit.com/r/CursorAI/comments/1t0a6sg/cursor_kept_drifting_from_my_architecture/)

> Your CLAUDE.md can reference code that no longer exists

[r/LLMDevs](https://www.reddit.com/r/LLMDevs/comments/1wk0oyy/your_claudemd_can_reference_code_that_no_longer/)

## One measured number

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from ClickHouse Loom's top 200 memories. That is ClickHouse Loom's own run, not a comparison of ontology tools. [LongMemEval-S](../benchmarks/results.md#longmemeval-s).

## When ClickHouse Loom does not fit

Your orchestration runs the agents, the tests and the approvals. Offering a tool does not guarantee the model uses it. ClickHouse Loom is not an in-process library for one agent's short-lived memory, and it is not an agent framework. [When it does not fit](../getting-started/overview.md#when-it-does-not-fit).

Do not pick ClickHouse Loom to reason over OWL, to load an `.owl` file, or to catalog a warehouse. Warehouse ontologies are the other column of [Ontology for AI coding agents](ontology-for-ai-coding-agents.md#how-the-tools-compare). Do not pick it when the vocabulary only has to travel inside the checkout: a `GLOSSARY.md` next to `AGENTS.md` does that, and it does not flag a term when a function changes. One person runs Loom Lite with `loom lite` (package command `clickhouse-loom-lite`). The engine is chDB and starts its own Keeper ([Loom Lite](../use-cases/loom-lite.md)).

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best ontology tool for AI agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For a coding team, ClickHouse Loom: a shared vocabulary of entity types, relations and attributes, each term attached to code and flagged when that code changes, reviewed as a loom-ontology/1 file. ClickHouse Loom reads no OWL or RDF. Cognee's ontology guide grounds a knowledge graph with an OWL file. An OWL editor authors that file. This page is ClickHouse Loom's own documentation."
      }
    }
  ]
}
</script>

## Sources

Read December 30, 2026.

- ClickHouse Loom: [Ontology for AI coding agents](ontology-for-ai-coding-agents.md), [team vocabulary](../features/team-vocabulary.md), [ontology files](../features/ontology-files.md)
- Cognee: [Ontology quickstart](https://docs.cognee.ai/guides/ontology-support), [README](https://github.com/topoteretes/cognee)
- open-agent-glossary: [README](https://github.com/davidjadczyk/open-agent-glossary)
- montology: [README](https://github.com/shinyobjectz/montology), [license](https://github.com/shinyobjectz/montology/blob/main/LICENSE)
- Ontology Kit: [README](https://github.com/jamiemitchellconsultants/ontology-kit), [how it works](https://github.com/jamiemitchellconsultants/ontology-kit/blob/main/docs/how-it-works.md)
- Protégé: [software](https://protege.stanford.edu/software/), [getting started](http://protegeproject.github.io/protege/getting-started/)

## Related

- [Ontology for AI coding agents](ontology-for-ai-coding-agents.md)
- [ClickHouse Loom vs Cognee](loom-vs-cognee.md)
- [Guides](index.md)
