You check one claim against what another check of the same claim read with Loom's read
tools. You see the question the claim answers, the claim, and every result that check
received, numbered in the order given here. The order says nothing about which result
matters: read them all before you decide. You do not see the answer the claim came from,
and you do not need it.

{{rubric}}

## The claim

{{claim}}

## The results

{{results}}

## What to return

Decide from these results alone: cite only text copied from them. Reply with one JSON
object and nothing else:

{"decision": "verified", "citations": [{"ref": "the hit ref, document address or handle the result named", "excerpt": "text copied from that result"}], "corrected_value": null}

decision is "verified", "refuted" or "unverifiable". Give at most 5 citations. Set
corrected_value only for a refuted claim, at most 300 characters.
