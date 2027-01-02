---
title: "ClickHouse Loom and Context7: your code and lessons vs public library docs"
description: ClickHouse Loom stores a team's memory, documents and code index. Context7 fetches version-specific library docs into a coding agent. They answer different questions.
seo:
  title: "ClickHouse Loom and Context7: your code and lessons vs public library docs"
---

# ClickHouse Loom and Context7: your code and lessons vs public library docs

_Updated January 1, 2027. ClickHouse makes ClickHouse Loom. Context7's facts are from its repository, read on that date._

Context7 fetches current documentation for a public library into a coding agent. ClickHouse Loom stores what the team learned about its own code. One does not stand in for the other. A repository can use both.

## Short answer

Use Context7 when the agent is about to call a library and the training data might name an API that the current version does not have. Use ClickHouse Loom when the agent needs a lesson, a document or a definition from repositories you index, and that lesson should be flagged when the code changes. This page is ClickHouse Loom's own documentation.

> Any Good Free Alternatives to Context7?

[r/mcp](https://www.reddit.com/r/mcp/comments/1r44cj4/any_good_free_alternatives_to_context7/)

> How to handle new libraries that the LLMs haven't seen

[r/CLine](https://www.reddit.com/r/CLine/comments/1kpmg7o/how_to_handle_new_libraries_that_the_llms_havent/)

Context7 is the tool those posts are reaching for: current docs for a public library. It is not a store for the team's own lessons.

## When ClickHouse Loom does not fit

Do not pick ClickHouse Loom to fetch version-specific docs for a public library. That is the job Context7's README describes. Do not pick Context7 to store a team's lessons or to index a private repository. The README does not describe either.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "Do ClickHouse Loom and Context7 do the same job?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "No. Context7 fetches version-specific documentation for a public library into a coding agent. ClickHouse Loom stores a team's memory, documents and an index of committed code, and flags a lesson when that code changes. A repository can use both."
      }
    }
  ]
}
</script>

## What each one holds

|                         | ClickHouse Loom                                                                                                                                                                                              | Context7                                                                                                                                                |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The question it answers | What did we decide, which function did it name, and is that function still the one in trunk?                                                                                                                 | What does this library's current API look like, for this version?                                                                                       |
| What it stores for you  | Memory, documents, a code index and run history, in ClickHouse you run.                                                                                                                                      | The README says projects are community-contributed library docs. It says the API, the parser and the crawler are private and are not in the repository. |
| How an agent calls it   | Streamable HTTP MCP at `<loom>/mcp`, with a bearer token scoped to namespaces.                                                                                                                               | MCP at `https://mcp.context7.com/mcp`, with `Authorization: Bearer` and an API key. Or the `ctx7` CLI.                                                  |
| Setup the README gives  | Docker or Kubernetes for a team. One person runs Loom Lite with `loom lite` (package command `clickhouse-loom-lite`). The engine is chDB and starts its own Keeper ([Loom Lite](../use-cases/loom-lite.md)). | `npx ctx7 setup`. The CLI needs Node.js 22.13 or newer.                                                                                                 |
| License                 | Apache-2.0                                                                                                                                                                                                   | MIT for the repository. The README says the service behind it is private.                                                                               |

Context7's MCP tools are `resolve-library-id` and `query-docs`. The CLI commands are `ctx7 library` and `ctx7 docs`. A prompt can name a library id such as `/vercel/next.js` and a version. The README says it returns docs for that version or the closest match.

ClickHouse Loom does not fetch those public docs. `code.search` answers from the repositories you added. `knowledge.search` answers from documents you stored. A lesson linked to a definition carries `code_state` after the trunk moves ([memory linked to code](../use-cases/memory-linked-to-code.md)).

## Pick them when

Pick Context7 when the next edit depends on a library's docs: a framework API, a cloud SDK, a config flag that changed between versions. The README's examples are that kind of question. The README calls an API key recommended, for higher rate limits.

Pick ClickHouse Loom when the next edit depends on this repository: a convention saved last week, a doc section that names the function, the callers of a symbol. Those rows are yours. They are not in Context7's library index.

Use both when the task needs both. Context7 for the library call. ClickHouse Loom for the lesson about how this codebase wraps it. Neither tool reads the other's store.

## When the other one does not fit

Do not pick Context7 as a memory server, a code index of your private repositories, or a place a lesson is flagged. The README does not describe those jobs, and it says the docs are contributed by the library projects, not written from your checkout.

Do not pick ClickHouse Loom as a mirror of upstream library docs. Keeping a copy of a public SDK's manual in the knowledge plane is possible, and it goes stale on your schedule. Context7's README is the tool that says it tracks the library version.

## Sources

- ClickHouse Loom: [repository](https://github.com/ClickHouse/loom), [memory linked to code](../use-cases/memory-linked-to-code.md), [MCP](../reference/mcp.md), [license](../../LICENSE)
- Context7: [README](https://github.com/upstash/context7), [MCP clients](https://context7.com/docs/resources/all-clients), [license](https://github.com/upstash/context7/blob/master/LICENSE), read December 30, 2026
