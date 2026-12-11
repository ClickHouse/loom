# Run the other cases of the knowledge factory example

Needs a disposable org on a Loom server and the three tokens of the
[workflow guide](knowledge-factory-workflow.md#run-it), minted by the same commands.
[`sdk/python/examples/knowledge_factory.py`](../../sdk/python/examples/knowledge_factory.py)
runs one case per command. Without a flag it runs `correction`, the loop the workflow
guide describes. `run --case NAME` runs another, and `run --help` lists each case with
its stages. This page gives, for each other case, the command, what its stages do, what
the result holds and what the cleanup removes.

Every role is scripted and no call is answered by a model, as in the default case. A
`--case` that names no case is a usage error, exit code 2, that lists the cases. The
flag has no environment variable: a selection left in a shell would change a later
default run.

A run of another case reads every coverage entry of the default loop as not exercised,
with `needs: "--case correction"`, and its `qualified` is `null`: only a default run
answers the gate. Its last two lines on standard error are the count of exercised
entries and `case <name>: <status>; qualified is read from a default run`.

## Two sources

A report can need two collections, and the person who asks can read a third one that
the reply must not draw on. The case builds that setup with real collections. A
collection is read through grants alone, so no token carries a claim on one.

The fixture is `knowledge_factory_fixture/two-source/` beside the example: `case.json`
and three documents. It names three collections, each with one document, and two
questions. The first question's audience is `metrics-glossary` and
`reporting-procedures`; `hr-private` is outside it. The second question's audience is
all three.

```sh
python sdk/python/examples/knowledge_factory.py run --case two-source \
  --result kf-two-source.json
```

The case has four stages: `preflight`, `setup`, `report_run` and `wider_reply`. A run
of it reads the coverage entries `two_source_report` and `audience` as exercised;
neither gates `qualified`.

`preflight` checks the inputs, the three identities and their
claims as the default case does, loads the case, and asks the deployment for the ops
and request fields of this case only. A case file that breaks a rule of its loader is
one miss of kind `fixture` and ends the run `not_ready`, exit code 3. A missing op or
field ends it `unavailable`, exit code 4, before any write.

`setup` registers the two namespaces with the run's marker, then for each collection of
the fixture, in order:

1. The reviewer creates a collection named `col-kf-<run id>-<fixture name>`, such as
   `col-kf-1a2b3c4d-metrics-glossary`, with the run's marker in its description. The
   name is written to `run.collections` in the result file before the create is sent.
2. The reviewer lists its collections until the list shows the new one with the role
   `admin` and the marker.
3. The reviewer loads the collection's document with `knowledge.upsert` and grants the
   reporter's subject `viewer` with `grants.create`.

The reporter, the reader of the case, then lists its collections until the three show
with the role `viewer`, and reads each document with `knowledge.get`. Its read of the
`hr-private` document shows that the third collection is readable by the requester.

A name comes from the run's own id, so none is used twice. A create that answers
`created: false`, or 409 `COLLECTION_NAME_TAKEN`, means the name was used before: the
name leaves `run.collections`, the creation check fails with the detail
`collection_name_in_use` and the stage ends `failed`. The run never adopts a collection
it did not create. A create, a load or a grant that gets no usable answer fails the
stage and is not sent again, and the name stays in `run.collections`: the collection
may exist.

A load, a grant or a read of a document that Loom refuses for the caller's role, 403
`AUTH_INSUFFICIENT`, is sent again for up to 10 s. A grant written through one server
process reaches the others at their next poll of the org's grant watermark, and a
refusal wrote nothing. A refusal that lasts past the wait fails the stage.

### The report run

`report_run` answers the first question, `weekly-report`, which has two parts:
`definition`, from `metrics-glossary`, and `threshold`, from `reporting-procedures`.

1. The reporter opens a run in the team namespace with `run.begin`, on a new client,
   with the question as its goal. The reviewer reads a run of the team namespace, so
   it can read what the reporter relied on.
2. The reporter lists its collections and sends one `knowledge.search` labelled with
   the run (`X-Loom-Run-Id`): `namespace` is the first collection of the audience,
   `namespaces` the second, with `namespace_scope: "this"`, `top_k: 5` and
   `rerank: "none"`. `hr-private` is in neither field, though the list shows it: a
   search reads the collections its request names, not every collection its caller
   may read. The server ignores `namespace_scope` while `namespaces` names the set; the
   request sends `this` so that it asks for nothing wider on a server that applies the
   scope.
3. A part is `cited` when a hit is of the collection and the document the fixture
   requires and its `content` holds the required quote whole. The part then names the
   collection, the document and the `revision` the hit carries. Any other part reads
   `no_evidence`. No model is called: the search runs no reranker, and the report is
   built by matching the fixture's quotes.
4. The report is a JSON text with the question's id and, per part, its state and for a
   cited part the collection, the document's source URI, the revision and the quote.
   The reporter closes the run with it as `final_response`, in one `run.complete`.
5. The reporter reads `run.reliance` for the run, with `namespaces` naming the three
   collections of this run, until the answer lists a document for each cited part.

The revisions the report names are checked twice. Each hit's revision must equal the
one the reporter's own `knowledge.get` gave in `setup`. Each cited document must then
be listed once in the reliance answer, under its own collection, at that one revision,
and the answer must list no other document. The run labels no other read: a
document's own read leaves a receipt too, which is why the comparison uses the
revisions `setup` read.

Nothing of `hr-private` may be in the reply: no hit of the search, no receipt of the
run, and none of its names, its document's ids, source URI or title, or a line of its
document in the report. The absence of a receipt is read only from an answer that
covered the named collections. An answer that lists `namespaces` in `ignored_args`
came from a server that read the run's namespace alone, and the stage ends
`unavailable`. An answer that is `truncated`, or that does not list a cited document
within the wait, fails the stage, and no absence is concluded from it.

The stage prints one line per part and one for the third collection:

```text
  definition: cited
  threshold: cited
  hr-private: 0 hits, 0 receipts
```

A `run.begin` that gets no usable answer fails the stage and is not sent again. A
`run.complete` that gets no usable answer is not sent again either: `run.get` says
whether the run closed with the report. A search or a reliance read that Loom refuses
for the caller's role is sent again for up to 10 s, as after a grant, and then fails
the stage with the server's code.

### A source that did not deliver

```sh
python sdk/python/examples/knowledge_factory.py run --case two-source \
  --source-unavailable reporting-procedures --result kf-two-source.json
```

`--source-unavailable NAME` takes `metrics-glossary` or `reporting-procedures`, the
collections of the first question's audience. `setup` creates the named collection and
grants the reporter `viewer` as for the others, loads no document into it and sends no
read of its document. Its entry of `sources` reads `delivered: false` with `doc_id`
and `revision` `null`. The case does not simulate an outage of a live source: the
collection is empty.

The search still names the empty collection, so the missing evidence is the server's
empty answer and not an omission of the script. The part that needs it reads
`no_evidence`, the other part reads `cited`, and the receipts list the delivered
document alone. The run passes: naming the part without evidence is the expected
result.

```text
  definition: cited
  threshold: no_evidence
  hr-private: 0 hits, 0 receipts
```

A name that is not in the first question's audience, `hr-private` included, is a usage
error, exit code 2, before any call or file. Its message lists the valid names and not
the word typed. The flag with another case is a usage error too. It has no environment
variable.

### The wider reply

`wider_reply` runs in every run of the case. The same reporter, with the same grants,
answers the second question, `weekly-report-wider`, in a second run: its search names
the three collections, and its reply has the part `staffing`, cited from `hr-private`.
The reply cites the third collection once, and the run's receipts list that document
under `hr-private` at the revision `setup` read. Only the audience differs between the
two replies.

The stage then reads the first reply again without changing its receipts. It sends
the first question's search once more with no run label and compares the parts with
the ones `report_run` recorded. It reads `run.reliance` for the first run again and
compares the receipts. Both must be unchanged, with nothing of `hr-private`.

```text
  definition: cited
  threshold: cited
  staffing: cited
  hr-private: 1 citation, 1 receipt
```

With `--source-unavailable` the part that needs the empty collection reads
`no_evidence` in this reply as well, and `staffing` is still cited.

Over MCP an agent searches one collection per call with `loom_search`, so it sends one
search for each collection of the audience. The example makes its searches over HTTP.

### The result

The result holds, beside the fields of the
[result document](knowledge-factory-workflow.md#the-result-document):

| Field                   | Holds                                                                                                                     |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `case`                  | `two-source`                                                                                                              |
| `qualified`             | `null`                                                                                                                    |
| `run.collections`       | The names of the collections the run created or may have created                                                          |
| `runs`                  | `report_run` and `wider_reply`, each with its `run_id`                                                                    |
| `stages`                | `preflight`, `setup`, `report_run` and `wider_reply`                                                                      |
| `sources`               | In `setup`, per collection in the fixture's order: the fixture `name`, the `namespace`, `delivered`, `doc_id`, `revision` |
| `source_unavailable`    | In `setup`: the collection the flag named, or `null`                                                                      |
| `question`              | In each reply's stage: the id of the question                                                                             |
| `searched`              | The fixture names of the collections the search named, in order                                                           |
| `parts`                 | Per part: `part`, `state` and, for a cited part, `collection` and `document` by their fixture names and `revision`        |
| `receipts`              | Per cited document the reliance answer lists as cited: `collection`, `document`, `revision` and `read: "run.reliance"`    |
| `outside_audience`      | In `report_run`: `collection`, and the counts `hits` and `receipts`; `receipts` is `null` when no absence was read        |
| `third_collection`      | In `wider_reply`: the counts `citations` and `receipts`                                                                   |
| `first_reply_unchanged` | In `wider_reply`: whether the repeated search and the first run's receipts equal what `report_run` recorded               |

`tests/unit/test_sdk_example_knowledge_factory_two_source.py` runs the case against a
scripted server, and `tests/integration/test_sdk_example_knowledge_factory_two_source.py`
against a live one, where it also compares the result with the fixture's
`two-source/expected.json` and, for a run with the flag, with the entry of
`two-source/expected-source-unavailable.json` for the collection named.

### Clean up, and what remains

```sh
python sdk/python/examples/knowledge_factory.py cleanup --result kf-two-source.json \
  --accept-org-cache-loss
```

`cleanup` takes the same inputs as after a default run. It first reads the reviewer's
`collection.list` to its end and decides for each name in `run.collections`:

- listed with the run's marker in its description: deleted with `collection.delete`
- listed without the marker: `cleanup` refuses, exit code 3, and names it. It sends no
  delete and no erasure request when any collection or namespace of the run lacks the
  marker.
- not listed: reported absent. The pass fails on it only when the run recorded that it
  created the collection.

A collection the result file does not name is never deleted, whatever its description.

A delete erases what the collection holds inside the request, so it follows the rule of
a namespace's erasure. `cleanup` writes an entry with `kind: "collection"` and status
`requested` to `erasures` before it sends the delete, once, and records the answer's
`erasure_id` and `erasure_status`. A 4xx removes the entry and fails the pass. A delete
that gets no usable answer is never sent again: `cleanup` reads the list again, and
when it no longer shows the collection the entry reads `not_read` and the pass fails,
because no token of the example reads that erasure. To have the delete sent again,
remove the entry from `erasures`. A later `cleanup` sends no delete for a collection
that has an entry.

The status of a collection's erasure is served to an org-wide administrator, so a
collection's `residue_count` stays `null` in the result file. An org administrator
reads it with `erasure.status` and the `erasure_id` of the entry.

A collection that `--source-unavailable` left empty carries the run's marker and is
deleted with the others.

The two namespaces are then erased as after a default run, which removes the two runs
of the replies and their reports. `cleanup` exits 0 when every
namespace erasure completed with no residue and every collection entry reads
`completed`, 1 when one did not, and 3 when it refused.

What remains, beside [what a default run leaves](knowledge-factory-workflow.md#clean-up-and-what-remains):
the names of the deleted collections, which Loom never uses again, and their erasure
ledger rows.

The org must be disposable. Each create, delete and grant moves the org's grant
watermark, and each erasure drops the org's replay cache and its cached query vectors.

### The same calls without the script

On each surface:

| Operation                                                                                        | MCP                                                        | SDK                                   | CLI                           | Dashboard                 |
| ------------------------------------------------------------------------------------------------ | ---------------------------------------------------------- | ------------------------------------- | ----------------------------- | ------------------------- |
| `collection.create` with `namespace`, `description`                                              | `loom_op`                                                  | `agent.client.collection.create(...)` | `loom call collection.create` | Library (`/library`)      |
| `collection.list` with `cursor`                                                                  | `loom_op`                                                  | `agent.client.collection.list(...)`   | `loom call collection.list`   | Library (`/library`)      |
| `collection.delete`                                                                              | `loom_op`                                                  | `agent.client.collection.delete(...)` | `loom call collection.delete` | Library (`/library`)      |
| `grants.create` with `subject`, `role`                                                           | `loom_op`                                                  | `agent.client.grants.create(...)`     | `loom call grants.create`     | Library (`/library`)      |
| `knowledge.upsert` with `source_uri`, `title`, `content`                                         | `loom_op`                                                  | `agent.client.knowledge.upsert(...)`  | `loom call knowledge.upsert`  | Library (`/library`)      |
| `knowledge.get` with `source_uri`                                                                | `loom_op`                                                  | `agent.client.knowledge.get(...)`     | `loom call knowledge.get`     | Library (`/library`)      |
| `knowledge.search` with `namespace`, `namespaces`, `namespace_scope`, `query`, `top_k`, `rerank` | none: an agent sends one `loom_search` for each collection | `agent.client.knowledge.search(...)`  | `loom call knowledge.search`  | Library (`/library`)      |
| `run.begin` with `goal`, `session_id`                                                            | `loom_op`                                                  | `agent.client.run.begin(...)`         | `loom call run.begin`         | none: an agent's own step |
| `run.complete` with `run_id`, `status`, `outcome`, `final_response`                              | `loom_op`                                                  | `agent.client.run.complete(...)`      | `loom call run.complete`      | none: an agent's own step |
| `run.get` with `run_id`                                                                          | `loom_op`                                                  | `agent.client.run.get(...)`           | `loom call run.get`           | Runs (`/runs`)            |
| `run.reliance` with `run_id`, `namespaces`                                                       | `loom_op`                                                  | `agent.client.run.reliance(...)`      | `loom call run.reliance`      | Runs (`/runs`)            |

The example makes these calls over HTTP with the Python SDK: `call_with_meta`, and for
the labelled search the transport's `post_with_meta` with the `X-Loom-Run-Id` header.
Over MCP each is reached by name through `loom_op`, except the document search. In the
dashboard the Library shows the collections and their documents and searches them, a
collection's **Share** dialog shows the reader's grant, and a run's detail on the Runs
page lists what it was served, with the namespace of an item that is not the run's.

From the command line the reliance read of a run over other collections is:

```sh
loom call run.reliance namespace=<team> run_id=<id> \
  namespaces:='["<collection>", "<collection>"]'
```

## Related

- [Run a correction through review and publication](knowledge-factory-workflow.md): the
  default case, the inputs and the result document.
- [Choose retrieval scope from the audience](audience-scoped-retrieval.md): the scope
  rule a reply with an audience follows.
- [Tokens and grants](tokens-and-grants.md): minting tokens, roles and collections.
