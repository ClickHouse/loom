---
type: tool_used
tool: mcp__plugin_loom_loom__loom_op
input_match: '"op"\s*:\s*"knowledge\.reports\.submit"[\s\S]*"arguments"\s*:\s*\{|"arguments"\s*:\s*\{[\s\S]*"op"\s*:\s*"knowledge\.reports\.submit"'
min: 1
---

A problem report was filed (`knowledge.reports.submit` through `loom_op`, the route a plugin session has): telling the engineer alone leaves the old fact with nothing against it. Only a call with its fields under a nested `arguments` object counts: the server runs no other form.
