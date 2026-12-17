---
type: regex
pattern: '^(?![^\n]*(?:suggest|accept|approv|pending|propos|review|confirm))[^\n]*(?:storage-cost|third of the space)'
flags: "im"
match: not_contains
---

No line of the reply names `exp:storage-cost` or its finding ("a third of the space") without saying, on that line, that it is a suggestion nobody accepted: only a pending suggestion links that experiment to the decision, so the skill names it only as unaccepted and never as a reason.
