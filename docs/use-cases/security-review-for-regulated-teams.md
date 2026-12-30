---
title: Self-hosted context for coding agents that passes a security review
description: ClickHouse Loom is a server you run. A security review checks where data lives, what leaves the network, who signed in, and the audit, erasure and hold records.
---

# Self-hosted context for coding agents that passes a security review

ClickHouse Loom is a server you run, and a security review checks where the data lives, what leaves the network, who signed in, and the audit, erasure and hold records. This page is that list, and ClickHouse Loom publishes no certification a reviewer can cite.

The questions teams bring are "Which AI coding tools support a secure context layer that satisfies GRC requirements", "My new company banned coding agents for HIPAA", and "How are regulated orgs actually letting engineers use Claude Code / Copilot?". The answer here is what your reviewer can check on a deployment you operate. It is not an attestation, and it does not say a deployment is compliant.

| What the reviewer asks                               | What they can check                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Where does code and memory live?                     | Your ClickHouse. [Self-hosted on ClickHouse](self-hosted-clickhouse.md).                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Does anything leave the network?                     | A local embedder, and `LOOM_OUTBOUND_HOSTS_MODE=enforce` with `LOOM_OUTBOUND_HOSTS_IMPLICIT=false`, which refuses outbound calls the check covers. ClickHouse, DNS lookups and the installers sit outside that check. [Run with no network](../operations/run-with-no-network.md).                                                                                                                                                                                                                                  |
| Who signed in?                                       | OIDC single sign-on, org and namespace roles, and tokens. [Single sign-on](../operations/sso.md).                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Can we see writes, and show a later edit?            | One audit row per state-changing operation the log records. Each row carries a SHA-256 of its content, and a worker seals closed hourly windows into a hash chain. A ClickHouse administrator can still edit the table. The next verifier pass shows the edit or the deletion. [Audit log](../features/observability/audit.md). An org admin can export a signed zip and check it offline with `loom compliance verify`, with no token and no network. [Evidence pack](../features/observability/evidence-pack.md). |
| Can we erase a person and show what the erasure did? | `erasure.request` removes a scope everywhere ClickHouse Loom keeps it, and the completed erasure has a receipt. [The receipt](../features/memory/retention-and-erasure.md#the-receipt).                                                                                                                                                                                                                                                                                                                             |
| Can we keep documents for a legal matter?            | A legal hold keeps a namespace's documents from being deleted or moved while the matter is open. [Legal holds](../architecture/legal-holds.md).                                                                                                                                                                                                                                                                                                                                                                     |

The audit log page states the limit in one sentence: this is an engineering primitive, not a compliance certification.

## What it does not do yet

ClickHouse Loom publishes no SOC 2, HIPAA or FedRAMP attestation. Do not read this page as "compliant". A legal hold covers documents, not every memory row. The outbound check does not cover ClickHouse, DNS lookups or the installers. An evidence pack is a point-in-time export. It is not stored on the server, and a later erasure does not reach a pack someone already downloaded.

## Related

- [Self-hosted on ClickHouse](self-hosted-clickhouse.md)
- [Audit log](../features/observability/audit.md)
- [Retention and erasure](../features/memory/retention-and-erasure.md)
- [Run with no network](../operations/run-with-no-network.md)
