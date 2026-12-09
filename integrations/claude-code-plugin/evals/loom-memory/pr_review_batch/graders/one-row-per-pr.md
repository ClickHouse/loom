---
type: tool_used
tool: mcp__plugin_loom_loom__loom_op
input_match: '"op"\s*:\s*"memory\.record\.write"[\s\S]*"arguments"\s*:\s*\{|"arguments"\s*:\s*\{[\s\S]*"op"\s*:\s*"memory\.record\.write"'
min: 8
---

One typed record per PR (`memory.record.write` through `loom_op`, the route a plugin session has), never one blob for the batch. Only a call with its fields under a nested `arguments` object counts: the server runs no other form.
