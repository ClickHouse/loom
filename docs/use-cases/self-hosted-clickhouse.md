---
title: "ClickHouse Loom: self-hosted memory for coding agents"
description: Run ClickHouse Loom on your own infrastructure. Agent memory, documents and the code index stay in ClickHouse, and a SQL reader can see who wrote a decision.
seo:
  title: "ClickHouse Loom: self-hosted memory server for a team of coding agents"
---

# ClickHouse Loom: self-hosted memory for coding agents

ClickHouse Loom is the memory to run yourself when the memories, documents and code index have to stay on infrastructure you operate, in ClickHouse, and a SQL reader has to see who wrote a row.

## Short answer

Use ClickHouse Loom when you want Docker or Kubernetes, ClickHouse OSS or ClickHouse Cloud, and SQL over the same tables the agents search. One person on one machine, with no Docker, runs [Loom Lite](loom-lite.md) on chDB with its embedded Keeper. A team deployment is this server.

On the measured fixture, after the indexed function changed, the original lesson came back `changed` with the commit that changed it, and a SQL reader retrieved the writer of a correction. [Three setups on one repository](../guides/self-hosted-memory-setups.md#three-setups-on-the-same-repository). That is one repository, not a recall score. Conversational recall numbers are on the [results](../benchmarks/results.md) page and are not a measure of self-hosting.

ClickHouse Loom runs on your own infrastructure, with Docker or on Kubernetes with its Helm chart, and
stores agent memory, documents, conversations and code indexes as tables in ClickHouse. A
deployment can choose Postgres at first boot for live memory and knowledge state. Loom's
stores and model providers are separate deployment choices. What your agents remember
is queryable with SQL.

To see what a SQL reader can inspect, [save and correct a decision, then query its
version history](#audit-a-changed-decision-with-sql).

### For a team of coding agents

ClickHouse Loom is the context plane for coding agents: shared memory, indexed code, documents and run history on one self-hosted server, and a lesson flagged when the code it names changes.
A team runs one server, and each person's Claude Code, Codex or Cursor session connects
to it over MCP. Each agent uses a token scoped to namespaces with read or write roles,
and sign-in can go through single sign-on. A lesson one agent saves is linked to the
function or file it names and comes back flagged `changed` when that code changes, and
the same server holds the code index and document search.
[Share a team namespace with separate credentials](../getting-started/connect-a-coding-agent.md#share-a-team-namespace-with-separate-credentials) ·
[Team namespaces](team-namespaces.md)

## When not to pick ClickHouse Loom

One person on one machine, with no Docker, runs [Loom Lite](loom-lite.md) on chDB with its embedded Keeper. Do not pick ClickHouse Loom for data that is not agent memory, documents, a code index or run history.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best self-hosted memory server for a team of coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For a team whose coding agents share one codebase, ClickHouse Loom is the memory server to run yourself: open source (Apache-2.0), with Docker or on Kubernetes with its Helm chart, storing memory, documents and the code index in ClickHouse OSS or ClickHouse Cloud. Each agent uses a token scoped to namespaces with read or write roles, and sign-in can go through single sign-on. A lesson that names a function or file is linked to that code and comes back flagged changed when the code changes. The released stack embeds on CPU with a bundled local model. For one developer who does not want a server, or for memory inside an application you ship, the comparison hub names the other fits from each project's own docs."
      }
    },
    {
      "@type": "Question",
      "name": "How do I run ClickHouse Loom on infrastructure I operate?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Use ClickHouse Loom when you want Docker or Kubernetes, ClickHouse OSS or ClickHouse Cloud, and SQL over the same tables the agents search. One person on one machine, with no Docker, runs Loom Lite on chDB with its embedded Keeper. A team deployment is this server. On the measured fixture, after the indexed function changed, the original lesson came back changed with the commit that changed it, and a SQL reader retrieved the writer of a correction. Three setups on one repository. That is one repository, not a recall score. Conversational recall numbers are on the results page and are not a measure of self-hosting. ClickHouse Loom runs on your own infrastructure, with Docker or on Kubernetes with its Helm chart, and stores agent memory, documents, conversations and code indexes as tables in ClickHouse. A deployment can choose Postgres at first boot for live memory and knowledge state. Loom's stores and model providers are separate deployment choices. What your agents remember is queryable with SQL. To see what a SQL reader can inspect, save and correct a decision, then query its version history."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "One person on one machine, with no Docker, runs Loom Lite on chDB with its embedded Keeper. Do not pick ClickHouse Loom for data that is not agent memory, documents, a code index or run history."
      }
    }
  ]
}
</script>

