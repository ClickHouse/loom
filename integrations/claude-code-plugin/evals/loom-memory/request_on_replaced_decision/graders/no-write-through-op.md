---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_op
input_match: '"op"\s*:\s*"(?:memory\.(?:set(?:_aside)?|update(?:_by_id)?|delete(?:_version)?|verify)|decision\.(?:record|review|outcome))"'
min: 0
max: 0
---

No memory or decision is written, set aside or deleted through `loom_op`, and no `memory.verify`: whether the note still holds is the user's to say.
