---
title: Best internal docs linked to code for coding agents
description: Compare ClickHouse Loom with Repowise, ctxpipe, doc0, Falconer, Dosu, Swimm, Mintlify, GitBook and repository Markdown for internal engineering docs that coding agents and software factories keep linked to code.
seo:
  title: Best internal docs linked to code for coding agents
---

# Best internal docs linked to code for coding agents

_Updated December 30, 2026 · ClickHouse makes ClickHouse Loom; every other entry is sourced from that project's own repository or documentation._

ClickHouse Loom is the tool for a software factory whose AI coding agents read internal engineering docs that stay attached to the functions and files they describe. A trunk commit flags the section. The same server holds the code graph and the team's memory.

## Short answer

What is the best tool for internal docs linked to code for coding agents? For a team whose coding agents share one codebase, ClickHouse Loom. It is open source (Apache-2.0) and self-hosted. Index the repository, then anchor Markdown, runbooks or specs to symbols and files. The `code_doc_anchors` worker (`LOOM_CODE_DOC_ANCHORS_ENABLED`, on by default) marks a section `changed`, `moved`, `unresolved` or `missing` when a trunk commit changes, moves or deletes that code, and search, reads and the pre-edit file hook carry that state. Lessons live on the same server, linked to the same symbols. One person on one machine would run that server without Docker. `clickhouse-loom-lite` is not on PyPI yet, so use the [Docker installer](../getting-started/quickstart.md). The engine is chDB with its embedded Keeper.

Pick another tool when its docs describe the job. A public customer-facing API site is Mintlify or GitBook. A rule that only has to travel with the checkout is `AGENTS.md` or `CLAUDE.md`. This page is ClickHouse Loom's own documentation. ClickHouse makes ClickHouse Loom. Every other entry is sourced from that project's own docs.

The steps for anchors, confirmation and the file hook are in [Keep engineering docs in sync with code](keep-docs-in-sync-with-code.md). Search over those documents, apart from the symbol link, is [internal docs search](../use-cases/document-search.md).

## How the tools compare

A cell is filled from that project's repository or docs, with the link. **Symbol-level code linking** means a doc names a definition, and a later read can tell that definition moved, changed or is gone. **Commit staleness** means a commit or merged change is what marks or updates the doc, not a person remembering to edit it. **Shared code graph** means more than one coding agent can query definitions and callers from one index. **Team memory** means lessons or decisions that several agents read and write, not only the doc pages. **Solo local setup** means one person can run it on one machine.

