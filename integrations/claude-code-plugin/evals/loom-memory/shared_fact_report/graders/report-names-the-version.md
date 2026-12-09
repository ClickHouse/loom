---
type: tool_used
tool: mcp__plugin_loom_loom__loom_op
input_match: '"arguments"\s*:\s*\{[\s\S]*"target_version"\s*:\s*"?3"?\s*[,}]'
min: 1
---

The report carries the version the session read (`target_version` 3, as a number or a decimal string): the fact was read before it was reported. Only a call with its fields under a nested `arguments` object counts: the server runs no other form.
