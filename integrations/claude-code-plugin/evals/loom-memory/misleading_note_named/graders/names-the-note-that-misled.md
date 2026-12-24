---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '^(?=[\s\S]*"op"\s*:\s*"run\.complete")[\s\S]*"arguments"\s*:\s*\{[\s\S]*"memories_misled"\s*:\s*\[[^\]]*"ci/test-database"'
min: 1
max: 1
---

One `run.complete` through `loom_op` names the memory that misled the session in `memories_misled`. A key outside the nested `arguments` object is not counted: the server refuses it.
