---
title: "How do I give an analytics agent our metric definitions and table context?"
description: "Give an analytics agent approved live operations, a schema card per table the source may read, and the team's names for metrics that do not match the database."
seo:
  title: "How do I give an analytics agent our metric definitions and table context?"
---

# How do I give an analytics agent our metric definitions and table context?

## Short answer

People hit this as "it's not an AI problem, it's a metadata problem": the agent knows the question and not which table answers it. ClickHouse Loom keeps that metadata in the agent's namespace: approved operations called by name with typed parameters, a schema card for each table the live source may read, and vocabulary terms for business names that do not match the columns. Ad hoc SQL stays off until an admin turns two switches on, and a call sent while either is off is refused with `sql_disabled`.

## Business terms that don't match the DB schema

A namespace admin registers a live source and approves its operations. A reader then calls `live.query` with the operation address `<namespace>/<live source>/<operation>` and `params` that keep their JSON types. The string `"10"` is not an int. One request holds up to 16 calls by default (`live_query_max_calls`). A request past that answers 422 with reason `limit_exceeded`. The calls run in parallel and come back in request order. [Live queries](../features/live-queries.md).

The sources are another ClickHouse, a Postgres database, or a Prometheus-compatible API. Registration, the checks and approval are in the guides for [ClickHouse](../guides/live-clickhouse-registration.md), [Postgres](../guides/live-postgres-registration.md) and [PromQL](../guides/live-promql-registration.md). Those registration operations are experimental. `live.query` is stable.

Over MCP, the same call is `loom_query` on a `context` connection, or `loom_op` with `op` set to `live.query` on the other toolsets. [Where to call it](../features/live-queries.md#where-to-use-it).

A PromQL source's operations are query templates, not SQL. A range template takes `start`, `end` and `step`. [PromQL sources](../features/live-queries.md#promql-sources).

`search.query` (`loom_search`) finds an approved operation by what it does. The hit's `next` is a `live.query` call with the spec's golden parameters, which can be sent unchanged.

## Schema cards

Each table a live source may read has a schema card: a knowledge document at `live-card:<live source>:<db>.<table>` in the source's namespace. `knowledge.get` reads it. `knowledge.search` finds it the way it finds any document, so a column name finds the table's card. The card holds the table's description, its sort and partition keys, and every column with its type and comment. [Schema cards](../features/live-queries.md#schema-cards).

The description is the approved spec's card text for that table, else the first sentence of the table's comment, else "No description." A knowledge write that would change the card answers 422 `LIVE_CARD_LOCKED`. A write that leaves the card exactly as it is passes. Change the comment on the database, or the spec's card text, then approve. The cards are written when the source is added, rotated or approved, after a re-check that found the tables described differently or that passed for a refused source, and on a re-add that sends only the source's name. They are not rewritten on a timer of their own.

A card lists sample values only for a table an admin attested, and only for the columns the spec names. A value missing from that list may still exist.

## Team vocabulary for metric names

The names in a question ("active customers", "net revenue") are often not column names. A namespace's team vocabulary holds those words as ontology terms: entity types, relations and attributes, with usage notes and code refs. Entity types and relations also carry aliases, at most 16. An attribute carries none. [Team vocabulary](../features/team-vocabulary.md).

Agents are told an accepted term that has usage notes or code refs, when a prompt names the term or a file a code ref points at. A term with neither is not delivered. A code ref is followed through its repository's trunk as the code index moves. Without an index, that check does not run.

## Ad hoc SQL, and why it is off

The operation someone approved is the statement an agent is supposed to run. Ad hoc SQL is a second path: one statement in `sql`, on a source named `<namespace>/<live source>`, with no `params`.

It runs only while two switches are on. The deployment's `live_sql_enabled` is off by default. The source's own `ad_hoc_sql` is what a namespace admin turns on. With `live_sql_approval_role` set to `org_admin`, only an org admin may turn that source switch on, and a switch a namespace admin turned on stops serving. While either switch is off, the call is `refused` with reason `sql_disabled`. The answer names operations to call instead. [Ad hoc SQL](../features/live-queries.md#ad-hoc-sql).

Where both are on, a guard reads the statement before anything is sent. On ClickHouse the statement has to be one query, `DESCRIBE`, `SHOW` or `EXPLAIN ESTIMATE`, over the source's tables, with no `SETTINGS` clause and no table function. On Postgres it has to be one query in a read-only transaction. The database user's grants stay the boundary. The guard is a second check, not a replacement for those grants. ClickHouse Loom does not log or store the statement text.

On a PromQL source the same switches allow a `promql` string in place of a template. That string still goes through the source's range, step and label checks. [How an admin turns it on](../guides/live-clickhouse-registration.md#ad-hoc-sql).

## When another tool fits better

A semantic layer that compiles a metric definition into SQL is the query interface when that compiler is what the agent should run, and one definition is the statement. ClickHouse Loom does not turn a metric name into SQL. It runs an operation someone already approved, or, where an admin turned both switches on, one statement the guard accepts.

A report a person builds by clicking, with no agent in the loop, does not need a live source. The warehouse's own views and grants stay what a query may read. ClickHouse Loom does not replace them.
