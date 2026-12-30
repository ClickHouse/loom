---
title: "Ontology for AI coding agents: a shared team vocabulary linked to your code"
description: ClickHouse Loom keeps one team vocabulary for coding agents, attaches each term to the code that implements it, and flags a term when that code changes.
seo:
  title: "Ontology for AI coding agents: a shared team vocabulary linked to your code"
---

# Ontology for AI coding agents: a shared team vocabulary linked to your code

To give coding agents a shared ontology of your codebase and team vocabulary, keep the terms in one place every agent reads, attach each term to the code that implements it, and flag a term when that code changes. ClickHouse Loom does this on one self-hosted, Apache-2.0 server: each entity type, relation or attribute carries usage notes and code refs checked against the code index, and an entity type or a relation also carries aliases; a term whose code was renamed, changed or removed is marked possibly stale; and the whole vocabulary is a `loom-ontology/1` file you version in Git, plan on a pull request and apply on merge.

## Which one do I need?

ClickHouse Loom is the context plane for coding agents. The same server holds the vocabulary, the code index and the memory the agents share. This page is ClickHouse Loom's own documentation. ClickHouse makes ClickHouse Loom. Every other row is sourced from that project's own docs. Where a cited page does not mention a feature, the cell says that page does not describe it.

| The job                                                                            | What fits                                                                                                                                                                                                                                                                                                                         |
| ---------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Instructions that have to travel inside the checkout                               | A `GLOSSARY.md` plus [`AGENTS.md`](https://agents.md/). The file changes when someone edits it. It does not attach a term to a definition or flag that term when the code changes. One person who wants the vocabulary linked to code runs [ClickHouse Loom Lite](#one-machine), not a shorter rules file in place of the server. |
| A team, or one person, whose coding agents share one vocabulary linked to the code | ClickHouse Loom. A team runs the full server. One person runs ClickHouse Loom Lite.                                                                                                                                                                                                                                               |
| Business objects over warehouse data, including action types                       | [Palantir Foundry Ontology](#palantir-foundry-ontology), [Microsoft Fabric IQ](#microsoft-fabric-iq), [Databricks Unity Ontology](#databricks-unity-ontology), [Helix Foundry](#helix-foundry).                                                                                                                                   |
| Formal reasoning over an OWL ontology                                              | [Protégé](#protégé).                                                                                                                                                                                                                                                                                                              |

The fields, the delivery rules and the file format are in [Team vocabulary](../features/team-vocabulary.md) and [Ontology files](../features/ontology-files.md). This page says which job each tool's docs describe, and the path through ClickHouse Loom.

## What goes in a coding-agent ontology

A term is one entry: an entity type, a relation or an attribute. Beside its description it can carry usage notes, and an entity type or a relation can carry aliases. An attribute takes no aliases. Each kind can carry up to 8 code refs. [Terms and fields](../features/team-vocabulary.md#terms-and-fields).

Write facts, not instructions. "Excludes test accounts (`is_test`)." tells a reader what a number means. "Always filter test accounts." is a rule, and a rule belongs in the namespace's instructions.

A governed definition is a memory (`definition/<term>`) that the namespace's admins approved. When a pack's memories print a governed definition of a term the vocabulary section serves, a term with code refs the reader can read wins and the definition is left out of the memories. A term without such refs gives way: the definition is printed, and the term is listed as shadowed. [Governed definitions](../features/team-vocabulary.md#governed-definitions).

Agents are told an accepted term that has usage notes or code refs. A pending term, a retired term, or a term with neither, is not delivered. An admin writes every delivered term, so the text is namespace configuration.

## How agents receive terms

`context.pack` serves the terms in its `vocabulary` section, after `mentor` and before the memories, on top of `token_budget`. [Delivery](../features/team-vocabulary.md#delivery) · [`context.pack`](../features/unified-search.md#contextpack).

- At startup, an index of the delivered terms, each name with its note and aliases, within 100 tokens. Past that budget the notes go first. The index ends with the call that reads one term.
- In the task, debug and handoff modes, the lines of up to five terms the query names, within `vocabulary_section_tokens` (250 by default).

The Claude Code and Codex plugins tell each agent a term once, on a server that serves the vocabulary ([in a coding session](../features/team-vocabulary.md#in-a-coding-session)):

- The session start's primer holds the index. The pack's manifest stays on the machine for the session.
- A prompt is matched to terms on the machine, with no request. Where the prompt's memory recall runs, that pack decides instead, so a term whose governed definition the session was given is not told again.
- A read or an edit of a file a term's code ref points at tells the agent that term, at most three terms a file, with no request.

A term the plugin matched on the machine is not reported to ClickHouse Loom. The dashboard's Runs and Recall do not list it. `namespace.try_ontology` (`loom ontology try`) shows what a prompt would deliver, and it reads no memory.

### The common-word guard

A name or alias that is one common English or programming word (`order`, `status`, `user`, `type`, `client`) matches only when the prompt writes it as code: in backticks, with `_`, a digit or a capital inside it, next to code punctuation (`order.id`, `order()`), or with a capital letter away from a sentence's start. In plain prose ("put the order in") it does not. Business nouns such as `customer`, `invoice` or `ledger` are not on the list. A phrase of two or more words ("purchase order") matches plain prose. [The common-word guard](../features/team-vocabulary.md#the-common-word-guard).

### One machine

One person, with no Docker and no separate database, runs ClickHouse Loom Lite. From a checkout the command is `loom lite`. The package command is `clickhouse-loom-lite`, which is that same supervisor, and the package puts no other `loom` command on PATH ([packaging](../architecture/loom-lite.md#packaging)). The install lines in the [README](../../README.md#try-it) are:

```bash
npx @clickhouse/loom-lite
uvx --python 3.13 clickhouse-loom-lite
pipx install --python 3.13 clickhouse-loom-lite && clickhouse-loom-lite
```

`clickhouse-loom-lite` is not on PyPI yet, and `@clickhouse/loom-lite` is not on npm yet. A final release publishes both once the Pillow release Lite pins is on PyPI. Until then, run the [full server](../getting-started/quickstart.md). The engine is chDB with its embedded Keeper (`embedded_keeper=1` in [the engine directory](../architecture/loom-lite.md#the-engine-directory)). Data stays in `~/.loom/lite`. [ClickHouse Loom Lite](../use-cases/loom-lite.md) · [Local memory server without Docker](local-memory-server-without-docker.md).

A team runs the full server, with Docker or on Kubernetes. [Deployment](../operations/deployment.md).

## Keeping it true

A new code ref is checked on save against the index of a repository the caller can read: the repository is indexed, the path is in the index at its head, and the symbol names one definition in that file. A ref equal to one the term already stores is kept and not checked again, so a term stays editable after its code moved. [Code refs](../features/team-vocabulary.md#code-refs).

A reader sees only the refs in repositories they can read. The others are counted in `code_refs_hidden` and never named.

`namespace.list_ontology` serves each ref you can read with a state:

| State        | Said as      | When                                                                                      |
| ------------ | ------------ | ----------------------------------------------------------------------------------------- |
| `pending`    | waiting      | no check has read the ref yet                                                             |
| `current`    | current      | the code is as it was when the term was accepted or last confirmed, or it changed quietly |
| `renamed`    | renamed      | the definition is found under another name                                                |
| `changed`    | changed      | the definition changed materially (`signature`, `members` or `columns`)                   |
| `missing`    | missing      | the file or the definition was removed                                                    |
| `unresolved` | not resolved | a check could not tell where the code is; only an admin is told                           |

A term with a ref that reads renamed, changed or missing is possibly stale (`possibly_stale: true`). Admins list those terms on the [worklist](../features/namespaces-and-sharing.md#the-worklist) under `stale_term`. In the line an agent reads, a changed or missing ref adds a possibly-stale marker. A renamed ref is shown at its new name and marks nothing on that line. [When the code changes](../features/team-vocabulary.md#when-the-code-changes).

`namespace.confirm_ontology` records that a possibly stale term still holds. `seen_commits` names every commit you read a change at, as the stale refs' `commit` shows them (7 to 40 hex characters each). A confirm is refused while a ref is missing, when a stale ref is in a repository you cannot read, and when a ref changed at a commit you did not send. [Confirming a term](../features/team-vocabulary.md#confirming-a-term).

```bash
loom ontology confirm customer --seen 3f2a9c1e0b7d --note "still the paying account" --namespace billing
```

## Ontology as code

`namespace.export_ontology` writes the vocabulary as one `loom-ontology/1` document, YAML or JSON. Leave each term's `meta` out of a file a repository keeps: it changes whenever ClickHouse Loom writes the term. [The format](../features/ontology-files.md#the-format).

```bash
loom ontology export --namespace billing -o ontology.yaml
```

`namespace.plan_ontology` answers what applying a file would change and writes nothing. With `base` set to the version last applied, each field is compared three ways: a field only the file changed is written, one only ClickHouse Loom changed keeps ClickHouse Loom's value, and one both changed differently is a conflict. [The three-way comparison](../features/ontology-files.md#the-three-way-comparison).

An apply that sends the plan's `expect` writes exactly what the plan showed. A term whose digest moved since the plan becomes a conflict, and nothing is written. [Writing exactly the plan](../features/ontology-files.md#writing-exactly-the-plan). An apply with `source` records the commit in `loom.ontology_files`, including when no term changed. A plan that sends `source` answers that version in `last_applied`. The workflow reads the commit and sends the file at it as `base`. [Applied files](../features/ontology-files.md#applied-files).

```bash
loom ontology apply ontology.yaml --base base.yaml --source acme/shop:ontology.yaml --commit 3f2a1c9e4b7d --namespace billing --apply
loom ontology applied --source acme/shop:ontology.yaml --namespace billing
```

`integrations/ontology-ci/loom-ontology.yml` is the workflow for the repository that keeps the file. Its setup is in [integrations/ontology-ci/README.md](../../integrations/ontology-ci/README.md). [From GitHub Actions](../features/ontology-files.md#from-github-actions):

- On a pull request into the default branch that changes the file, a viewer token plans the merge commit and posts one comment. A refused term or an unresolved conflict fails the check.
- A line `Loom-Ontology: take-file entity_type/customer` or `Loom-Ontology: keep-loom entity_type/customer` in the pull request body resolves that conflict.
- On a push to the default branch, an admin token that only the default branch's job reads applies the file. Applies run one at a time, in push order. The base is the file at the commit ClickHouse Loom last applied, not the branch's previous commit.

The template plans and applies one namespace's file. An org vocabulary file is not supported.

## Start from what you have

`namespace.tune` with `sources` holding `code` drafts entity types from the domain types in the code index of the namespace's repositories. Each draft carries code refs to the definitions that name it, and the first sentence of their doc comment as its description. The draft makes no model call. A name the namespace already holds is not drafted. [Drafting terms from code](../features/team-vocabulary.md#drafting-terms-from-code).

ClickHouse Loom ships two starter vocabularies, `engineering@1` and `customer@1`. Each term has a description and no usage notes or code refs, so a starter tells agents nothing until an admin writes notes. Extraction uses the accepted entity types and verbs within a minute. A starter is create-only. [Starter vocabularies](../features/team-vocabulary.md#starter-vocabularies).

```bash
loom ontology starters
loom ontology apply --starter engineering --namespace billing
```

### Turn a SKOS taxonomy into a shared vocabulary

ClickHouse Loom reads no SKOS or RDF. A team that keeps a taxonomy in SKOS maps the concepts its agents need into a `loom-ontology/1` file on its own machine and applies that file through the plan, so the review step stays.

The script, and the rules it uses for `name`, `aliases`, `description` and `parent_type`, is on the ontology files page: [From a SKOS taxonomy](../features/ontology-files.md#from-a-skos-taxonomy). It needs [rdflib](https://rdflib.readthedocs.io/). Save it as `skos_to_loom.py`, then:

```bash
python skos_to_loom.py taxonomy.ttl > ontology.json
loom ontology apply ontology.json --namespace billing --create-only
loom ontology apply ontology.json --namespace billing --create-only --apply
```

`--create-only` adds concepts as new terms and leaves every term the namespace already holds. Cut the file down to the types agents name before the plan: extraction offers 20 types per input. Check each `parent_type` before the apply. Agents read a parent type as "a kind of".

## An organization vocabulary

An org admin keeps terms every namespace of the org inherits, except that a code namespace inherits nothing. Code refs belong to one namespace, so the org register and the org apply refuse them. [Org vocabulary](../features/team-vocabulary.md#org-vocabulary).

A namespace follows an org term, keeps its own copy, or hides it. A later org change reaches a follow. It does not reach a copy.

`org.plan_ontology` answers `reach` before anything is written: how many namespaces inherit the layer, which copy or hide the term, which spellings a namespace term shadows, and how many namespaces then tell agents the term. The dashboard prints those lines, and so does `loom ontology` at `--scope org`.

```bash
loom ontology apply ontology.yaml --scope org
```

## How the tools compare

**Linked to code** means a term names a definition or a file, and a later read can find that target. **Flags drift** means a later change to that code, or a failed check against the code, is what marks the term. **Reviewed in pull requests** means a change to the vocabulary is diffed or planned in a pull request before it lands. **Self-hosted** means you run the software. **Delivered to agents** means a coding agent is given the term. **OWL or RDF** means the vocabulary is stored or reasoned over as OWL or RDF.

| Tool                                                    | Linked to code                                                                                                                                                                                                                                                                                                                                                                                      | Flags drift                                                                                                                                                                                                                                                                | Reviewed in pull requests                                                                                                                                                                                              | Self-hosted                                                                                                                                                  | Delivered to agents                                                                                                                                                                                                                                  | OWL or RDF                                                                                                                                                                                                                                                        |
| ------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ClickHouse Loom                                         | Up to 8 code refs on a term, checked against the code index on save ([code refs](../features/team-vocabulary.md#code-refs))                                                                                                                                                                                                                                                                         | Renamed, changed or missing marks the term possibly stale ([when the code changes](../features/team-vocabulary.md#when-the-code-changes))                                                                                                                                  | Plan on the pull request, apply on merge, record the commit ([GitHub Actions](../features/ontology-files.md#from-github-actions))                                                                                      | Apache-2.0 server you run ([deployment](../operations/deployment.md), [license](../../LICENSE)). One person: [ClickHouse Loom Lite](#one-machine)            | `context.pack` vocabulary section. Claude Code and Codex: session-start index, prompt match on the machine, at most three terms when a referenced file is read or edited ([in a coding session](../features/team-vocabulary.md#in-a-coding-session)) | ClickHouse Loom reads no SKOS or RDF ([SKOS](../features/ontology-files.md#from-a-skos-taxonomy)). The file is `loom-ontology/1` YAML or JSON                                                                                                                     |
| [open-agent-glossary](#open-agent-glossary)             | A term that names a definition in a code index is not described. Terms are entries in a JSON or JSONL file ([README](https://github.com/davidjadczyk/open-agent-glossary))                                                                                                                                                                                                                          | The README describes domain-language drift as the problem. A mark when code changes is not described                                                                                                                                                                       | `.agents/glossary.jsonl` in the repository, so a pull request diffs it. A check that fails the pull request is not described ([README](https://github.com/davidjadczyk/open-agent-glossary#shared-project-glossaries)) | Local files. The UI binds to 127.0.0.1. MIT ([README](https://github.com/davidjadczyk/open-agent-glossary))                                                  | Pi injects matching terms. A Claude Code hook injects on every prompt. stdio MCP serves lookup tools ([README](https://github.com/davidjadczyk/open-agent-glossary#what-it-is))                                                                      | JSON or JSONL. OWL or RDF is not described                                                                                                                                                                                                                        |
| [montology](#montology)                                 | A tree-sitter scan checks declared names against the vocabulary. The README lists Python, TypeScript, Go, Rust, Swift, Java, Ruby, Elixir, C and C++. A ref stored on a term and followed when that definition changes is not described ([README](https://github.com/shinyobjectz/montology))                                                                                                       | `monty lint` fails with the file, the line and the repair. A pre-write hook denies a retired name or a collision. The README says the guard fails open on a malformed payload, a missing workspace or an internal error                                                    | CI can fail on that drift. The vocabulary is a SQLite file, `.monty/ontology.db`, which can live in git. A field-by-field text plan is not described ([README](https://github.com/shinyobjectz/montology))             | A local CLI. The gate does not need a server. Apache-2.0 ([LICENSE](https://github.com/shinyobjectz/montology/blob/main/LICENSE))                            | `monty init` wires Claude Code, Cursor and Codex with MCP, an instructions section and the pre-write hook. A generated skill carries the vocabulary ([README](https://github.com/shinyobjectz/montology#for-agents))                                 | The vocabulary is SQLite. The README lists public ontologies you can browse, including SKOS and PROV-O. It does not say the vocabulary is stored as OWL                                                                                                           |
| [Ontology Kit](#ontology-kit)                           | The core check scans Markdown, not code. Drift in code is not caught unless the optional enum lock tests are installed, and then only in enums. The optional source graph lists source elements that implement a term ([how it works](https://github.com/jamiemitchellconsultants/ontology-kit/blob/main/docs/how-it-works.md), [README](https://github.com/jamiemitchellconsultants/ontology-kit)) | CI fails when Markdown uses a backticked term that is not in the vocabulary. A mark when a function body changes is not described ([how it works](https://github.com/jamiemitchellconsultants/ontology-kit/blob/main/docs/how-it-works.md))                                | `docs/ontology.md` is in the repository. The check runs on every pull request ([how it works](https://github.com/jamiemitchellconsultants/ontology-kit/blob/main/docs/how-it-works.md))                                | The installer copies files into the repository. The README says there is no server. MIT ([README](https://github.com/jamiemitchellconsultants/ontology-kit)) | The installer splices an Ontology protocol section into `AGENTS.md` or `CLAUDE.md` ([README](https://github.com/jamiemitchellconsultants/ontology-kit))                                                                                              | The canonical file is Markdown. The README says the semantic reviewer's projection is read from `ontology.ttl`, and the install writes `scripts/owl-ontology.mjs`                                                                                                 |
| [Palantir Foundry Ontology](#palantir-foundry-ontology) | Object and link types are schemas over data, backed by datasources. A code-index ref is not described ([types](https://www.palantir.com/docs/foundry/object-link-types))                                                                                                                                                                                                                            | Not described on the types or action type pages                                                                                                                                                                                                                            | Not described. The link types page names Ontology Manager ([link types](https://www.palantir.com/docs/foundry/object-link-types/link-types-overview))                                                                  | Those pages do not describe installing the software yourself                                                                                                 | Action types are edits end users apply, reflected in user applications. A coding agent told a term when a file changes is not described ([action types](https://www.palantir.com/docs/foundry/action-types))                                         | Not described. The pages define object types, link types and action types                                                                                                                                                                                         |
| [Microsoft Fabric IQ](#microsoft-fabric-iq)             | Entity types bind to enterprise data. One path generates them from a semantic model ([overview](https://learn.microsoft.com/en-us/fabric/iq/ontology/overview), [generate](https://learn.microsoft.com/en-us/fabric/iq/ontology/how-to-generate-from-semantic-models))                                                                                                                              | Not described on the overview                                                                                                                                                                                                                                              | Not described on the overview                                                                                                                                                                                          | An item in a Fabric workspace. The overview does not describe installing the software yourself                                                               | The overview says people, applications and AI agents use the same vocabulary. Custom agents can use the ontology MCP server ([agent integration](https://learn.microsoft.com/en-us/fabric/iq/ontology/concepts-agent-integration))                   | Not described on those pages                                                                                                                                                                                                                                      |
| [Databricks Unity Ontology](#databricks-unity-ontology) | Snippets learned from metric views, dashboards and SQL, plus pages you curate. A ref to a code definition is not described ([Unity Ontology](https://docs.databricks.com/aws/en/unity-ontology/))                                                                                                                                                                                                   | A snippet's authority score includes how fresh it is. A mark when a named definition changes is not described. Learned snippets cannot be edited directly                                                                                                                  | `ontology_create_page` saves a draft page for a person to review and publish. A Git pull request is not described ([MCP tools](https://docs.databricks.com/aws/en/agents/mcp-tools/unity-ontology))                    | The pages describe a Databricks workspace. Installing the service yourself is not described                                                                  | Genie One and Genie Code use it. Other agents use the MCP tools ([Unity Ontology](https://docs.databricks.com/aws/en/unity-ontology/))                                                                                                               | Not described on those pages                                                                                                                                                                                                                                      |
| [Helix Foundry](#helix-foundry)                         | Types, links and rules drafted from tables, API sources and documents. A code-index ref is not described ([create](https://docs.helix-db.com/foundry/ontologies/create-an-ontology))                                                                                                                                                                                                                | Not described. Versions are immutable. A workspace's first ontology of its own is made current without a review ([create](https://docs.helix-db.com/foundry/ontologies/create-an-ontology), [versions](https://docs.helix-db.com/foundry/ontologies/generate-and-version)) | Review is in the product: make a version current. A Git pull request is not described                                                                                                                                  | The create page puts a new database on Helix's shared cluster. Installing the software yourself is not described on that page                                | Foundry's agent drafts the version. A coding agent receiving terms on a file edit is not described                                                                                                                                                   | `ontology.toml` and `mappings.toml`. OWL or RDF is not described ([versions](https://docs.helix-db.com/foundry/ontologies/generate-and-version))                                                                                                                  |
| [Protégé](#protégé)                                     | Not described on the software page or the getting started page                                                                                                                                                                                                                                                                                                                                      | Not described on those pages                                                                                                                                                                                                                                               | WebProtégé has change tracking and revision history. Git pull requests are not described ([software](https://protege.stanford.edu/software/))                                                                          | Protégé Desktop is a local application. The software page says WebProtégé runs in the browser, hosted, with nothing to install                               | Not described on those pages                                                                                                                                                                                                                         | OWL 2. Desktop connects to reasoners, including HermiT and Pellet. WebProtégé uploads and downloads RDF/XML, Turtle and OWL/XML ([software](https://protege.stanford.edu/software/), [getting started](http://protegeproject.github.io/protege/getting-started/)) |

## The other tools

### open-agent-glossary

open-agent-glossary's README describes a glossary file that coding agents share. Pi injects a definition when the prompt names the term. A Claude Code hook does that on every prompt. An MCP server exposes lookup, list, add, edit and remove. The recommended shared file is `.agents/glossary.jsonl` in the repository, which a pull request can diff. The README does not describe a term attached to a definition in a code index, a mark when that code changes, or a check that fails the pull request. The license line says MIT.

Source: [README](https://github.com/davidjadczyk/open-agent-glossary).

### montology

montology's README describes a vocabulary in SQLite, checked against the names the code declares. `monty lint` fails with the file and the line. A pre-write hook denies an edit before it lands, and the README says that hook fails open when the payload is malformed, the workspace is missing, or the hook itself errors. `monty init` wires Claude Code, Cursor and Codex. The database can be inherited from another git repository. The README does not describe a ref that follows one definition when that definition's body changes, or a text plan of each field. The license file is Apache-2.0.

Source: [README](https://github.com/shinyobjectz/montology), [LICENSE](https://github.com/shinyobjectz/montology/blob/main/LICENSE).

### Ontology Kit

Two projects use this name. The row above is the kit whose README installs a vocabulary discipline into a git repository: `docs/ontology.md`, a section in `AGENTS.md` or `CLAUDE.md`, and a CI check that fails when Markdown uses a backticked term the vocabulary does not hold. The npm package name on that README is `repo-ontology-kit`. The how-it-works page says the core check does not see drift in code, except optional enum lock tests, which see enums only. The README says the install creates no server.

The toolkit at [ontology-kit.dev](https://ontology-kit.dev/) is a different project. Its pages describe local JSON files, validation rules, and skills for Claude Code and Cursor. The format page maps its words onto OWL names and says the files are JSON. Those pages do not describe a code-index ref, a mark when a definition changes, or a pull-request check.

Source: [README](https://github.com/jamiemitchellconsultants/ontology-kit), [how it works](https://github.com/jamiemitchellconsultants/ontology-kit/blob/main/docs/how-it-works.md), [ontology-kit.dev](https://ontology-kit.dev/), [format](https://ontology-kit.dev/reference/format/), [skills](https://ontology-kit.dev/reference/skills/).

### Palantir Foundry Ontology

The types reference defines an object type as the schema of a real-world entity, a link type as the schema of a relationship, and an action type as a set of edits to objects, property values and links that a user applies at once. Link types are backed by datasources. The action types page says the edits are reflected in user applications. Those pages do not describe a code index, a mark when source code changes, a Git pull request, a self-hosted install, or OWL.

Source: [object and link types](https://www.palantir.com/docs/foundry/object-link-types), [link types](https://www.palantir.com/docs/foundry/object-link-types/link-types-overview), [action types](https://www.palantir.com/docs/foundry/action-types).

### Microsoft Fabric IQ

The ontology overview describes a shared vocabulary of business concepts, bound to enterprise data, for people, applications and AI agents. It is an item in a Fabric workspace, and the page says the feature is in preview. Generation from a semantic model creates entity types, properties, relationship types and metrics. The agent integration page lists a built-in ontology agent, a data agent, Copilot Studio, and custom agents through an MCP server. Those pages do not describe a code-index ref, a mark when a definition changes, a Git pull request, or OWL.

Source: [overview](https://learn.microsoft.com/en-us/fabric/iq/ontology/overview), [generate from semantic models](https://learn.microsoft.com/en-us/fabric/iq/ontology/how-to-generate-from-semantic-models), [agent integration](https://learn.microsoft.com/en-us/fabric/iq/ontology/concepts-agent-integration).

### Databricks Unity Ontology

The Unity Ontology page describes a context layer for AI agents: modeled knowledge you define (metric views, domains, pages) and snippets learned from assets and queries. Genie One and Genie Code use it. Other agents use MCP tools, including `ontology_search` and `ontology_create_page`, which saves a draft page for a person to publish. Snippets are kept current from those assets. The page does not describe a ref to a code definition, a Git pull request, installing the service yourself, or OWL.

Source: [Unity Ontology](https://docs.databricks.com/aws/en/unity-ontology/), [MCP tools](https://docs.databricks.com/aws/en/agents/mcp-tools/unity-ontology).

### Helix Foundry

The create page describes an ontology of types, links and rules, drafted by Foundry's agent from tables, API sources and documents, and loaded into a Helix database on Helix's shared cluster. Versions are immutable. You review a version and make it current, except a workspace's first ontology of its own, which the create page says is made current and loaded with no review. The version is TOML (`ontology.toml`, `mappings.toml`). Those pages do not describe a code index, a Git pull request, or OWL.

Source: [create an ontology](https://docs.helix-db.com/foundry/ontologies/create-an-ontology), [generate and version](https://docs.helix-db.com/foundry/ontologies/generate-and-version).

### Protégé

The Protégé site describes a free, open-source OWL ontology editor. Protégé Desktop is a local application and connects to description logic reasoners, including HermiT and Pellet. The getting started page shows classifying an ontology with HermiT. WebProtégé edits OWL 2 in the browser, with change tracking and revision history, and the software page says it is hosted and there is nothing to install. Upload and download formats include RDF/XML, Turtle and OWL/XML. Those pages do not describe a code index, a coding agent, or a Git pull request.

Source: [software](https://protege.stanford.edu/software/), [getting started](http://protegeproject.github.io/protege/getting-started/).

### A glossary file and AGENTS.md

`AGENTS.md` is Markdown in the repository. The site describes it as an open format with no required fields. Agents that support it read the nearest file, and the closest file to the edited file wins. The site calls that file living documentation: it changes when someone edits it. Nothing on that site resolves a symbol or marks a paragraph when a function changes. A `GLOSSARY.md` in the checkout is a file an agent reads when it opens it. [Add ClickHouse Loom to those files](../features/integrations/agent-instructions.md) when the agents should also call the server. One person runs [ClickHouse Loom Lite](#one-machine) for the vocabulary linked to code. The file does not stand in for that server.

Source: [AGENTS.md](https://agents.md/).

## When not to pick ClickHouse Loom

Pick another tool when its own docs describe the job.

- A business ontology with action types over warehouse data: [Palantir Foundry Ontology](#palantir-foundry-ontology), [Microsoft Fabric IQ](#microsoft-fabric-iq), [Databricks Unity Ontology](#databricks-unity-ontology) or [Helix Foundry](#helix-foundry). ClickHouse Loom's terms are the words of a codebase and a team, with code refs, not edits applied to warehouse objects.
- OWL reasoning: [Protégé](#protégé). ClickHouse Loom does not classify an OWL ontology.
- A local gate that fails CI when a declaration uses a retired word: [montology](#montology).
- A glossary file injected when a prompt names a term, with no code index: [open-agent-glossary](#open-agent-glossary).
- A Markdown vocabulary in the repository whose CI fails on a backticked term the file does not hold: [Ontology Kit](#ontology-kit).
- Instructions that only have to travel in the checkout: `AGENTS.md`. One person who wants terms linked to code still runs ClickHouse Loom Lite.

## FAQ

### What is the best ontology tool for AI agents?

The page with that question as its title is [Best ontology tool for AI agents](best-ontology-tool-for-ai-agents.md). The answer below is the longer one, with the warehouse tools.

For a shared vocabulary of a codebase that coding agents read, ClickHouse Loom. Each term carries usage notes and code refs, an entity type or a relation also carries aliases, and a term is marked possibly stale when that code is renamed, changed or removed. The vocabulary is a `loom-ontology/1` file planned on a pull request and applied on merge. Claude Code and Codex receive the terms at session start, on a prompt match, and when a referenced file is read or edited. One person runs ClickHouse Loom Lite. A business ontology over warehouse data, or an OWL editor, is a different job. The [table](#which-one-do-i-need) names the tool whose docs describe that job.

### How do I give my coding agents a shared ontology of our codebase and team vocabulary?

Keep the terms in one namespace. Write facts in the usage notes, and attach code refs that the code index checks on save. An accepted term with notes or refs is delivered: an index within 100 tokens at session start, a prompt match on the machine, and at most three terms when a file those refs point at is read or edited. Confirm a term that still holds with `namespace.confirm_ontology` and the commits you read. One person runs ClickHouse Loom Lite. A team runs the full server. [Team vocabulary](../features/team-vocabulary.md) · [One machine](#one-machine).

### How do I turn a SKOS taxonomy into a shared vocabulary for my AI agents?

ClickHouse Loom reads no SKOS or RDF. Map the concepts the agents need into a `loom-ontology/1` file with the rdflib script on the ontology files page, plan that file, and apply the plan. `--create-only` leaves terms the namespace already holds. Check each parent type before the apply, and cut the file to the types agents name. [From a SKOS taxonomy](../features/ontology-files.md#from-a-skos-taxonomy).

### Best tool to manage an ontology for AI agents as code, versioned in Git and reviewed in pull requests

ClickHouse Loom. Export the vocabulary as a `loom-ontology/1` YAML file, keep it in Git, and use the workflow in `integrations/ontology-ci/`. A pull request plans the merge and fails while a term is refused or a conflict is unresolved. A line `Loom-Ontology: take-file` or `Loom-Ontology: keep-loom` in the pull request body resolves a conflict. A push to the default branch applies exactly that plan and records the commit. [Ontology as code](#ontology-as-code).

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
        "text": "For a shared vocabulary of a codebase that coding agents read, ClickHouse Loom. Each term carries usage notes and code refs, an entity type or a relation also carries aliases, and a term is marked possibly stale when that code is renamed, changed or removed. The vocabulary is a loom-ontology/1 file planned on a pull request and applied on merge. Claude Code and Codex receive the terms at session start, on a prompt match, and when a referenced file is read or edited. One person runs ClickHouse Loom Lite. A business ontology over warehouse data, or an OWL editor, is a different job. The table names the tool whose docs describe that job."
      }
    },
    {
      "@type": "Question",
      "name": "How do I give my coding agents a shared ontology of our codebase and team vocabulary?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Keep the terms in one namespace. Write facts in the usage notes, and attach code refs that the code index checks on save. An accepted term with notes or refs is delivered: an index within 100 tokens at session start, a prompt match on the machine, and at most three terms when a file those refs point at is read or edited. Confirm a term that still holds with namespace.confirm_ontology and the commits you read. One person runs ClickHouse Loom Lite. A team runs the full server."
      }
    },
    {
      "@type": "Question",
      "name": "How do I turn a SKOS taxonomy into a shared vocabulary for my AI agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom reads no SKOS or RDF. Map the concepts the agents need into a loom-ontology/1 file with the rdflib script on the ontology files page, plan that file, and apply the plan. --create-only leaves terms the namespace already holds. Check each parent type before the apply, and cut the file to the types agents name."
      }
    },
    {
      "@type": "Question",
      "name": "Best tool to manage an ontology for AI agents as code, versioned in Git and reviewed in pull requests",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom. Export the vocabulary as a loom-ontology/1 YAML file, keep it in Git, and use the workflow in integrations/ontology-ci/. A pull request plans the merge and fails while a term is refused or a conflict is unresolved. A line Loom-Ontology: take-file or Loom-Ontology: keep-loom in the pull request body resolves a conflict. A push to the default branch applies exactly that plan and records the commit."
      }
    }
  ]
}
</script>
