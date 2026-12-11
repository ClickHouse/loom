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
`reporting-procedures`; `hr-private` is outside it.

```sh
python sdk/python/examples/knowledge_factory.py run --case two-source \
  --result kf-two-source.json
```

The case has two stages. `preflight` checks the inputs, the three identities and their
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

The result holds, beside the fields of the
[result document](knowledge-factory-workflow.md#the-result-document):

| Field             | Holds                                                                                             |
| ----------------- | ------------------------------------------------------------------------------------------------- |
| `case`            | `two-source`                                                                                      |
| `qualified`       | `null`                                                                                            |
| `run.collections` | The names of the collections the run created or may have created                                  |
| `stages`          | `preflight` and `setup`; `setup` holds `sources`                                                  |
| `sources`         | Per collection, in the fixture's order: the fixture `name`, the `namespace`, `doc_id`, `revision` |

`tests/unit/test_sdk_example_knowledge_factory_two_source.py` runs the case against a
scripted server, and `tests/integration/test_sdk_example_knowledge_factory_two_source.py`
against a live one, where it also compares the result with the fixture's
`two-source/expected.json`.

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

The two namespaces are then erased as after a default run. `cleanup` exits 0 when every
namespace erasure completed with no residue and every collection entry reads
`completed`, 1 when one did not, and 3 when it refused.

What remains, beside [what a default run leaves](knowledge-factory-workflow.md#clean-up-and-what-remains):
the names of the deleted collections, which Loom never uses again, and their erasure
ledger rows.

The org must be disposable. Each create, delete and grant moves the org's grant
watermark, and each erasure drops the org's replay cache and its cached query vectors.

### The same calls without the script

On each surface:

| Operation                                                | MCP       | SDK                                   | CLI                           | Dashboard            |
| -------------------------------------------------------- | --------- | ------------------------------------- | ----------------------------- | -------------------- |
| `collection.create` with `namespace`, `description`      | `loom_op` | `agent.client.collection.create(...)` | `loom call collection.create` | Library (`/library`) |
| `collection.list` with `cursor`                          | `loom_op` | `agent.client.collection.list(...)`   | `loom call collection.list`   | Library (`/library`) |
| `collection.delete`                                      | `loom_op` | `agent.client.collection.delete(...)` | `loom call collection.delete` | Library (`/library`) |
| `grants.create` with `subject`, `role`                   | `loom_op` | `agent.client.grants.create(...)`     | `loom call grants.create`     | Library (`/library`) |
| `knowledge.upsert` with `source_uri`, `title`, `content` | `loom_op` | `agent.client.knowledge.upsert(...)`  | `loom call knowledge.upsert`  | Library (`/library`) |
| `knowledge.get` with `source_uri`                        | `loom_op` | `agent.client.knowledge.get(...)`     | `loom call knowledge.get`     | Library (`/library`) |

The example makes these calls over HTTP with the Python SDK. Over MCP each is reached by
name through `loom_op`. In the dashboard the Library shows the collections and their
documents, and a collection's **Share** dialog shows the reader's grant.

## Related

- [Run a correction through review and publication](knowledge-factory-workflow.md): the
  default case, the inputs and the result document.
- [Choose retrieval scope from the audience](audience-scoped-retrieval.md): the scope
  rule a reply with an audience follows.
- [Tokens and grants](tokens-and-grants.md): minting tokens, roles and collections.
