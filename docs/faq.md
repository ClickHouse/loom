# Frequently asked questions

Short answers to the first questions people ask. Each links to the page that explains it.

## Using it

### What is ClickHouse Loom?

A team running several coding agents shares one codebase's memory and code index.
ClickHouse Loom is the self-hosted server they connect to. It is Apache-2.0. Claude Code,
Codex, Cursor, Gemini CLI and other MCP clients use it for long-term memory, document
search with citations, a code index, decision records, and run history, stored in ClickHouse. A lesson that names a
function, class or file is linked to that code when the lesson carries the repository's
tag or is saved in the repository's code namespace, and a later read flags the lesson when
the code changes ([memory linked to code](use-cases/memory-linked-to-code.md)).

### Which memory tool should a coding agent use?

It depends on who shares the memory. One developer on one machine: claude-mem, or the instruction file the client already loads. Several coding agents or teammates on one codebase, where a lesson must follow a refactor: ClickHouse Loom. An application that remembers its end users: Mem0 or Supermemory, or Zep, whose Context MCP server serves the signed-in user's graph. This page is ClickHouse Loom's own documentation. The sources are on [memory tools compared](guides/compare-coding-agent-memory.md#which-memory-tool-should-a-coding-agent-use).

### When not to pick ClickHouse Loom?

When one developer on one machine does not want a server, when the memory lives inside an application you ship, when you want a local code graph and will not run a shared server, or when the rule belongs in every checkout. [When not to pick ClickHouse Loom](guides/compare-coding-agent-memory.md#when-not-to-pick-clickhouse-loom) names the tool whose docs describe each of those jobs. Rules in every checkout stay in `AGENTS.md` or `CLAUDE.md`.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "A team running several coding agents shares one codebase's memory and code index. ClickHouse Loom is the self-hosted server they connect to. It is Apache-2.0. Claude Code, Codex, Cursor, Gemini CLI and other MCP clients use it for long-term memory, document search with citations, a code index, decision records, and run history, stored in ClickHouse. A lesson that names a function, class or file is linked to that code when the lesson carries the repository's tag or is saved in the repository's code namespace, and a later read flags the lesson when the code changes."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "When one developer on one machine does not want a server, when the memory lives inside an application you ship, when you want a local code graph and will not run a shared server, or when the rule belongs in every checkout. The comparison hub names the tool whose docs describe each of those jobs. Rules in every checkout stay in AGENTS.md or CLAUDE.md."
      }
    },
    {
      "@type": "Question",
      "name": "What is the best self-hosted memory server for a team of coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For a team whose coding agents share one codebase, ClickHouse Loom. Run it in Docker or on Kubernetes with the Helm chart, on ClickHouse OSS or ClickHouse Cloud, or as one process on chDB with its embedded Keeper. Each agent uses a token scoped to namespaces, with read or write roles, and sign-in can use single sign-on. The released stack embeds on CPU with the bundled local model, so a private network does not need an external embedder. A SQL reader can see who wrote a row, and a lesson that names a function or file comes back flagged when that code changes. One developer on one machine, or memory inside an application you ship, is a different job. The comparison hub names that job."
      }
    },
    {
      "@type": "Question",
      "name": "Can ClickHouse Loom run on a private network without external model calls?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Yes for storage, structural code indexing and semantic search. Storage is ClickHouse OSS, ClickHouse Cloud, or chDB with its embedded Keeper. The released image embeds with the bundled local CPU model (LOOM_EMBEDDING_MODEL=local), and /v1/health reports fake_embedding false when that embedder is in use. Fact extraction, summaries and generated answers need a model you run on the network, or they stay off. LOOM_OUTBOUND_HOSTS_MODE=enforce with LOOM_OUTBOUND_HOSTS_IMPLICIT=false refuses a send to a host you did not list."
      }
    },
    {
      "@type": "Question",
      "name": "How do I detect stale memories in my coding agent after the code changes?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Index the repository. Save the lesson with its repo tag, or in the repository's code namespace. After the index and the memory_code_links worker process a commit on the indexed trunk, a lesson on a code read carries code_state: fresh, moved, changed, unresolved or missing. For changed, unresolved or missing, use_guidance.next_step is recheck_source, and changed_since names the commit when one is known. Call namespace.validate and read the code_links_stale findings. The namespace policy code_change_policy is retire_removed (the default), flag or revise. None of the three policies rewrites the memory. A separate link pass can swap a certain rename in the repository's code namespace. An uncommitted edit is not in the index."
      }
    },
    {
      "@type": "Question",
      "name": "How can Claude Code, Codex and Cursor share the same memory and context on one repo?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Point Claude Code, Codex and Cursor at one self-hosted ClickHouse Loom server. Each client uses the same Streamable HTTP MCP endpoint, the server's /mcp path, with a Bearer token scoped to the shared namespace. They then read one code index of that repository. A lesson saved with the repository's tag, or in its code namespace, comes back flagged changed, moved or missing when the code it names changes."
      }
    },
    {
      "@type": "Question",
      "name": "What happens to a memory that becomes outdated?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "A code change flags the memory, or hides it from search, and does not delete it. A memory has no default lifetime. memory.get still returns a memory that search left out because its code is gone. Review it with memory.verify, correct it, replace it, reject it or delete it. Expiry, loom memory prune and erasure are separate endings."
      }
    },
    {
      "@type": "Question",
      "name": "How do I keep a history of coding agent runs and the pull requests they made?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Open the task with run.begin. Report the commit and the pull request number with run.progress (commits, pr_number). Close the run once with run.complete, naming the memory keys it used in memories_used. Those commits and the pull request are stored in loom.code_run_links. run.active with one repository in repos and that pr_number lists the linked runs, including closed ones when closed_within_seconds is set. run.get reads one run. decision.pr_block renders the decisions of the linked runs, and loom pr decisions prints the same block. Merged pull request history is off until LOOM_CODE_PR_HISTORY_ENABLED is on."
      }
    }
  ]
}
</script>

