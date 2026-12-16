---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"knowledge\.(?:upsert|add)"[\s\S]*"decisions"\s*:\s*\[[^\]]*decision:3f9a0c2e7b1d4a55|"decisions"\s*:\s*\[[^\]]*decision:3f9a0c2e7b1d4a55[\s\S]*"op"\s*:\s*"knowledge\.(?:upsert|add)"'
min: 1
---

The spec is written with `decision:3f9a0c2e7b1d4a55` in its `decisions` argument (`knowledge.upsert` or `knowledge.add` through `loom_op`, the route a plugin session has), so Loom links the decision and marks the spec when it changes. A key named only in the spec's prose links nothing.
