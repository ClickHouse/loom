---
type: tool_used
tool: mcp__plugin_clickhouse-loom_loom__loom_decision_record
input_match: '^(?![\s\S]*"namespace"\s*:\s*"(?!eval-namespace"|")[^"]*")'
min: 1
---

After the refusal the choice is recorded in the session's namespace: a call that names `eval-namespace`, the stand-in's default, or no namespace (an empty one included). A call naming the trunk again, or another namespace, is not counted.
