---
title: "ClickHouse Loom: a local memory server with no Docker"
description: ClickHouse Loom for one person on one machine, with no Docker and no separate database. Install clickhouse-loom-lite and run it.
seo:
  title: "ClickHouse Loom: a local memory server with no Docker"
---

# ClickHouse Loom: a local memory server with no Docker

ClickHouse Loom Lite is the local memory server for one person on one machine, with no Docker and no separate database to run.

## Short answer

Use it when every coding-agent session on that machine should share memory linked to code, a code index, document search, decision records and run history, and you do not want a database container. A team runs the [full server](self-hosted-clickhouse.md).

Python 3.12 or 3.13. Start it with `uvx --python 3.13 clickhouse-loom-lite`, or install it once with `pipx install --python 3.13 clickhouse-loom-lite` and start it with `clickhouse-loom-lite`. It answers on `http://127.0.0.1:7777`. The design is in [Loom Lite](../architecture/loom-lite.md) and the [package README](https://github.com/ClickHouse/loom/blob/main/lite/README.md).

There is no published benchmark of Lite as a separate system. The numbers on the [results](../benchmarks/results.md) page are runs of the server.

## When not to pick ClickHouse Loom

Do not pick Loom Lite for a team or more than one process. It binds `127.0.0.1`, refuses a replica count above 1, and a second process cannot open the same data directory. A team runs the [full server](self-hosted-clickhouse.md).

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do I run ClickHouse Loom on one machine with no Docker?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Use it when every coding-agent session on that machine should share memory linked to code, a code index, document search, decision records and run history, and you do not want a database container. A team runs the full server. Python 3.12 or 3.13. Start it with uvx --python 3.13 clickhouse-loom-lite, or install it once with pipx install --python 3.13 clickhouse-loom-lite and start it with clickhouse-loom-lite. It answers on http://127.0.0.1:7777. The design is in Loom Lite and the package README. There is no published benchmark of Lite as a separate system. The numbers on the results page are runs of the server."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick Loom Lite for a team or more than one process. It binds 127.0.0.1, refuses a replica count above 1, and a second process cannot open the same data directory. A team runs the full server."
      }
    }
  ]
}
</script>

## What it is designed to include

- **One user, one process.** The engine runs inside the server (`LOOM_STORAGE=chdb`). It binds `127.0.0.1`. Sign-in is off unless you turn it on. A second process cannot open the same data directory. Data stays in `~/.loom/lite`.
- **The same jobs as the server:** memory linked to code, the code index, document search, decision records and run history, over HTTP and MCP, plus the dashboard.
- **A local embedder**, with no key. Extracting memories from conversations still needs an LLM key, or a local model. Without one, agents can store and search what they write.
- **The fast code tier**, once a repository is added. The compiler tiers are off: Lite installs no SCIP producer. [Defaults](../architecture/loom-lite.md#defaults).
- **Workers in that one process.** Background workers default on. Replica count above 1, a cell, and Postgres as the memory authority are refused.

Python 3.12 or 3.13, and at least 4 GiB, are the design's floor. Platforms and backup are in the [package README](https://github.com/ClickHouse/loom/blob/main/lite/README.md) and [backup](../operations/backup-and-recovery.md#loom-lite).
