---
seo:
  description: Give a namespace's ontology terms usage notes, code refs checked against the code index, aliases and a transitive flag.
---

# Team vocabulary

A namespace's team vocabulary is its ontology entries (entity types, relations and attributes) with what a team knows about each word: usage notes, the code that implements it, other spellings, and for a relation whether it is transitive. This page covers the fields, the code ref grammar, who sees which refs, the `loom ontology` command, the dashboard, following a transitive relation and the refusals. How the entries are stored and compared is in [team vocabulary internals](../architecture/team-vocabulary.md).

## Terms and fields

`namespace.register_ontology` (admin) writes a term; `namespace.list_ontology` (viewer) lists them. A term is one entry `(kind, name)`. Beside its description, cardinality and relation fields ([entity graph](entity-graph.md#entity-types), [relation registry](../architecture/links.md#relation-registry)), it carries:

| Field         | Kinds                    | Holds                                                                                                        |
| ------------- | ------------------------ | ------------------------------------------------------------------------------------------------------------ |
| `usage_notes` | every kind               | operational facts, at most 300 characters: units, canonical filters, the other sense of the word             |
| `code_refs`   | every kind               | at most 8 refs to the code that implements the term, each checked against the code index (below)             |
| `aliases`     | entity type and relation | other spellings, at most 16; an attribute takes none                                                         |
| `transitive`  | relation                 | `A r B` and `B r C` imply `A r C`, for a walk that follows one relation; a flag on any other kind is refused |

Each field left out (`null`) keeps the stored value, so a write that changes a term's status alone keeps its notes, refs, aliases and flag. `usage_notes: ""` clears the notes, and `code_refs: []` clears the refs the writer can read. `description` and `status` are replaced by what is sent, as before, and an omitted `status` is `accepted`.

Write facts, not instructions: "Excludes test accounts (`is_test`)." tells a reader what a number means; "Always filter test accounts." is a rule, which belongs in the namespace's instructions.

A description holds at most 4000 characters. A stored one longer than that, written before the bound, is accepted back unchanged, so retiring or restoring such a term never fails; only a new or changed description is held to the bound. The extraction prompt shows an entity type's first 160 characters.

A term retired while it was never accepted (a pending term retired, never a seed relation) is served `rejected: true`. Restoring it brings it back as pending, so extraction does not read it unreviewed; any other retired term comes back accepted.

## Code refs

A ref is `<repo>:<path>#<Symbol>`:

- `<repo>` names a configured repository in any form `--repo` takes: `owner/name`, a git remote, `repo:<id>` or a code namespace. Leave it out when the namespace has exactly one repository, counting its own repository, the document repository of its anchor rules and those the refs of its terms that are not retired already point at, and you can read it. Otherwise the refusal lists the namespace's repositories you can read.
- `<path>` is the file from the repository root. It holds no `:` and never leaves the repository (`..`, a leading `/`).
- `#<Symbol>` is a qualified or bare name the file defines (`Customer`, `Customer.save`, `ns::Thing`). Leave it out to refer to the whole file.

The server checks each new ref against the index of a repository the caller can read: the repository must be indexed, the path must be in the index at its head, and the symbol must name one definition in that file. A ref equal to one the term stores is kept as stored and not checked again, so a term stays editable after its code moved.

A ref is stored in id form, `<repo_id>:<path>[#<Symbol>]`, which survives a repository rename, and served in display form, `<owner/name>:<path>[#<Symbol>]`. `namespace.list_ontology` serves both, in the same order: `code_refs` and `code_refs_declared`. Send a ref you keep back in its id form: two configured repositories can share an owner/name.

### Who sees which refs

A reader sees only the refs in repositories they can read. The others are counted in `code_refs_hidden` and never named. A write never changes the refs its writer cannot read: they are kept, and they count toward the 8. A repository you cannot read is refused with the words of an unknown one, so a refusal never confirms that it exists. When the repository registry cannot be read, every ref is counted as hidden, and when a repository's grant cannot be read, the refs in it are. Either listing is `degraded`, and a write may read a ref it hid and drop it when it is not sent, so the dashboard's term dialog offers no ref change for a term with hidden refs then, and `loom ontology set` refuses its code ref flags.

## Finding a term by name

`namespace.list_ontology` with `names` (at most 50) keeps the terms whose name or alias matches one of them with case, `-`, `_`, spaces, CamelCase and plurals folded ([the comparison](../architecture/team-vocabulary.md#the-comparison-space)). `Customers`, `customer` and `CUSTOMER` all find `customer`, and `user IDs` finds `user_id`. It is a filter: two terms of one kind that fold alike (a retired `customers` beside an accepted `customer`) are both listed.

The same comparison keeps two accepted terms from sharing a word: a new term's name, the name of a term never accepted when it is accepted, or an alias sent, that folds as another accepted term's name or alias, of any kind, is refused. A write that stores a term retired is not checked, so a draft is rejected whatever its name, and neither is a retire or a restore of a term accepted before, so a collision stored earlier never blocks one.

## The `loom ontology` command

```bash
loom ontology list --namespace billing
loom ontology show customer --namespace billing
loom ontology set customer --usage-notes "Excludes test accounts (is_test)." \
    --add-code-ref acme/billing:models/customer.py#Customer --namespace billing
loom ontology retire customer --namespace billing --apply
loom ontology restore customer --namespace billing --apply
```

- `list` prints `KIND NAME STATUS REFS`: the kind as `--kind` takes it, the status as `accepted`, `pending`, `retired`, or `rejected` for a retired term never accepted, and the refs you can read with the hidden ones counted (`3 (+1 hidden)`). Without `--status` it lists every status; `--status retired` (or `--retired`) sends the wire's `tombstoned`.
- `show NAME` prints every field of one term; `NAME` may be `kind/name`.
- `set NAME` prints a field diff and sends nothing without `--apply`. It sends the stored description, cardinality and status back unless a flag changes them, so editing a pending term's notes keeps it pending. `--code-ref` and `--alias` replace a list, `--add-...` and `--remove-...` change the stored one, and `--no-code-refs` and `--no-aliases` clear it. When the term's listing could not read every stored ref (`degraded`, with refs counted hidden), every code ref flag is refused, dry run included: the register might read a hidden ref and drop it. A name no term has adds an entity type, accepted unless `--status` says otherwise; the dry run says so and names stored terms close to the name.
- `retire` and `restore` change the status alone. Retiring a pending term rejects it, and restoring a rejected term brings it back as pending, with the command that accepts it.

A name is resolved as the list's `names` filter compares it. Where several terms of one kind answer, the command takes the one stored under the name as written, else the accepted one, else the latest, and names the others on standard error. Without `--kind`, a name of one kind takes that kind, and a name of two kinds needs `--kind`. Exit codes: 0 done (a dry run included), 1 refused or not applied by the server, no term has the name, or a code ref change its listing could not read (a dry run included), 2 a usage error.

## In the dashboard

Settings → Structure lists the team vocabulary of a memory namespace. The default filter shows the accepted and pending terms, pending first; **Retired and rejected** shows the others, and the address keeps that filter (`?filter=retired`). **Find a term** matches a name or an alias, with case, `-`, `_` and spaces ignored.

An admin adds a term with **Add term** and edits one from its name. **Draft from code**, beside it, opens the Assistant on a tune card of entity types drafted from the code alone, with no model call ([drafting terms from code](#drafting-terms-from-code)); it is an admin's too. One dialog serves every kind: the description, usage notes, aliases (not on an attribute), code refs and status, and for a relation its graph rules (cardinality, transitive, inverse, direction, authority, endpoint types and attributes). A new name that a term of the same kind already has, at any status, or that the server folds as another term's name or alias, is refused before the save, with a button that opens that term. A code ref field suggests a repository you can read, a path from its index and a symbol the file defines; it never marks a ref wrong, since the server checks each ref at save and its refusal shows on that ref's field. A refusal of a field moves the focus to it, so its words are read. A save sends the stored description, cardinality and status unless they changed, and only the other fields that changed, so editing a pending term's notes keeps it pending.

A pending row offers **Accept**, with **Reject** in its actions menu, an accepted one **Retire**, a retired one **Restore**, which brings it back accepted, and a rejected one **Restore as pending**. Retire and Reject act at once and offer **Undo**, which writes the earlier status back over the term as the list last read it, so an edit made since stays.

## Following a transitive relation

A relation marked transitive can be followed from an entity in one direction, through the facts recorded in memories (`facts.traverse` with `closure`, [entity graph](entity-graph.md#following-one-transitive-relation)). It walks facts, not code imports: for code dependencies use `code.impact` or `code.callers`.

```bash
loom ontology closure depends_on --from checkout --namespace billing
loom ontology closure depends_on --from checkout --direction in --max-nodes 1000 --namespace billing
```

`--direction out`, the default, lists what the entity reaches, and `--direction in` what reaches it. The output is a tree by hop, each entity with the chain of facts behind it, written in the facts' own direction:

```text
What checkout reaches by depends_on (facts recorded in memories):
  cart  via: checkout -depends_on-> cart
    pricing  via: checkout -depends_on-> cart -depends_on-> pricing
```

A closure walks 4 hops unless `--max-hops` says fewer, and lists at most 400 entities unless `--max-nodes` says otherwise (up to 5000); "Stopped at N nodes" says when that bound ended it. `--as-of` follows the facts valid at that time, and `--json` prints the answer. A relation not marked transitive is refused with the command that marks it, and a server that cannot follow one relation makes the command print "this server cannot follow one relation yet" and exit 1.

On the dashboard, the Graph's **Follow one relation** lists the namespace's transitive relations and draws the closure from the walked seed.

## Drafting terms from code

`namespace.tune` with `sources` holding `code` drafts entity types from the domain types in the code index of the namespace's repositories, each with code refs in id form to the definitions that name it and the first sentence of their doc comment as its description, with no model call ([drafts from code](namespaces-and-sharing.md#drafts-from-code)). A name the namespace holds at any status is never drafted. The tune card accepts or rejects the drafts one at a time or in bulk, and so does `loom namespace tune --from FILE --only 3,5,10-24 --apply` (`--reject` to reject them).

## Refusals

Every refusal of `namespace.register_ontology` is 422 `VALIDATION_FAILED` with `detail.reason`, and a message that starts "Not registered: ", names the term or ref, says why and what to do. The message quotes the ref as sent, with its path, symbol and repository, so the call ledger, which keeps a refusal's message with quoted text removed, keeps none of them as sent; the `names` and `candidates` a refusal lists unquoted stay, within the ledger's 200 characters. A ref refusal's detail also carries its parts: `index` (1-based), `text`, `path`, `symbol`, and per reason `repo`, `head`, `names`, `readable` or `candidates`. `loom ontology set` sends the stored refs before the added ones, so it prints the ref the `index` names under the refusal.

| Reason                     | When                                                                                                                        |
| -------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `ref_syntax`               | the ref does not parse; `detail.detail` is `empty`, `no_path`, `colon_in_path`, `hash_in_symbol` or `path_escape`           |
| `ref_repository_required`  | the ref names no repository, and the namespace has none, several, or one you cannot read; `readable` lists those you can    |
| `ref_repository_unknown`   | no repository of that name you can read                                                                                     |
| `ref_repository_ambiguous` | an `owner/name` names several repositories you can read; `candidates` lists each as `repo:<id>` with its remote             |
| `ref_not_indexed`          | the repository is configured but has no index yet                                                                           |
| `ref_path_missing`         | the path is not in the index at its head                                                                                    |
| `ref_symbol_missing`       | the file defines no such symbol; `names` holds up to 5 close names it defines                                               |
| `ref_symbol_ambiguous`     | the name matches several definitions in the file; `names` holds their qualified names                                       |
| `code_refs_max`            | the term would hold more than 8 refs, hidden ones counted                                                                   |
| `transitive_on_kind`       | `transitive` on a kind other than a relation                                                                                |
| `aliases_on_attribute`     | `aliases` on an attribute                                                                                                   |
| `relation_fields_on_kind`  | a relation field other than `aliases` on another kind                                                                       |
| `alias_taken`              | an alias sent, or a checked name (above), folds as another accepted term's name or alias; `other` and `other_kind` name it  |
| `name_taken`               | a checked name (above) folds as another accepted term's name, of any kind; the message names the commands to edit or retire |
| `description_too_long`     | a new or changed description over 4000 characters                                                                           |

`facts.traverse` with `closure` refuses with 422 `VALIDATION_FAILED` too:

| Reason                       | When                                                                                                                                                       |
| ---------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `closure_needs_one_relation` | `relations` names no relation or several, or `labeled` is true                                                                                             |
| `relation_not_transitive`    | the relation is not an accepted relation marked transitive; `detail.relation` names it, and the message gives the cause and its command with `--namespace` |

A write of `usage_notes`, `code_refs`, `transitive` or an entity type's `aliases` while a replica of an earlier build serves answers 503 `OVERLOADED` with `reason: "rollout_incomplete"`, and nothing is written ([rolling upgrades](../architecture/rolling-upgrades.md#the-rules)).

## Related

- [Team vocabulary internals](../architecture/team-vocabulary.md)
- [Entity graph](entity-graph.md#entity-types)
- [Relation registry](../architecture/links.md#relation-registry)
- [`namespace` operations](../reference/operations/namespace.md)
- [CLI reference](../reference/cli.md)