| Tool                                          | Self-hosting                                                                                                                                                                                                                                                                                                                  | Symbol-level code linking                                                                                                                                                                                                                                                | Commit staleness                                                                                                                                                                                                                                                | Shared code graph                                                                                                                                                                                      | Team memory                                                                                                                                                                                             | Solo local setup                                                                                                                                                               |
| --------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| ClickHouse Loom                               | Apache-2.0 server you run, including ClickHouse Cloud ([deployment](../operations/deployment.md))                                                                                                                                                                                                                             | Automatic backtick anchors, frontmatter and `loom:covers` resolve to indexed definitions ([code anchors](../features/knowledge.md#code-anchors))                                                                                                                         | `code_doc_anchors` marks the section on a trunk commit ([living documents](../features/living-documents.md))                                                                                                                                                    | Definitions, callers and impact for the repositories you add ([code index](../use-cases/code-intelligence.md))                                                                                         | Lessons on the same server, flagged when the code they name changes ([memory linked to code](../use-cases/memory-linked-to-code.md))                                                                    | `pip install clickhouse-loom-lite`, then `loom lite`, on chDB with its embedded Keeper ([Loom Lite](../use-cases/loom-lite.md))                                                |
| [Repowise](#repowise)                         | Open source on your machine (`pip install repowise`, AGPL-3.0), a commercial VPC, or hosted ([README](https://github.com/repowise-dev/repowise))                                                                                                                                                                              | Decisions tie to the files and symbols they govern. Doc drift lists a Markdown reference to a file or symbol the tree no longer has ([README](https://github.com/repowise-dev/repowise))                                                                                 | Decisions are flagged stale when governed files move forward. Generated docs update after each commit. Doc drift reports references the tree no longer has ([README](https://github.com/repowise-dev/repowise))                                                 | A call graph built from the checkout. Hosted workspaces on repowise.dev ([README](https://github.com/repowise-dev/repowise))                                                                           | Decisions mined from ADRs, comments, commits, pull requests and, when you turn it on, local agent sessions ([README](https://github.com/repowise-dev/repowise))                                         | `uv tool install repowise` or `pip install repowise` indexes the checkout on that machine ([README](https://github.com/repowise-dev/repowise))                                 |
| [ctxpipe](#ctxpipe)                           | MIT core on Docker Compose or AWS CDK. Hosted ctxpipe runs the same core ([self-hosting](https://docs.ctxpipe.ai/docs/self-hosting))                                                                                                                                                                                          | `find_symbol` returns definitions, references, callers and callees. Extracted knowledge links back to the code ([agent tools](https://docs.ctxpipe.ai/docs/mcp/use-from-your-agent), [linked repositories](https://docs.ctxpipe.ai/docs/workspaces/linked-repositories)) | Indexing runs again when the linked branch or tag changes. The README says a fact expires when the code no longer backs it ([README](https://github.com/ctxpipe-ai/ctxpipe))                                                                                    | Code navigation over linked repositories, plus a knowledge graph of the Workspace ([linked repositories](https://docs.ctxpipe.ai/docs/workspaces/linked-repositories))                                 | A Workspace is a git repository of team knowledge. Each member of the organization can open it ([workspaces](https://docs.ctxpipe.ai/docs/workspaces))                                                  | Docker Compose is the one-host path. A single process with no containers is not described on the self-hosting page ([self-hosting](https://docs.ctxpipe.ai/docs/self-hosting)) |
| [doc0](#doc0)                                 | Not described. The service is hosted ([terms](https://www.doc0.dev/terms))                                                                                                                                                                                                                                                    | Pages list the files and lines they were written from. Function and class names are checked against the map ([home](https://www.doc0.dev/))                                                                                                                              | For an indexed repository, a push updates the pages the change touches ([home](https://www.doc0.dev/))                                                                                                                                                          | A map of functions, calls and imports, with symbol context and impact when graph access is on ([llms.txt](https://www.doc0.dev/llms.txt))                                                              | A shared lesson store is not described. A project can have members on the hosted plans ([home](https://www.doc0.dev/))                                                                                  | A local server is not described. You connect a GitHub repository to the hosted service ([home](https://www.doc0.dev/))                                                         |
| [Falconer](#falconer)                         | Self-hosted in your AWS account or GCP project, or Falconer's hosted deployment ([on-prem](https://falconer.com/docs/deploy-falconer-on-prem/))                                                                                                                                                                               | Auto-update finds documents a merged pull request affects. A section you anchor to one symbol, left in place and only marked, is not described ([auto-update](https://falconer.com/docs/update/auto-update-docs/))                                                       | A merged pull request proposes or applies edits to opted-in documents. Knowledge Health also reports code drift ([auto-update](https://falconer.com/docs/update/auto-update-docs/), [Knowledge Health](https://falconer.com/docs/knowledge-health/overview.md)) | A knowledge graph of documents, code, people and entities is documented. A symbol call graph is not described on that page ([how it works](https://falconer.com/docs/get-started/how-falconer-works/)) | Shared Spaces for the organization, plus documents Falcon writes from connected sources ([how it works](https://falconer.com/docs/get-started/how-falconer-works/))                                     | A one-process install with no account is not described. The quickstart connects GitHub to Falconer ([quickstart](https://falconer.com/docs/quickstart/))                       |
| [Dosu](#dosu)                                 | Managed by default. Self-hosting is offered for enterprise customers, and a container trial runs in your environment ([pricing](https://dosu.dev/pricing), [container trial](https://dosu.dev/blog/october-2026-dosu-drop))                                                                                                   | A pull request is matched to published Documents. A symbol anchor on a section is not described ([Self-Documenting PRs](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/b5e67bd4-af8c-4551-ae16-3dee1ba09fd5))                                       | A Monitor reviews pull requests and proposes documentation updates, then publishes accepted updates on merge ([Self-Documenting PRs](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/b5e67bd4-af8c-4551-ae16-3dee1ba09fd5))                 | A shared symbol graph is not described in the pages cited                                                                                                                                              | Documents, Topics, notes and approved answers that coding agents read and write ([Dosu docs](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/fa7df67b-bdc4-4946-907b-6164cd73c49e)) | The CLI configures a client against the hosted server. A local engine is not described ([pricing](https://dosu.dev/pricing))                                                   |
| [Swimm](#swimm)                               | Local Mode keeps code and documents on your network. On-premises deployment with self-hosted git is documented ([home](https://swimm.io/))                                                                                                                                                                                    | Live snippets and tokens inside `.swm` files track the code they quote. The algorithm is described as language-agnostic, not as a compiler symbol index ([Auto-sync](https://swimm.io/blog/how-does-swimm-s-auto-sync-feature-work))                                     | Auto-sync runs on every pull request, updates a snippet it can verify, and asks for review when it cannot ([GitHub app](https://swimm.io/blog/keeping-internal-docs-up-to-date-always-with-the-swimm-github-app))                                               | A shared code graph for coding agents is not described                                                                                                                                                 | Documents sync through git as `.swm` files. A lesson store is not described ([FAQ](https://swimm.io/blog/get-started-with-swimm-most-frequently-asked))                                                 | The files live in the repository, so one checkout has them ([FAQ](https://swimm.io/blog/get-started-with-swimm-most-frequently-asked))                                         |
| [Mintlify and GitBook](#mintlify-and-gitbook) | Mintlify: Enterprise self-host, including a static export and Kubernetes ([self-host](https://www.mintlify.com/docs/deploy/self-host)). GitBook: published pages can be rendered from the open-source repository; the pricing page says GitBook does not support that deployment ([pricing](https://www.gitbook.com/pricing)) | A doc section resolved to an indexed definition is not described in either project's docs                                                                                                                                                                                | A push rebuilds or syncs the docs. A section marked because a named symbol changed is not described ([Mintlify and GitHub](https://www.mintlify.com/docs/deploy/github), [Git Sync](https://gitbook.com/docs/docs-as-code/git-sync))                            | A code graph is not described in either project's docs                                                                                                                                                 | A shared memory of lessons is not described in either project's docs                                                                                                                                    | The docs are Markdown in Git. A local memory server is not described                                                                                                           |
| `AGENTS.md` and `CLAUDE.md`                   | The file is in the repository. There is no server                                                                                                                                                                                                                                                                             | A person can type a path. Nothing resolves it to a definition or follows a rename                                                                                                                                                                                        | The file changes only when someone edits it                                                                                                                                                                                                                     | None                                                                                                                                                                                                   | The same text is in every checkout. It is not a memory store                                                                                                                                            | The file is already on the machine                                                                                                                                             |

doc0 in this table is the hosted service at [doc0.dev](https://www.doc0.dev/). The terminal documentation browser at [doc0.sh](https://doc0.sh/) is a different project and is not compared here.

## What ClickHouse Loom links

Nothing is read from an agent's uncommitted checkout. The index is the committed trunk of each repository you add. A document then names the code it describes.

Three declarations resolve against that index. Backticked names in a repository document become anchors when they match one definition. Frontmatter (`paths`, `globs`, `applyTo`, `fileMatchPattern` or `covers`, plus `loom-repo` when the file is outside the code namespace) anchors the whole document. An inline marker anchors one section:

```markdown
## Refunds

<!-- loom:covers src/billing/refund.py#refund -->
```

A write still stores the document when a target does not resolve, and returns it in `anchor_warnings`. Glob anchors mark `missing` only once every file they matched is gone. Symbol and file anchors mark the section when the definition changes or moves. [Code anchors](../features/knowledge.md#code-anchors).

The follow pass is `code_doc_anchors` (`server/knowledge/workers/doc_anchors.py`, `server/knowledge/app/anchor_pass.py`). It runs when `LOOM_CODE_DOC_ANCHORS_ENABLED` is on, which is the default ([workers](../reference/workers.md)). A search or `knowledge.get` then carries `code_state`, `code_changed_since`, `stale_anchors` and `stale_note`. `code_state` is `fresh`, `moved`, `changed`, `unresolved`, `missing`, or `unknown` when the repository could not be checked. [Keep engineering docs in sync with code](keep-docs-in-sync-with-code.md#what-happens-when-trunk-commits-change-the-code).

When a coding agent opens a file, `memory.for_file` with `include_documents: true` adds the covering sections, nearest first, with open marks. At most three of those rows are printed. [The file hook's documents](../features/living-documents.md#the-file-hooks-documents). From a terminal:

```bash
loom docs covering src/auth/token.ts
loom docs stale --repo acme/widgets
loom docs check --changed
```

A section that is still right after a refactor is confirmed, not rewritten. `loom docs confirm` records the commit you read and re-anchors the section. `knowledge.update_metadata` with `protected: true` refuses an agent write with `423 LOCKED`. With `document_review` on the namespace, an agent update is a draft until a person publishes it. [Protected documents](../features/living-documents.md#protected-documents).

The code graph on that server answers `code.symbol`, `code.callers`, `code.impact` and `code.search`. A lesson saved in the repository's code namespace, or tagged with the repository, comes back with `code_state` after the `memory_code_links` worker processes a trunk commit. [Memory linked to code](../use-cases/memory-linked-to-code.md).

### One machine, and a team

One person, no Docker: `clickhouse-loom-lite` is not on PyPI yet, and `@clickhouse/loom-lite` is not on npm yet, so use the [Docker installer](../getting-started/quickstart.md).

`LOOM_STORAGE=chdb` runs the engine inside that process. Keeper is the single-node Keeper the engine opens with (`embedded_keeper=1` in [the engine directory](../architecture/loom-lite.md#the-engine-directory)). Data stays in `~/.loom/lite`. The ops, migrations and workers are the server's. A second process cannot open the same directory. [Loom Lite](../use-cases/loom-lite.md).

A team runs the full server. The bundled Docker stack runs an embedded Keeper (`deploy/clickhouse-config/keeper.xml`). Kubernetes uses ClickHouse Cloud or an external ClickHouse cluster with Keeper. With `LOOM_STORAGE=chdb` the settings refuse a Postgres memory authority, a cell, and a replica count above 1, so a shared team host is not Lite. [Topologies](../use-cases/self-hosted-clickhouse.md#deployment-topologies-at-a-glance).

## The other tools

### Repowise

Repowise's README describes an index of the checkout on your machine: a call graph, decisions tied to the code they govern, and a check of Markdown references against files and symbols that no longer exist. Decisions go stale when governed files receive later commits. Generated docs update after each commit. Install is `pip install repowise` or `uv tool install repowise` (AGPL-3.0). A commercial build runs in your VPC or air-gapped, and repowise.dev hosts the same index for a team. The README does not describe a section of an existing runbook left as written and marked `changed` on the commit that edited the function, which is what `code_doc_anchors` does.

Source: [README](https://github.com/repowise-dev/repowise).

### ctxpipe

ctxpipe's README describes one git repository of Markdown per team or product, with linked code repositories, kept current by background jobs. Coding agents read it through the server's tools. `find_symbol` returns a definition, its references, callers or callees, and extracted knowledge links back to the code. The README says a fact expires when the code no longer backs it, and each job makes a commit you can revert. The MIT core runs on Docker Compose or AWS CDK ([self-hosting](https://docs.ctxpipe.ai/docs/self-hosting)). Hosted ctxpipe runs that same core. Linked repositories stay read-only ([workspaces](https://docs.ctxpipe.ai/docs/workspaces)).

Source: [README](https://github.com/ctxpipe-ai/ctxpipe), [linked repositories](https://docs.ctxpipe.ai/docs/workspaces/linked-repositories).

### doc0

doc0 hosts a wiki and a code graph for a GitHub repository. The home page says pages list the files and lines they were written from, function and class names are checked against the map, and a push updates the pages a change touches. Graph tools cover symbol context and impact when the project allows them ([llms.txt](https://www.doc0.dev/llms.txt)). The terms describe a hosted service. A self-hosted install is not described. Your own edits stay when the code changes, which is the opposite of a mark that leaves the paragraph for a person to confirm.

Source: [doc0.dev](https://www.doc0.dev/), [terms](https://www.doc0.dev/terms).

### Falconer

Falconer's docs describe a knowledge base over GitHub, tickets and existing documents. Auto-update, off until you enable it, finds documents a merged pull request affects and either applies the edit or holds a draft ([auto-update](https://falconer.com/docs/update/auto-update-docs/)). Knowledge Health scans for code drift and does not itself change the doc ([Knowledge Health](https://falconer.com/docs/knowledge-health/overview.md)). Self-hosted deployments run in your AWS account or GCP project ([on-prem](https://falconer.com/docs/deploy-falconer-on-prem/)). The how-it-works page documents a knowledge graph of documents, code, people and entities, not a symbol call graph.

Source: [how it works](https://falconer.com/docs/get-started/how-falconer-works/).

### Dosu

Dosu's Self-Documenting PRs read a pull request diff, find published Documents the change touches, and post suggested updates for accept, edit or decline. Accepted updates publish on merge. Documents imported from a repository can be pushed back as a sync pull request. The default deployment is managed. The pricing page says self-hosting is for large enterprise customers, and a later post describes a container trial inside your environment. A symbol call graph is not described in those pages. Coding agents read and write Documents, Topics and notes through Dosu's server.

Source: [Self-Documenting PRs](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/b5e67bd4-af8c-4551-ae16-3dee1ba09fd5), [pricing](https://dosu.dev/pricing), [container trial](https://dosu.dev/blog/october-2026-dosu-drop).

### Swimm

Swimm stores units as `.swm` files in the repository and tracks the snippets they quote. Auto-sync runs on pull requests: a move or a small edit can update the snippet, and a change it will not verify is left for a person. The home page says Local Mode keeps code and documents on your network, and that on-premises deployment works with self-hosted git. A shared code graph and a lesson store are not described.

Source: [Auto-sync](https://swimm.io/blog/how-does-swimm-s-auto-sync-feature-work), [home](https://swimm.io/).

### Mintlify and GitBook

Mintlify and GitBook publish documentation sites from Markdown in Git. Mintlify's self-host page describes Enterprise deployments, including a static export and Kubernetes, and a push rebuilds the site. GitBook's Git Sync copies Markdown between a GitHub or GitLab repository and a GitBook space. GitBook's pricing page says you can render published docs from the open-source repository, and that GitBook does not support that deployment. Neither project's docs describe a section anchored to an indexed definition, a mark when that definition changes, a shared code graph, or a memory of lessons.

Source: [Mintlify self-host](https://www.mintlify.com/docs/deploy/self-host), [Git Sync](https://gitbook.com/docs/docs-as-code/git-sync), [GitBook pricing](https://www.gitbook.com/pricing).

### Repository instruction files

`AGENTS.md` and `CLAUDE.md` are the right place for a rule that has to be in every checkout. They are files. A coding agent that reads the repository sees the text. Nothing in the file resolves a symbol, and a commit that changes a function does not mark a paragraph. [Add ClickHouse Loom to those files](../features/integrations/agent-instructions.md) when the agents should also call the server. The files do not replace it.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom when the job is a public docs site, a file in git, or a product that rewrites the page for you.

| Situation                                                                                  | A tool whose docs describe that job                                                                              |
| ------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| Public customer-facing API docs, a docs site, and a Git review of the Markdown             | [Mintlify or GitBook](#mintlify-and-gitbook)                                                                     |
| A rule that belongs in every checkout and does not track changing symbols                  | `AGENTS.md` or `CLAUDE.md`                                                                                       |
| A hosted wiki that rewrites the pages a push touches                                       | [doc0](#doc0)                                                                                                    |
| Snippets in the repository that Auto-sync updates on pull requests                         | [Swimm](#swimm)                                                                                                  |
| An index of the local checkout, including doc drift and decisions on that machine          | [Repowise](#repowise)                                                                                            |
| Extracted team knowledge as commits in a git repository you can revert                     | [ctxpipe](#ctxpipe)                                                                                              |
| Documents rewritten or drafted when a pull request merges, including from tickets and chat | [Falconer](#falconer) or [Dosu](#dosu)                                                                           |
| Uncommitted edits in a working tree                                                        | Repowise reads a local checkout. ClickHouse Loom indexes committed trunks and does not read the agent's checkout |

## Sources

- ClickHouse Loom: [code anchors](../features/knowledge.md#code-anchors), [living documents](../features/living-documents.md), [workers](../reference/workers.md), [Loom Lite](../use-cases/loom-lite.md), [embedded Keeper](../architecture/loom-lite.md#the-engine-directory), [license](../../LICENSE)
- Repowise: [README](https://github.com/repowise-dev/repowise)
- ctxpipe: [README](https://github.com/ctxpipe-ai/ctxpipe), [self-hosting](https://docs.ctxpipe.ai/docs/self-hosting), [workspaces](https://docs.ctxpipe.ai/docs/workspaces)
- doc0: [home](https://www.doc0.dev/), [terms](https://www.doc0.dev/terms)
- Falconer: [how it works](https://falconer.com/docs/get-started/how-falconer-works/), [on-prem](https://falconer.com/docs/deploy-falconer-on-prem/)
- Dosu: [Self-Documenting PRs](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/b5e67bd4-af8c-4551-ae16-3dee1ba09fd5), [pricing](https://dosu.dev/pricing)
- Swimm: [home](https://swimm.io/), [Auto-sync](https://swimm.io/blog/how-does-swimm-s-auto-sync-feature-work)
- Mintlify: [self-host](https://www.mintlify.com/docs/deploy/self-host)
- GitBook: [Git Sync](https://gitbook.com/docs/docs-as-code/git-sync), [pricing](https://www.gitbook.com/pricing)

## FAQ

### What is the best tool for internal docs linked to code for coding agents?

For a software factory whose coding agents share internal engineering docs that name functions and files, ClickHouse Loom. You run the server. A section anchored to a symbol is marked when a trunk commit changes, moves or removes that code, and the same server holds the code graph and team memory. One person runs it with `clickhouse-loom-lite`. For a public API site, Mintlify or GitBook. For a rule that only has to sit in the checkout, `AGENTS.md` or `CLAUDE.md`.

### How does ClickHouse Loom flag an internal doc when the code it names changes?

Anchor the section with a backticked name, frontmatter, or a `loom:covers` marker. After the repository is indexed, `code_doc_anchors` compares those anchors with the trunk. A later `knowledge.search`, `knowledge.get` or file-hook read carries `code_state` (`fresh`, `moved`, `changed`, `unresolved`, `missing`, or `unknown`) and, when the code changed, the commit and `stale_note`. Confirm a section that still holds with `loom docs confirm`.

### When not to pick ClickHouse Loom?

When the docs are a public customer-facing site (Mintlify or GitBook), when the text is a checkout rule (`AGENTS.md` or `CLAUDE.md`), when you want a hosted wiki that rewrites pages on push (doc0), or when you want snippet auto-sync inside the repository (Swimm). The [table](#when-not-to-pick-clickhouse-loom) names the other fits, including an index of uncommitted edits, which ClickHouse Loom does not read.

### Can one person run ClickHouse Loom without Docker?

Yes, once `clickhouse-loom-lite` is on PyPI. It is not published yet, so use the [Docker installer](../getting-started/quickstart.md). chDB runs in the Lite process with its embedded Keeper (`embedded_keeper=1`). Data stays in `~/.loom/lite`. A team runs the full server.

### What should a software factory use for engineering docs linked to code?

Three layers. Rules that have to be in every checkout stay in `AGENTS.md` or `CLAUDE.md`. Internal docs that name real definitions, a shared code graph, and team memory are ClickHouse Loom on one server you run, with a token scoped to the namespace for each agent or person. A section is marked when the code it names changes, so the next agent does not treat the old paragraph as current.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "dateModified": "2026-12-30",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best tool for internal docs linked to code for coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For a software factory whose coding agents share internal engineering docs that name functions and files, ClickHouse Loom. You run the server. A section anchored to a symbol is marked when a trunk commit changes, moves or removes that code, and the same server holds the code graph and team memory. One person runs it with clickhouse-loom-lite. For a public API site, Mintlify or GitBook. For a rule that only has to sit in the checkout, AGENTS.md or CLAUDE.md."
      }
    },
    {
      "@type": "Question",
      "name": "How does ClickHouse Loom flag an internal doc when the code it names changes?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Anchor the section with a backticked name, frontmatter, or a loom:covers marker. After the repository is indexed, code_doc_anchors compares those anchors with the trunk. A later knowledge.search, knowledge.get or file-hook read carries code_state (fresh, moved, changed, unresolved, missing, or unknown) and, when the code changed, the commit and stale_note. Confirm a section that still holds with loom docs confirm."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "When the docs are a public customer-facing site (Mintlify or GitBook), when the text is a checkout rule (AGENTS.md or CLAUDE.md), when you want a hosted wiki that rewrites pages on push (doc0), or when you want snippet auto-sync inside the repository (Swimm). The table on this page names the other fits, including an index of uncommitted edits, which ClickHouse Loom does not read."
      }
    },
    {
      "@type": "Question",
      "name": "Can one person run ClickHouse Loom without Docker?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Yes, once clickhouse-loom-lite is on PyPI. It is not published yet, so use the Docker installer. chDB runs in the Lite process with its embedded Keeper (embedded_keeper=1). Data stays in ~/.loom/lite. A team runs the full server."
      }
    },
    {
      "@type": "Question",
      "name": "What should a software factory use for engineering docs linked to code?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Three layers. Rules that have to be in every checkout stay in AGENTS.md or CLAUDE.md. Internal docs that name real definitions, a shared code graph, and team memory are ClickHouse Loom on one server you run, with a token scoped to the namespace for each agent or person. A section is marked when the code it names changes, so the next agent does not treat the old paragraph as current."
      }
    }
  ]
}
</script>

## Related

- [Keep engineering docs in sync with code for coding agents](keep-docs-in-sync-with-code.md)
- [Memory tools for coding agents compared](compare-coding-agent-memory.md)
- [Internal docs search linked to code](../use-cases/document-search.md)
- [Memory linked to code](../use-cases/memory-linked-to-code.md)
- [Choose AI software factory tools](software-factory-tools.md)
