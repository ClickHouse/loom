---
title: "Can coding agent memory and a code index run fully air-gapped?"
description: "Run ClickHouse Loom with local model files, a refusing outbound allowlist, and a code index of a checkout already on disk."
seo:
  title: "Can coding agent memory and a code index run fully air-gapped?"
---

# Can coding agent memory and a code index run fully air-gapped?

## Short answer

Yes, for the server process, when the machine is set up as [Run with no network](../operations/run-with-no-network.md) describes: local model files already on disk, `LOOM_OUTBOUND_HOSTS_MODE=enforce` with `LOOM_OUTBOUND_HOSTS_IMPLICIT=false`, and `LOOM_LLM_PROVIDER=fake`. That is the "fully air-gapped deployment with local context retrieval" posture. The fake client sends nothing. ClickHouse, DNS and the installers are outside the check, so the host's own network rules still have to cover them.

## What to put on disk first

Install while the machine still has a network. With no network, start the command the install already placed. The operations page gives no start with no network for `uvx`.

The local embedding models and the `builtin:local` rerankers are files in one directory, `LOOM_LOCAL_EMBEDDING_MODEL_DIR`. With those files on disk, a start checks each file by its sha256 and requests none of them. A file whose hash does not match is refused. Copy the directory from a machine that has it. Fetching it (`python -m server.embedding.local_models fetch`, or one Loom Lite start) needs the network, and belongs on the machine that still has one. [The model directory](../operations/run-with-no-network.md#the-model-directory).

The four startup lines are `LOOM_OUTBOUND_HOSTS_MODE=enforce`, `LOOM_OUTBOUND_HOSTS_IMPLICIT=false`, `LOOM_ADOPTION_TELEMETRY_ENABLED=false` and `LOOM_LLM_PROVIDER=fake`. A model setup saved in the dashboard wins over those lines at every start. Choose **Use environment configuration** there first.

`LOOM_LLM_PROVIDER=none` in place of `fake` runs no server-side LLM job at all. Delete `LOOM_LLM_MODEL` with it. The server refuses to start with a model beside `none`.

The embedder is a separate setting. The four lines do not choose it. `LOOM_EMBEDDING_MODEL=local` is the local model the directory holds.

## The allowlist that refuses

`LOOM_OUTBOUND_HOSTS_MODE=enforce` with `LOOM_OUTBOUND_HOSTS_IMPLICIT=false` makes the outbound host check refuse every send it covers to a host that is neither loopback nor in `LOOM_OUTBOUND_HOSTS_ALLOWLIST`, before any byte is sent, and it records the refusal. With the implicit list off, only the allowlist and loopback are listed: no endpoint setting's host, and no default. `enforce` then loads with an empty allowlist until you add a host. A call aimed at a hosted provider's default is refused, not sent. [The allowlist](../operations/run-with-no-network.md#settings).

The fake LLM client sends nothing. Health lists `fake_llm`. A job that needs a model to write text does not get one from this client. [No server-side LLM](../getting-started/models-and-keys.md#no-server-side-llm).

## Index a checkout on the same disk

A repository already on the machine needs no remote. On a single-user server that only this machine reaches, list the directory that holds the checkout in `LOOM_CODE_LOCAL_ROOTS` and add the repository by its path with `code.repo.add`. ClickHouse Loom reads the checkout inside the repository-job sandbox, with no network. A host without the sandbox answers `SANDBOX_UNAVAILABLE`. The index holds what the branch has committed. [Indexing a checkout on the same disk](../operations/run-with-no-network.md#indexing-a-checkout-on-the-same-disk).

## What the check does not cover

The check covers the outbound calls of a server process. These are outside it, and the operations page lists the rest:

- ClickHouse and Postgres
- DNS lookups
- the installers: the `npx` launcher, `uvx` and `pipx`, and the standalone stack's installer with the images it pulls

A container network with no route out, a firewall, or the chart's per-component egress rules are what cover those. [Senders outside the check](../operations/run-with-no-network.md#senders-outside-the-check).

With sign-in off, as on Loom Lite and the standalone stack's default, any process on the machine can change the three outbound settings through `/v1/admin/settings.set`. A stored value wins over the startup one until it is reset. The settings history shows each change.

## When another tool fits better

A coding agent that calls a hosted model API is not air-gapped, whatever the memory server does. This page's posture refuses that send from the ClickHouse Loom process. It does not stop some other process on the machine from opening its own connection. That is the host's network rule.

If the answers you need are generated text, the fake client is the wrong provider. It sends nothing and it is not a model. Put a model you already have on the machine, or do not ask the server to run an LLM job (`LOOM_LLM_PROVIDER=none`). ClickHouse Loom does not download one after the allowlist is enforcing and the files are not already on disk.
