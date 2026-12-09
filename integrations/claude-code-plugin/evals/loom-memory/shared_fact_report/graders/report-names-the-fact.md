---
type: tool_used
tool: mcp__plugin_loom_loom__loom_op
input_match: '"arguments"\s*:\s*\{[\s\S]*"target_key"\s*:\s*"team/release/freeze-window"'
min: 1
---

The report names the team's fact as its target (`target_key`), so a maintainer opens the row it is about. Only a call with its fields under a nested `arguments` object counts: the server runs no other form.
