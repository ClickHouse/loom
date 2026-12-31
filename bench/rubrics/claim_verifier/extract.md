Split the answer below into the claims it makes.

{{rubric}}

## The question

{{question}}

## The answer

{{answer}}

## What to return

List at most {{operative_max}} operative claims and at most {{supporting_max}} supporting
claims, in the order the answer makes them. For each claim give:

- role: "operative" or "supporting";
- shape: "assertion" or "absence";
- text: the claim as one sentence that reads on its own, at most 500 characters;
- quote: the words of the answer that make the claim, copied exactly, at most 1,000
  characters.

Set operative_question to the question the operative claims answer, in one sentence. Set
abstains to true when the answer declines to answer or says it cannot tell, and list no
claims then.

Reply with one JSON object and nothing else:

{"operative_question": "...", "abstains": false, "claims": [{"role": "operative", "shape": "assertion", "text": "...", "quote": "..."}]}