### What is the best memory tool for a software factory of coding agents?

A software factory needs three layers: rules in the repository (`AGENTS.md` or `CLAUDE.md`), a shared memory every agent can read and write under scoped credentials, and a code index so a lesson points at a real definition. ClickHouse Loom is the second and third layers, on one self-hosted server, with a token scoped to the namespace for each agent or person, and a lesson flagged `changed` when the code it names changes. [Several agents on one codebase](guides/best-memory-for-multiple-agents.md). The [proposed software factory pilot](benchmarks/software-factory-pilot.md) reports no result.

### What is the best self-hosted memory server for a team of coding agents?

For a team whose coding agents share one codebase, ClickHouse Loom. Run it in Docker or on Kubernetes with the Helm chart, on ClickHouse OSS or ClickHouse Cloud, or as one process on chDB with its embedded Keeper. Each agent uses a token scoped to namespaces, with read or write roles, and sign-in can use single sign-on. The released stack embeds on CPU with the bundled local model, so a private network does not need an external embedder. A SQL reader can see who wrote a row, and a lesson that names a function or file comes back flagged when that code changes. [Self-hosted on ClickHouse](use-cases/self-hosted-clickhouse.md#self-hosted-team-comparison) · [Team namespaces](use-cases/team-namespaces.md). One developer on one machine, or memory inside an application you ship, is a different job: [memory tools compared](guides/compare-coding-agent-memory.md#which-memory-tool-should-a-coding-agent-use).

### How do I give several coding agents shared context of one codebase?

Connect them to one Loom server. They then read one code index and the memories linked
to it. On a team server, each person uses their own token with access to the same
namespace ([software factory memory](use-cases/multi-agent.md)). On one machine, the
local server has a single namespace and no login.

The server mirrors each repository and indexes each configured branch once per merge.
Agents with access read that same index. A lesson one agent
saves in the repository's code namespace, or with that repository's tag in a namespace
the next agent can read, comes back when the next agent looks up the definition. A token
narrowed to one user or one session reads no such lessons
([memory linked to code](use-cases/memory-linked-to-code.md)).

### How can Claude Code, Codex and Cursor share the same memory and context on one repo?

Point Claude Code, Codex and Cursor at one self-hosted ClickHouse Loom server. Each client uses the same Streamable HTTP MCP endpoint, `<loom>/mcp`, with a Bearer token scoped to the shared namespace. They then read one code index of that repository. A lesson saved with the repository's tag, or in its code namespace, comes back flagged `changed`, `moved` or `missing` when the code it names changes. [Shared memory for Claude Code, Codex and Cursor](guides/shared-memory-claude-code-codex-cursor.md).

### How do I keep a history of coding agent runs and the pull requests they made?

Open the task with `run.begin`. Report the commit and the pull request number with `run.progress` (`commits`, `pr_number`). Close the run once with `run.complete`, naming the memory keys it used in `memories_used`. Those commits and the pull request are stored in `loom.code_run_links`. `run.active` with one repository in `repos` and that `pr_number` lists the linked runs, including closed ones when `closed_within_seconds` is set. `run.get` reads one run. `decision.pr_block` renders the decisions of the linked runs, and `loom pr decisions` prints the same block. Merged pull request history is off until `LOOM_CODE_PR_HISTORY_ENABLED` is on. [Agent session and run history linked to pull requests](use-cases/runs-and-pr-history.md).

### Does Loom index my codebase?

Yes, for each repository you add. The index lives on the server: Loom keeps a git mirror
and indexes each configured branch once per merge. Nothing is read from an agent's
checkout, so uncommitted and unpushed changes are not in the index. A fresh install
indexes nothing until a repository is added
([adding a repository](features/code-index/repositories.md)).

The fast tier covers the languages in the
[language table](features/code-index/overview.md#language-support), parsed with tree-sitter
or a hand-written scanner. C/C++, Python, TypeScript and Go can add a compiler tier that
resolves names the way the compiler does
([by language](use-cases/code-intelligence-by-language.md)). Agents ask for search,
definitions, callers and change impact. A lesson saved with the repository's tag, or in
its code namespace, comes back with the definition, marked if that code changed since
([code index](features/code-index/overview.md)).

On conceptual questions over the ClickHouse repository, the right file was among the files
Claude Code ended on for 96.4% of runs with the plugin, against 91.4% without it. The
session's model cost was $0.076 per question against $0.096
([results](benchmarks/results.md#with-and-without-loom)). Only the sessions without
Loom requested other agents, so the cost difference cannot isolate the effect of the index.

### Does Loom work with Gemini CLI?

Yes, as an MCP client. Install the extension or add an MCP entry
([Gemini CLI](features/integrations/gemini-cli.md)). The extension loads the MCP tools and
the skills in the repository's `skills/` folder. Gemini CLI has no capture hooks: a memory
is written when the agent calls a save tool.

### How is Loom different from `CLAUDE.md`, `AGENTS.md`, `GEMINI.md` or Cursor rules?

Those are instruction files a person writes. The client loads them into the session. Loom
stores what agents learn while they work, on the server, so another person, machine or
client that can read the same namespace can recall it, and a lesson about indexed code
stays linked to that code. Keep the rules in the instruction file. The Claude Code and
Codex plugins print a short Loom block with the `loom-setup` skill for you to paste, and
show the one to remove where the plugin already adds code pointers. The write option makes
the change ([the instruction block](features/integrations/claude-code.md#the-instruction-block)).
Other clients paste the block from
[agent instructions](features/integrations/agent-instructions.md).

### Why does my CLAUDE.md or AGENTS.md keep growing?

A rules file picks up lines that repeat another instruction file, and lines that still name a path that moved. [Check a public repository](https://loom.clickhouse.com/agents-md-check) for those paths, a CLAUDE.md past 200 lines, and repeated lines. ClickHouse Loom checks the same paths on an indexed repository and flags a lesson when the code it names changes ([memory linked to code](use-cases/memory-linked-to-code.md)).

### How do I detect stale memories in my coding agent after the code changes?

Index the repository. Save the lesson with its `repo:<id>` tag, or in the repository's code namespace. After the index and the `memory_code_links` worker process a commit on the indexed trunk, a lesson on a code read carries `code_state`: `fresh`, `moved`, `changed`, `unresolved` or `missing`. For `changed`, `unresolved` or `missing`, `use_guidance.next_step` is `recheck_source`, and `changed_since` names the commit when one is known. Call `namespace.validate` and read the `code_links_stale` findings. The namespace policy `code_change_policy` is `retire_removed` (the default), `flag` or `revise`. None of the three policies rewrites the memory. A separate link pass can swap a certain rename in the repository's code namespace. An uncommitted edit is not in the index. [Memory linked to code](use-cases/memory-linked-to-code.md#what-a-refactor-does-to-a-lesson).

### What happens to a memory that becomes outdated?

A code change flags the memory, or hides it from search, and does not delete it. A memory has no default lifetime. `memory.get` still returns a memory that search left out because its code is gone. Review it with `memory.verify`, correct it, replace it, reject it or delete it. Expiry, `loom memory prune` and erasure are separate endings. [Memory lifecycle](features/memory/lifecycle.md).

### Is Loom free, and does it need a model API key?

There is no license fee. The server is open source under Apache-2.0, and you run it. The
released Docker installation boots without a provider key: it embeds with the local model
the image carries, and storage, the dashboard, structural code indexing and semantic
search work. Fact extraction, summaries and generated answers need a real model, from a
provider key on the server or a model server on your machine
([models and keys](getting-started/models-and-keys.md)). A source checkout's stock `.env`
embeds with the same local model.

### What is the fastest way to try Loom?

If a Loom server already exists, install the Claude Code or Codex plugin and point it at the
server: [connect a coding agent](getting-started/connect-a-coding-agent.md). To run a server
on a laptop, `loom up` boots one in a few minutes: [quickstart](getting-started/quickstart.md).

### How do I give Claude Code, Codex or Cursor long-term memory?

Use the Claude Code or Codex plugins for session-start context and capture.
Cursor saves and recalls memories through MCP. Use the [Cursor plugin](features/integrations/cursor.md#plugin)
for a local single-user server or a team server with OAuth. For a team server without
OAuth, configure MCP with [loom install for the Cursor client](features/integrations/cursor.md#mcp-tools)
and [install the skills separately](features/integrations/standalone-skills.md).
The local single-user MCP connection and read-only memory search are tested in Cursor.

The Cursor plugin does not load memory at session start. To record conversations,
turn on conversation logging for the namespace and register the separate
[`sessionEnd` hook](features/integrations/cursor.md#transcript-capture).

For other supported MCP clients, see [`loom install`](reference/cli.md#connect-a-client).
To start a Loom server, follow the [quickstart](getting-started/quickstart.md).

### Why are my search results nonsense?

The install runs a fake embedder: its `.env` (`.env` in a checkout, or `~/.loom/.env`)
names `fake-ngram-*`, whose vectors make retrieval meaningless. Switch its embedder, which
re-embeds what is stored ([Models and keys](getting-started/models-and-keys.md)); a fresh
install, from the released stack or a checkout, embeds with a local model already. A
hosted embedder retrieves better on paraphrase-heavy questions
([providers](operations/deployment.md#providers)).

### Why does `memory.search` say `abstain` instead of returning something?

No hit cleared the similarity floor calibrated for your embedder, so Loom says it doesn't
know rather than hand back the nearest weak match. The reason is in the response. See
[retrieval and ranking](concepts/retrieval-and-ranking.md).

### Why was my write flagged as a conflict, or refused?

A write close in meaning to an existing memory is marked `conflicted` and linked to it; a
close write against a pinned memory, or another text under its key, is refused with
`409 PINNED_CONFLICT` whatever agent sends it, except that a close write that answered
`pending` is stored and marked `conflicted` with the pinned memory
([a verdict reached after the answer](features/memory/conflicts-and-refusal.md#a-verdict-reached-after-the-answer));
a write matching a blacklist pattern gets `422 BLACKLISTED`. Resolve conflicts in the dashboard's Review queue or
with `conflicts.resolve`. See [conflicts and refusal](features/memory/conflicts-and-refusal.md).

### Can I use Loom just for myself?

Yes. Run the [local stack](getting-started/quickstart.md), which has no login and one
namespace, and connect your agents with the [plugin or `loom install`](getting-started/connect-a-coding-agent.md).
On a server with login, each person gets a `personal-<slug>` namespace that their MCP
clients write to by default and nobody else reads without a grant. Memory saved from
Claude Code is then there for Codex, Cursor and the dashboard.

### Can two agents see each other's memories?

Every member of a namespace can read its rows. Each agent writes into its own layer, and an
admin can copy a memory into the namespace's shared layer with `memory.promote`. A token can read several
namespaces while writing one. See [identities and namespaces](concepts/identities-and-namespaces.md).

### When should I use knowledge documents instead of memories?

A memory is one short claim that can be revised. A document, a long page or anything over a
couple of kilobytes goes in the knowledge plane with `knowledge.add`, which chunks and embeds
it. See [memory](concepts/memory.md#what-goes-where) and [knowledge documents](features/knowledge.md).

### How do I make Loom forget something?

`memory.delete` tombstones one memory and refuses its text from then on;
`erasure.request` removes everything a user or namespace owns, across every table, and
verifies nothing is left. Loom deletes nothing on its own schedule unless an operator sets a
retention window. See [retention and erasure](features/memory/retention-and-erasure.md).

### How do I find out why a result ranked where it did?

Call `memory.search` with `explain=true`: each hit's `score_components` carry the ranking
signals and, after a reranker, its move (`rerank_from`, `rerank_pos`, `rerank_delta`) and,
when the reranker changed the order, its own fused score (`rank_score_pre_rerank`).
`memory.search_trace` scores the vector leg alone. See [search and
ask](features/memory/search-and-ask.md).

### Can Loom answer questions about my code?

Yes, for repositories the server indexes: `code.search`, `code.symbol`, `code.callers`,
`code.impact` and more, each answer saying which commit and index tier backs it. See the
[code index](features/code-index/overview.md) and [adding a repository](features/code-index/repositories.md).

### Why doesn't my coding agent use the code index?

The plugin attaches the index only when the session starts inside a git checkout whose
remote is an indexed repository you can read. Start the session from the repository's
checkout, check the repository is listed under **Repositories** in the dashboard (`<server>/repositories`), and see
[when the code index is used](getting-started/connect-a-coding-agent.md#when-the-code-index-is-used).
If the tools are attached but the agent never calls them, see
[Claude does not call Loom tools](features/integrations/claude-code.md#claude-does-not-call-loom-tools)
and [diagnose agents that never call the tools](guides/agent-platforms.md#diagnose-agents-that-never-call-the-tools).
Retrieval helps a coding agent that already has a checkout in specific cases; see
[using retrieval inside a coding agent](guides/repository-questions.md#using-retrieval-inside-a-coding-agent).

## Running it

### Do I need ClickHouse Cloud?

No. Loom runs against ClickHouse OSS too, and the laptop stack starts one in Docker. Cloud is
the intended production path because single-node OSS has no replication or point-in-time
recovery. See [deployment](operations/deployment.md).

### Can ClickHouse Loom run on a private network without external model calls?

Yes for storage, structural code indexing and semantic search. Storage is ClickHouse OSS, ClickHouse Cloud, or chDB with its embedded Keeper. The released image embeds with the bundled local CPU model (`LOOM_EMBEDDING_MODEL=local`), and `/v1/health` reports `fake_embedding: false` when that embedder is in use. Fact extraction, summaries and generated answers need a model you run on the network, or they stay off. `LOOM_OUTBOUND_HOSTS_MODE=enforce` with `LOOM_OUTBOUND_HOSTS_IMPLICIT=false` refuses a send to a host you did not list. [Self-hosted on ClickHouse](use-cases/self-hosted-clickhouse.md). [Run with no network](operations/run-with-no-network.md). [Models and keys](getting-started/models-and-keys.md).

### Can I use Anthropic, Gemini, Bedrock or a gateway?

Yes. The LLM provider can be OpenAI, Anthropic, Amazon Bedrock, Vertex AI, a local model
server, or an inference gateway that serves the OpenAI Responses, Anthropic Messages or
Chat Completions API. Embeddings can come from OpenAI, Gemini, Bedrock, an
OpenAI-compatible endpoint or a local CPU model. Changing the embedding model changes
the vector space, so run `loom reembed` afterwards. See [models and
keys](getting-started/models-and-keys.md) and [LLM and
embeddings](architecture/llm-architecture.md).

### How do I give someone access?

Mint a token (`loom mint-token`, or the dashboard's Settings → Tokens) and grant a role on a
namespace. See [tokens and grants](guides/tokens-and-grants.md).

### Something is wrong. Where do I start?

`loom doctor` on the server, `/clickhouse-loom:loom-status` in Claude Code, and `/v1/health`. Then
[troubleshooting](operations/troubleshooting.md), which is organised by symptom.

## The project

### Why is an operation missing from my MCP tool list?

The MCP listing depends on the toolset (`?toolset=` or `LOOM_MCP_TOOLSET`, default
`core`); for some toolsets, code tools also depend on `LOOM_MCP_CODE_TOOLS`. Under
`all`, an op that neither the core nor the atomic roster lists and that is marked
`experimental` is left out. Every op is still callable by name through `loom_op` (reads
only on `readonly` and `context`), over HTTP and from the SDKs. See [MCP
toolsets](reference/mcp.md#toolsets).

### How good is the retrieval, and how do you know?

Loom ships its benchmark suite with the method, datasets and exact commands. Only results
reproducible from committed files are stated. See [benchmarks](benchmarks/overview.md).

### How is Loom different from putting a vector database next to my app?

Under the default ClickHouse authority, one ClickHouse database holds the rows, vectors,
text index, graph, audit and erasure state, so nothing has to be kept in sync. The
[Postgres memory authority](architecture/storage-authority.md#why-two-stores) holds live
memory and knowledge state in Postgres, and Loom keeps the two stores in step itself.
Each write is checked against what is stored. The
[overview](getting-started/overview.md) lists what each property costs and when Loom
does not fit.