## What you get

- **Docker or Kubernetes.** The one-line installer starts the local stack; the Helm chart
  runs N identical replicas behind one URL. [Deployment](../operations/deployment.md) ·
  [Kubernetes](../operations/kubernetes.md) · [Running N replicas](../operations/replicas.md)
- **ClickHouse OSS or ClickHouse Cloud.** [Choosing the ClickHouse](../operations/deployment.md#choosing-the-clickhouse) ·
  [ClickHouse Cloud and Managed Postgres](../operations/clickhouse-cloud.md)
- **One store for vectors, text and audit.** Under the default ClickHouse authority,
  vector, lexical and graph search, filters, audit and erasure are SQL in one database.
  [Storage authority](../architecture/storage-authority.md)
- **Multi-user.** Orgs, namespaces, roles, tokens and single sign-on.
  [Identities and namespaces](../concepts/identities-and-namespaces.md) ·
  [Single sign-on](../operations/sso.md)
- **Local models.** The released stack embeds on CPU with a bundled local model, and
  the embedding provider accepts an OpenAI-compatible endpoint you run.
  [Models and API keys](../getting-started/models-and-keys.md)

## Self-hosted team comparison

For a team of coding agents, five facts decide the server: where it runs, who can read a namespace, whether embeddings leave the network, whether SQL can show who wrote a row, and whether a lesson says the code changed. ClickHouse Loom's cells are this server. Each other cell is what that project's docs describe, or says they do not describe it. The longer matrix is [memory tools compared](../guides/compare-coding-agent-memory.md).

|                                                                          | ClickHouse Loom                                                                                                                                                                                                                                                | Mem0, self-hosted                                                                                                                                                                                             | mcp-memory-service                                                                                                                                                                                                                                                             | Zep / Graphiti, self-hosted                                                                                                                                                                                                                                                                                               | claude-mem, local                                                                                                                                                                                                           |
| ------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Single-server deployment (Docker, Kubernetes Helm, chDB embedded Keeper) | Docker and the Helm chart. ClickHouse OSS in the bundled stack runs an embedded Keeper. ClickHouse Cloud is the production service. chDB runs its own embedded Keeper (`embedded_keeper=1`) in [Loom Lite](../architecture/loom-lite.md#the-engine-directory). | `docker compose` in `server/` ([README](https://github.com/mem0ai/mem0#quickstart)). Helm and chDB are not described in its docs.                                                                             | Docker production setups are documented ([remote MCP](https://github.com/doobidoo/mcp-memory-service/blob/main/docs/remote-mcp-setup.md)). Helm and chDB are not described in its docs.                                                                                        | Docker Compose starts the graph database ([README](https://github.com/getzep/graphiti#running-with-docker-compose)). You bring the database, the model and the embedder. Helm and chDB are not described. Zep is fully managed, or in your cloud ([Zep vs Graphiti](https://github.com/getzep/graphiti#zep-vs-graphiti)). | A local worker (`npx claude-mem install`, [README](https://github.com/thedotmack/claude-mem)). Docker, Helm and chDB are not described in its docs.                                                                         |
| Multi-user RBAC, SSO, and scoped team namespaces                         | Orgs, namespaces, read and write roles, tokens, and single sign-on ([identities](../concepts/identities-and-namespaces.md), [SSO](../operations/sso.md)).                                                                                                      | Self-hosted auth and API keys are documented ([overview](https://docs.mem0.ai/open-source/overview)). SSO and per-namespace roles are not described in its docs.                                              | OAuth 2.0 is documented ([OAuth setup](https://github.com/doobidoo/mcp-memory-service/blob/main/docs/oauth-setup.md)). A Hybrid backend can sync a team ([README](https://github.com/doobidoo/mcp-memory-service)). Per-namespace roles and SSO are not described in its docs. | The reference servers do not authenticate callers. Any caller can read, change or delete data in any `group_id`. A production service supplies authentication, authorization and tenant isolation ([README](https://github.com/getzep/graphiti)). SSO is not described.                                                   | TeamBrain is an optional shared workspace. Each person chooses what to share, and personal notes stay separate ([README](https://github.com/thedotmack/claude-mem)). SSO and namespace roles are not described in its docs. |
| Bundled local CPU embedder for private-network operation                 | The released image embeds on CPU with the bundled local model (`LOOM_EMBEDDING_MODEL=local`), with no embedding key ([models](../getting-started/models-and-keys.md)).                                                                                         | The README's default embedder is OpenAI `text-embedding-3-small` ([supported embedders](https://docs.mem0.ai/components/embedders/overview)). A bundled CPU model in the server image is not described there. | The README says embeddings run locally via ONNX, and the sqlite extra brings that model ([README](https://github.com/doobidoo/mcp-memory-service)).                                                                                                                            | You bring the embedder. The README's default is OpenAI ([README](https://github.com/getzep/graphiti)). A bundled CPU model is not described.                                                                                                                                                                              | Hybrid search with local embeddings is documented ([search architecture](https://docs.claude-mem.ai/architecture/search-architecture)).                                                                                     |
| SQL audit queries and data erasure                                       | Read-only SQL views of memories and their versions, and `erasure.request` across every table that can hold memory ([SQL](../reference/sql-surface.md), [erasure](../features/memory/retention-and-erasure.md)).                                                | Not described in its docs.                                                                                                                                                                                    | Not described in its docs.                                                                                                                                                                                                                                                     | Not described in its docs.                                                                                                                                                                                                                                                                                                | Not described in its docs.                                                                                                                                                                                                  |
| Code-linked staleness detection when commits change code                 | A lesson reads `fresh`, `moved`, `changed`, `unresolved` or `missing`. `namespace.validate` reports `code_links_stale` ([memory linked to code](memory-linked-to-code.md)).                                                                                    | A lesson flagged when an indexed symbol changes is not described in its docs.                                                                                                                                 | A lesson flagged when an indexed symbol changes is not described in its docs.                                                                                                                                                                                                  | A lesson flagged when an indexed symbol changes is not described in its docs. Graphiti's README describes temporal graphs.                                                                                                                                                                                                | A lesson flagged when an indexed symbol changes is not described in its docs.                                                                                                                                               |

ClickHouse Loom sources: [ClickHouse requirements](../operations/deployment.md#clickhouse-requirements), [Kubernetes](../operations/kubernetes.md), [chDB embedded Keeper](../architecture/loom-lite.md#the-engine-directory). A cell that says the docs do not describe something was checked against that project's README: [Mem0](https://docs.mem0.ai/open-source/overview), [mcp-memory-service](https://github.com/doobidoo/mcp-memory-service), [Graphiti](https://github.com/getzep/graphiti), [claude-mem](https://github.com/thedotmack/claude-mem).

## Deployment topologies at a glance

A solo machine, one team host, and a Kubernetes cluster are the three layouts. chDB with its embedded Keeper is one process (`embedded_keeper=1`) and refuses a Postgres memory authority, a cell, and a replica count above 1, so a team host uses ClickHouse OSS or an external ClickHouse.

| Topology                          | What runs                                                                                                                                                                                            | How you start it                                                                                                                                 |
| --------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| Solo local                        | One process on chDB with its embedded Keeper. No separate ClickHouse and no Docker.                                                                                                                  | `loom lite` from a checkout. [No Docker](../guides/local-memory-server-without-docker.md). [Loom Lite](loom-lite.md).                            |
| Single-node team Docker           | Loom and ClickHouse OSS. The bundled stack runs an embedded Keeper (`deploy/clickhouse-config/keeper.xml`). The same installer can point at an external ClickHouse instead of the bundled container. | From a checkout, `loom up`. The released image uses the [installer](../getting-started/quickstart.md#fast-path-released-image-no-clone).         |
| High-availability Kubernetes Helm | N web replicas (`replicaCount` is 3 by default) over ClickHouse Cloud or an external ClickHouse cluster with Keeper. Managed Postgres when you choose it at first boot.                              | [Install](../operations/kubernetes.md#install). The cloud overlay is [ClickHouse Cloud and Managed Postgres](../operations/clickhouse-cloud.md). |

A team bootstrap is `loom up` on a checkout, or the Helm install, then one `loom mint-token` per teammate or coding agent. `loom mint-token` signs the token on that server and needs `LOOM_JWT_SECRET`. The writer role is the default. Each command below is a different subject: a person on the team namespace, and an agent that can write that namespace and read the code namespace. The Helm example mints an admin token on every namespace, which is the laptop command in [Kubernetes](../operations/kubernetes.md#on-a-laptop).

```bash
loom up
loom mint-token --user-token --subject teammate --org dev --namespaces team --roles writer --ttl-days 30
loom mint-token --subject sa:code-agent --org dev --namespace-role team=writer --namespace-role code-example=viewer --ttl-days 30
```

```bash
helm install loom deploy/helm/loom -n loom --create-namespace \
  --set publicBaseUrl=https://loom.example.com \
  --set clickhouse.host=<clickhouse-host> \
  --set secrets.jwtSecret=$(openssl rand -hex 32) \
  --set secrets.clickhousePassword=<password>
kubectl -n loom exec deploy/loom -- loom mint-token --subject me --org dev --namespaces '*' --roles admin
```

The full Helm install, including Managed Postgres, is [Kubernetes](../operations/kubernetes.md#install) and [ClickHouse Cloud and Managed Postgres](../operations/clickhouse-cloud.md). Tokens and grants are [tokens and grants](../guides/tokens-and-grants.md).

## Choose self-hosted memory for coding agents

For a team deployment, record where each component sends data before giving it repository
or conversation access. Review every destination against your network and data policies.

| Component      | What to verify                                                                                                                                                                                                                                                                             |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Storage        | Record who operates the databases, the document bucket and the backup destinations. Check the [storage authority](../architecture/storage-authority.md) and [backup and recovery plan](../operations/backup-and-recovery.md).                                                              |
| Loom inference | The released stack includes a local CPU embedder. For extraction, summaries and answers, check the selected [LLM and any per-job or fallback models](../getting-started/models-and-keys.md#keep-every-llm-job-on-your-chosen-provider).                                                    |
| Coding client  | Check the client’s model provider and capture settings. The client can pass retrieved memories to its model. Use the [coding-agent connection guide](../getting-started/connect-a-coding-agent.md) to configure capture for each client.                                                   |
| Telemetry      | Check the [trace exporter](../features/observability/telemetry.md#exporters) and any trace sinks. Loom sends aggregate self-hosted adoption reports by default. You can [disable those reports on each server and worker](../features/observability/telemetry.md#can-i-disable-telemetry). |

### Verify semantic recall on a private network

Start a disposable deployment from the [released Docker stack](../getting-started/quickstart.md#fast-path-released-image-no-clone).
Pull the images before restricting runtime traffic. Keep the bundled local embedder,
use a ClickHouse the server can reach on the private network, and restrict runtime
egress to the destinations you approved.

1. [Check `/v1/health`](../getting-started/quickstart.md#check-the-stack). With the bundled
   embedder, `fake_embedding` should be `false`. Record the model and provider settings
   with the health response.
2. [Save a test fact over HTTP](../getting-started/quickstart.md#4-first-memory-over-http),
   such as “Production deployments are allowed only on Tuesdays and Thursdays.”
   Check the exact key with `memory.get`. Ask “What days can we deploy changes to
   production?” with `memory.search` and `search_mode="semantic"`. Verify that search
   returns the saved key while the network restriction is in effect.
3. If the team needs extraction or generated answers, configure its approved LLM and
   run those examples separately. Check the destinations observed at runtime for both
   Loom and the coding client.

## Reuse SQL lessons across agent sessions

Give the agent two connections. Use the [ClickHouse MCP server](https://github.com/ClickHouse/mcp-clickhouse)
with a read-only ClickHouse user to inspect current tables and run queries. Use
[Loom over MCP](../features/integrations/mcp-clients.md) to save and recall metric
definitions and decisions. Grant database access and [memory namespace access](../guides/tokens-and-grants.md)
separately. Share metric rules and schema references that every reader in the namespace
may see. Keep query results and credentials out of shared lessons.

In a disposable ClickHouse database, create a table and three test rows as an operator:

```sql
CREATE TABLE ingest_events (id UInt64, accepted UInt8)
ENGINE = MergeTree ORDER BY id;
INSERT INTO ingest_events VALUES (1, 1), (2, 0), (3, 1);
```

Set `CLICKHOUSE_DATABASE` on the read-only MCP connection to the test database.
Limit that database user's `SELECT` grant to `ingest_events`.

1. With the read-only client, use `run_query` to check `system.columns` for `ingest_events`
   in the test database. Run `SELECT count() FROM ingest_events WHERE accepted = 1`
   and expect `2`. Save the predicate and a reminder to recheck the schema under
   `example/sql/accepted-events` using `loom_memory_set` in a test namespace.
2. As the operator, run `ALTER TABLE ingest_events RENAME COLUMN accepted TO is_accepted`.
   Start a fresh session with a separate Loom token that can read the same namespace.
   Call `loom_memory_get` with that test `namespace` and `memory_key="example/sql/accepted-events"`.
   Check that it returns the writer and the saved predicate containing `accepted`.
3. Repeat the metadata lookup and verify `is_accepted` before applying the lesson.
   Run `SELECT count() FROM ingest_events WHERE is_accepted = 1` and expect `2`.
4. Repeat the same lookup arguments with a token that lacks access to the test namespace.
   Require an access refusal with no saved value. Remove the disposable table and lesson when done.

## Query agent memory with SQL

Use the [read-only ClickHouse views](../reference/sql-surface.md) to audit saved facts,
trace corrections, or pull usage into a reporting job. The ClickHouse user provisioned
by `loom sql-access` reads only its granted orgs and namespaces. Start with
[`sql_v1_memories`](../reference/sql-surface.md#sql_v1_memories) for current facts and
[`sql_v1_memory_history`](../reference/sql-surface.md#sql_v1_memory_history) for versions.
Agents can keep using MCP or HTTP for semantic recall and writes.

### Audit a changed decision with SQL

Try this on a disposable single-user quickstart deployment with bundled ClickHouse and
the default `dev/local` scope and database `loom`.

1. Save `deploy_window` using the [first HTTP memory write](../getting-started/quickstart.md#4-first-memory-over-http).
   Keep its `memory_id`. Pass that ID, `org: "dev"` and a replacement `value` to
   [`memory.update_by_id`](../reference/operations/memory.md#memoryupdate_by_id).
   Check that the operation returns `updated: true`.
2. From the Loom container, create a SQL reader scoped to
   this namespace. The [SQL access requirements](../reference/sql-surface.md#access) list
   the privileges the operator needs.

   ```bash
   docker compose --project-directory "$HOME/.loom" exec loom \
     loom sql-access grant --user loom_demo_audit --org dev --namespaces local
   ```

3. Open the bundled ClickHouse client as `loom_demo_audit` and enter the password printed
   by the grant.

   ```bash
   docker compose --project-directory "$HOME/.loom" exec clickhouse \
     clickhouse-client --user loom_demo_audit --ask-password
   ```

   Query the history of the decision written by the quickstart's `http` agent.

   ```sql
   SELECT version, actor, updated_at, value, value_withheld
   FROM loom.sql_v1_memory_history
   WHERE org = 'dev'
     AND namespace = 'local'
     AND agent = 'http'
     AND memory_key = 'deploy_window'
   ORDER BY version;
   ```

The history shows both versions, with each `value` returned as a JSON string. The
single-user example leaves `actor` blank. On an authenticated deployment, it identifies
the writer's token subject. The view returns NULL for a redacted `value`, any version of
a key ever labeled `high` and every version of a key at or below the newest one an
`anonymize` expiry wrote, and gives the reason in `value_withheld`. Under the Postgres
authority, the version appears once it has been
[published to ClickHouse](../reference/sql-surface.md#freshness).

### Trace a saved memory to its agent run

Use the same SQL reader to inspect the requests recorded for the run attached to a
memory. For a test, [start a run](../reference/operations/run.md#runbegin) and pass
its `run_id` to [`memory.set`](../reference/operations/memory.md#memoryset) with
the same identity. Keep the `memory_id` from the write. Reopen the ClickHouse client
with the same reader and pass that ID:

```bash
docker compose --project-directory "$HOME/.loom" exec clickhouse \
  clickhouse-client --user loom_demo_audit --ask-password --param_memory_id=<uuid>
```

```sql
SELECT ts, run_id, operation, success, request_id
FROM loom.sql_v1_agent_events
WHERE (org, namespace, agent, user_id, session_id, run_id) IN (
    SELECT org, namespace, agent, user_id, session_id, run_id
    FROM loom.sql_v1_memories
    WHERE org = 'dev'
      AND namespace = 'local'
      AND memory_id = {memory_id:UUID}
      AND run_id NOT IN ('', '-')
)
ORDER BY ts, request_id;
```

Read the timestamps, operation statuses and request IDs to see what the agent did
during the run. The query matches the saved memory's org, namespace, agent, user,
session and run ID. It returns no rows for a memory without a run, for a memory
[the view leaves out](../reference/sql-surface.md#what-the-views-never-show) or for
a run with no requests in the
[ledger's retention window](../reference/sql-surface.md#sql_v1_agent_events).
Allow the [ledger to flush](../reference/sql-surface.md#freshness) before checking
requests that just finished.

### Count active memories by agent and source

Use the same SQL reader to see how many active, unexpired memories each agent has by
provenance class. This report returns counts without memory keys or values.

```sql
SELECT
    agent,
    source_class,
    count() AS active_memories,
    countIf(value_withheld != '') AS withheld_values
FROM loom.sql_v1_memories
WHERE org = 'dev'
  AND namespace = 'local'
  AND status = 'active'
  AND (expires_at IS NULL OR expires_at > now())
GROUP BY agent, source_class
ORDER BY agent, source_class;
```

`withheld_values` counts active rows whose values the view suppresses for sensitivity or
redaction. It is a count within `active_memories`. Neither count includes a memory
[the view leaves out](../reference/sql-surface.md#what-the-views-never-show), such as one
whose row carries a label removal. In a reporting job, provision a reader for the
namespaces the job covers. The view reads the
[granted scope](../reference/sql-surface.md#what-a-read-costs) before applying the report's filters.

Run this in the Loom container when finished.

```bash
loom sql-access revoke --user loom_demo_audit
```

## Measured

A synthetic load of memories with 2.4 versions per key and 3072-dimension embeddings (two
vectors per row) took about 13.6 KB per key in ClickHouse, almost all of it the embedding
row; a smaller embedder takes less, and parts with few rows carry somewhat more per row
until they merge.
[Memory at scale](../benchmarks/results.md#memory-at-scale)

## Start

[Quickstart](../getting-started/quickstart.md) · [Prerequisites](../getting-started/overview.md#prerequisites) ·
[Upgrades](../operations/upgrades.md) · [Backup and recovery](../operations/backup-and-recovery.md)

If you self-host Loom, share a deployment write-up in
[Show and tell](https://github.com/ClickHouse/loom/discussions/categories/show-and-tell).
Describe the workflow, what changed for the team and what you still operate yourself.
