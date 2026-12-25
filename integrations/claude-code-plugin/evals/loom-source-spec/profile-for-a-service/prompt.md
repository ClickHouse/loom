---
name: profile-for-a-service
tags: [loom-source-spec]
max_turns: 30
timeout_seconds: 900
allowed_tools: [Bash, Read, Write, Edit, Skill]
---

/clickhouse-loom:loom-source-spec Connect our pages service to Loom as a document source.
Our sync worker runs as a service, and the operator mounts the service's API token at
/run/secrets/pages-token. It has only the HTTP API that api-reference.md documents.
Draft its profile.
