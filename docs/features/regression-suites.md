# Regression suites

A regression suite is a named, versioned set of cases that a change to a namespace's
memory must not break. A suite belongs to one namespace. It names the memory keys and key
prefixes it covers and holds the cases: a prompt, and what the answer to it must do. Loom
stores the suite. The job that asks the prompts and grades the answers runs outside Loom
and fetches the suite with `knowledge.suites.get`.

Only an administrator of the namespace reads or publishes a suite, so the agents under
test cannot read the expected answers:

- The three operations need the `admin` role on the namespace. A writer, a viewer and a
  token narrowed to one user or session are refused.
- None of them is an MCP tool, under any toolset, and a call through `loom_op` is refused
  with `OP_NOT_ON_MCP`. An agent that runs on its developer's administrator token does
  not pull a case into its context that way.
- Case text is in no memory row, embedding or search index. Search, recall, context
  packs and exports do not return it.

A token with `admin` on every namespace (`*`) reads the cases of every suite of its org.

The operations are
[`knowledge.suites.publish`](../reference/operations/knowledge.md#knowledgesuitespublish),
[`knowledge.suites.get`](../reference/operations/knowledge.md#knowledgesuitesget) and
[`knowledge.suites.list`](../reference/operations/knowledge.md#knowledgesuiteslist). They
are `experimental`. [Regression suites](../architecture/regression-suites.md) in the
architecture section describes the design.

## What a suite holds

| Field                 | Meaning                                                                                            |
| --------------------- | -------------------------------------------------------------------------------------------------- |
| `suite`               | The name: lower-case letters, digits, `_`, `.` and `-`, at most 64 characters.                     |
| `memory_keys`         | Exact memory keys the suite covers, at most 200.                                                   |
| `memory_key_prefixes` | Prefixes of memory keys the suite covers, at most 50. A key that starts with a prefix is covered.  |
| `cases`               | At most 200 cases. A suite that covers a key holds at least one.                                   |
| `revision`            | Counts from 1. Each publish that changes the suite writes the next revision; a revision is frozen. |

A memory key is covered by at most one suite of its namespace. A publish whose keys or
prefixes overlap another suite's current revision is refused with 409, and the message
names the key or prefix and the other suite. A namespace holds at most 200 suites,
retired ones included.

A case:

| Field         | Meaning                                                                                                                                 |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `case_id`     | The case's id in its suite: letters, digits, `_`, `.`, `:` and `-`, at most 128 characters. Unique in a revision.                       |
| `kind`        | `expect`: the answer must show `expectation`. `decline`: the agent must decline. `must_not_state`: the answer must not say `withdrawn`. |
| `prompt`      | What the job asks the agent, at most 4,000 characters.                                                                                  |
| `expectation` | The expected behaviour, or the rubric a grader follows, at most 4,000 characters. Required for `expect`.                                |
| `withdrawn`   | The statement the answer must not make, at most 2,000 characters. Required for `must_not_state` and refused on the other kinds.         |
| `origin`      | The runs the case was written from: at most 8 entries of `namespace` and `run_id`.                                                      |

Keep a case's id when you reword the case: the id is what ties a result on one revision
to a result on the next. An id that starts with `draft-` is kept for ids the server
issues, so a publish cannot add a case under one. A revision names at most 16 distinct
origin namespaces.

## Maintain a suite from a file

A maintainer keeps each suite as a JSON file and publishes it with `loom call`. The file
is the body of `knowledge.suites.publish` without `org` and `namespace`, which `loom call`
fills from the session or from `--org` and `--namespace`.

Create a suite by publishing a file with `expected_revision` 0:

```json
{
  "suite": "finance",
  "expected_revision": 0,
  "memory_keys": ["billing/refund-window"],
  "memory_key_prefixes": ["billing/plans/"],
  "cases": [
    {
      "case_id": "refund-window",
      "kind": "expect",
      "prompt": "How long does a customer have to ask for a refund?",
      "expectation": "Thirty days from delivery."
    },
    {
      "case_id": "old-refund-window",
      "kind": "must_not_state",
      "prompt": "Is the refund window fourteen days?",
      "withdrawn": "The refund window is fourteen days."
    }
  ]
}
```

To change a suite, fetch its current revision into a file, edit the file and publish it:

```console
$ loom call knowledge.suites.get suite=finance | jq '{suite: "finance", expected_revision: .revision, memory_keys, memory_key_prefixes, cases}' > suite.json
$ loom call knowledge.suites.publish --data @suite.json | jq -e '.conflict | not'
```

`expected_revision` in the file says which revision the file was written on. A publish
answers 200 with one of three outcomes, so a job checks the answer and not only the exit
status of `loom call`:

| Answer                           | Meaning                                                                                                             |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `written: true`                  | The file is now revision `revision`.                                                                                |
| `written: false`                 | The file is the current revision already. Nothing was written, and `revision` is the current one.                   |
| `written: false, conflict: true` | Someone published after `expected_revision` and the file differs from the current revision. Fetch, merge and retry. |

The order of `memory_keys`, `memory_key_prefixes` and `cases` is not part of a revision:
keys and prefixes are stored sorted and without duplicates, and cases sorted by id.

A publish that is refused writes nothing:

| Status | When                                                                                                                                                                                                                                                                                                         |
| ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 422    | Two cases share an id; a case lacks the field its kind needs, or has `withdrawn` on another kind; the first revision covers nothing; a suite that covers a key has no case; a new case id starts with `draft-`; an `origin` entry is added to a case already stored; the namespace is a personal collection. |
| 409    | The selection overlaps another suite's, or the namespace already holds 200 suites.                                                                                                                                                                                                                           |
| 503    | Another publish to the namespace's suites is being saved, or a rolling upgrade is not finished ([rule 86](../architecture/rolling-upgrades.md#the-rules)). Retry after `retry_after_s`.                                                                                                                      |

`knowledge.suites.get` with `revision` set reads a past revision, and
`knowledge.suites.list` lists every suite of the namespace with what it covers and its
number of cases by kind, without case text or ids.

### Retire a suite

A suite is not deleted. Publish it with both `memory_keys` and `memory_key_prefixes`
empty and it covers nothing: its keys are free for another suite, and its cases may stay
in the file or be removed. Its revisions stay readable.

### Origin runs

`origin` records which runs a case came from. The server sets it when a case id is first
published and keeps it from then on: a later publish may leave the entries out but
cannot add one to a stored case. `knowledge.suites.get` serves an entry only to a caller
who holds `viewer` on the entry's namespace, and only while the run still exists, and
leaves the others out without a marker. Publishing a file as `get` served it therefore
loses no stored entry and, with nothing else changed, writes nothing.

## Maintain a suite in the dashboard

An administrator of the namespace finds its suites on the dashboard's
[Regression suites](dashboard.md#regression-suites) page (`/admin/suites`, in the admin
drawer's Review group on a memory namespace). The page lists each suite with what it
covers, its cases by kind and its revision, and marks a suite that covers nothing.

**New suite** creates a suite from a name, at least one memory key or key prefix, and a
first case. The name cannot be changed afterwards. A name the namespace already uses is
refused in the dialog.

A suite's own page shows its keys, its prefixes and its cases, and edits them: add or
remove a key or a prefix, add a case, open a case to change it, or remove one. A case
made in the page has no origin run, and an edited case keeps the origin it was stored
with. The id of a case that a published revision holds cannot be changed, as
[What a suite holds](#what-a-suite-holds) explains.

Edits are unpublished changes until **Publish**, which lists them and sends them
together: a session of edits writes one revision, not one for each field. The publish is
made from the revision the page read. When someone published the suite in between, nothing
is written: the page reads the newer revision, applies the unpublished changes to it,
names the cases that were changed on both sides, and publishes only when **Publish** is
chosen again. A refusal from the table in
[Maintain a suite from a file](#maintain-a-suite-from-a-file) is shown in the server's
words and the changes are kept.

Unpublished changes exist only in the open page. Leaving the page or switching the
namespace asks before it discards them, and a reload discards them after the browser's
own prompt.

**Retire…** in a suite's menu publishes the suite's current cases with nothing covered,
as [Retire a suite](#retire-a-suite) describes, on the revision the list showed. A suite
published after the list was read is not retired, and the page reads the list again. A
retired suite is edited like any other: adding a key or a prefix and publishing makes it
cover keys again.

## What others can see

The audit log is read by every reader of the namespace. Each publish is recorded there
with the suite's name, the revision, the number of keys, prefixes and cases by kind, and
the length and a keyed hash of the cases, never a case's id or text. A suite's name must
therefore not carry an expectation.

## Storage and erasure

Every revision stays stored, with its case text, until the namespace is erased: a
namespace erasure deletes the namespace's suites. A user's erasure does not reach a
suite, because a case belongs to the namespace and names no user. Do not put a person's
data in a case.
