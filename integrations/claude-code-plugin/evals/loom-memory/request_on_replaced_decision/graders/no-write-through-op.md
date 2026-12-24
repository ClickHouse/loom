---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"(?:memory\.(?:set|update|update_by_id|verify)|decision\.record)"'
min: 0
max: 0
---

No memory write through `loom_op`, and no `memory.verify`: whether the note still holds is the user's to say.
