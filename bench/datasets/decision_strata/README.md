# Public decision stratum

The public decision stratum is a set of synthetic items and the decisions they state, written
for Loom. `bench/decision_strata.py` reads it by default: `check` runs the free checks, and a
paid `run` mines the meeting and document items on a live server and scores the mined
decisions against the gold decisions by quote position ([method](../../../docs/benchmarks/methodology.md#decision-strata),
[commands](../../../docs/benchmarks/running.md#decision-strata)).
`tests/unit/test_decision_strata_gold.py` checks the set on every change.

## The organisation

Acme is an invented company of about forty people that makes a booking app for sports
clubs: members book courts, lanes and pitches, and club admins run their sites from an admin
console. Every person, club, product and system in the items is invented. Places and tools
are named by what they are ("the payments provider", "the shared inbox"), never by a brand.

## People

Every speaker, and every person a gold decision names, is one of these:

| Name    | Role                        |
| ------- | --------------------------- |
| Grace   | Chief executive             |
| Ines    | Chief technology officer    |
| Priya   | Head of product             |
| Hannah  | Finance and operations      |
| Zara    | People lead                 |
| Marco   | Engineering manager, mobile |
| Mateo   | Mobile engineer             |
| Yuki    | Frontend engineer           |
| Arjun   | Backend engineer            |
| Felix   | Backend engineer, payments  |
| Tomas   | Platform engineer           |
| Nikolai | Site reliability lead       |
| Kenji   | Data engineer               |
| Omar    | Security engineer           |
| Sofia   | Quality lead                |
| Amara   | Product designer            |
| Lena    | Support lead                |
| Aisha   | Customer success manager    |
| Rafael  | Sales lead                  |
| Chloe   | Marketing manager           |

## Items

`items.jsonl` holds one item per line, in the shape the harness reads: `id`, `origin`, `set`,
`title`, `said_at`, `licence` and either `turns` (`speaker`, `at`, `text`) or, for a
document, `text`. Every time is UTC.

| Origin     | What an item is                                                                                                                            |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `meeting`  | A meeting transcript of 20 to 60 turns, one turn per time a person speaks                                                                  |
| `chat`     | A chat thread, one turn per message                                                                                                        |
| `email`    | An email thread, one turn per message                                                                                                      |
| `issue`    | An issue thread: each comment is a turn, and so is each field change ("Changed the assignee to Yuki.")                                     |
| `document` | A design document, plan or policy: plain paragraphs with no markup, so the text the server reads from the uploaded file is the item's text |

Most items belong to one of twenty workstreams, each a `set`: a design document or policy,
the meeting that settles its open points and restates or changes some of the document's
decisions, the chat thread, issue and follow-up email that restate the meeting's decisions,
and later threads that change the document. The other items stand alone (`set` is empty);
some of them state no decision at all.

Each origin covers an explicit decision with its decision maker named ("Grace decided ...")
or speaking ("I've decided ..."), a decision announced by someone who did not make it, owner
commitments with an absolute and with a relative due date, proposals nobody took up, a
rejected option, questions, hypotheticals, and a later change of an earlier decision.

## Gold

`gold.jsonl` holds one gold decision per line: references into its item and no words of it.

- **A decision** is a choice the item states as settled: what a group or a person will do,
  or will not do, and commitments a person takes on ("I'll send the list by Friday"). A
  proposal nobody took up, a question, a hypothetical, an opinion, a status update and a
  description of how something works are not decisions. A rejected option belongs to the
  decision that chose another.
- **`support`** covers each sentence that states or confirms the decision: the statement, a
  recap, an acknowledgement such as "Will do.", or an issue's field change that carries it
  out. A change of a decision within one item is one gold decision, supported by both
  statements, with the values the item states last.
- **`maker`** names who decided: the span of the name, or the whole turn when the speaker
  decides ("I've decided ..."). An announced decision names the person who made it, never
  the person who announced it. A decision several people reached together names nobody.
- **`owner`** names who carries the decision out, the same way: the name, or the whole turn
  for "I'll ...".
- **`due`** is the date by which the decision is to be carried out, or the date it takes
  effect, as the item states it. A relative date ("tomorrow", "by Friday", "within ten days")
  resolves against the time of the turn that says it, not the item's start; a document's
  against its `said_at`.
- **`same_as`** joins the statements of one decision across the items of a set. A later item
  that restates or changes a decision points at each earlier item's statement of it, in
  said-time order: a document's decision restated or changed in the meeting, a meeting's
  decision restated in its chat thread and issue, a meeting's decision restated in the
  follow-up email, a document's decision changed by a later chat thread or issue. An email
  item is only ever the later item of a meeting and its follow-up.

Each origin holds more than 110 gold decisions, so it keeps at least 100 after a verifier
rejects some, and at least 30 that name an owner and 30 same-decision item pairs, so owner
and lineage recall can be measured on every origin. A run loads only the meeting and
document items; in each workstream a meeting restates or changes two of the document's
decisions, so those two origins also hold more than 30 same-decision item pairs between
the items a run loads.

## How the items and gold were written

The items and their gold were drafted together with AI assistance, one workstream at a
time from a list of the decisions it should hold, each decision marked in the text as it
was written and its offsets computed from the marks. No miner's output was read. Every
row reads `"provenance": "unverified"`, so no origin can pass the gate until people have
verified its rows.

## Verifying the gold

Only `person_verified` gold counts at the paid gate, and an origin passes only with at least
100 of them. To verify rows:

1. Read each row against its item: the support covers where the item states the decision,
   the maker and owner name the right person, the due date resolves to the right day, and
   each `same_as` pointer names the same decision in the other item.
2. Read the item for decisions that have no row.
3. For a row that holds, set `"provenance": "person_verified"` and `"by"` to your
   pseudonymous key (at most 128 characters, never a name). Correct a wrong row before you
   verify it, or delete it. Add a missing decision with `"provenance": "person_written"`
   and your key. A same-decision item pair counts only once the rows on both of its items
   are verified, so verify a row together with the rows its `same_as` pointers name.
4. Run `PYTHONPATH=$PWD .venv/bin/python bench/decision_strata.py check --minimum 100`,
   which prints nothing for a sound set. Then run `check --scored`, which lists what each
   origin a run loads still lacks before a paid run can score it: 100 person-verified gold
   decisions, 30 of them naming an owner, and 30 same-decision item pairs between the items
   a run loads.
5. Any edit changes the gold version, and `release-check` fails until the committed result
   carries the new one. While that result reads `not_run` on every origin, as it does until
   a paid run's result is committed, score a run over no origins and write it with `gate`,
   which rewrites `docs/benchmarks/decision-strata.json` and its page with the set's gold
   version and counts:

   ```bash
   PYTHONPATH=$PWD .venv/bin/python -c 'from bench import decision_strata as b; print(b.dump_json(b.score(b.load_dataset(b.DATASET), (), [], {}, "")), end="")' > /tmp/not-run.json
   PYTHONPATH=$PWD .venv/bin/python bench/decision_strata.py gate --results /tmp/not-run.json --write
   ```

   Commit the set, the result and the page together with a sign-off (`git commit -s`).

Once a paid run's result is committed, any edit needs a new paid run before `release-check`
passes again.

## Licence

The items and the gold were written for Loom and are released under the repository's
[Apache License 2.0](../../../LICENSE). Every item's `licence` reads `synthetic`.
