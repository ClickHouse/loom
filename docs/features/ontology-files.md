---
seo:
  description: Export a namespace's team vocabulary as one loom-ontology/1 YAML or JSON file, with its terms, the seed relations it follows, copies or hides, and code refs in display form.
---

# Ontology files

A namespace's [team vocabulary](team-vocabulary.md) exports as one `loom-ontology/1` file, YAML or JSON, to keep in a repository, review in a pull request or read into another tool. This page covers the format, the export op, the `loom ontology export` command and the dashboard's **Export vocabulary**.

Loom does not read these files back.

## The format

<!-- prettier-ignore -->
```yaml
format: loom-ontology/1
scope: {org: acme, namespace: billing}
terms:
  - kind: entity_type
    name: checkout_service
    parent_type: service
    aliases: [checkout]
    description: The service that takes payment for an order.
    usage_notes: Amounts are in cents.
    code_refs: [acme/shop:services/checkout/app.py#App]
  - kind: entity_type
    name: legacy_plan
    status: retired
  - kind: relation_verb
    name: blocks
    hide: seed
  # seed at export: description "The item or entity happened because of the other one."; inverse causes
  - kind: relation_verb
    name: caused_by
    follow: seed
    memory_facts: true
  - kind: relation_verb
    name: depends_on
    transitive: true
    inverse: dependency_of
  # seed at export: description "The item's text names the other item or entity in passing."; inverse mentioned_by; authority class lead; from types item; to types entity, item
  - kind: relation_verb
    name: mentions
    follow: seed
    usage_notes: |-
      Only for names in the text.
      Not for links.
  # seed at export: aliases related_to; description "The item names or cites the other item or entity."; inverse referenced_by; from types item
  - kind: relation_verb
    name: references
    copy_of: seed
    aliases: [related_to]
    inverse: cites
    from_types: [item]
```

A document is one tree: `format`, the `scope` it was exported from, and `terms`, sorted by kind and then name. JSON holds the same tree, with no comments.

- Each term has a `kind` (`entity_type`, `relation_verb` or `attribute`) and a `name`. A field left out is at its default.
- `status` is `accepted` (the default, left out), `pending` or `retired`. A rejected term, retired before it was ever accepted, is written `retired`.
- The fields are the ones a term stores, in this order: `parent_type`, `aliases`, `description`, `usage_notes`, `cardinality`, `transitive`, `inverse`, `direction`, `authority_class`, `from_types`, `to_types`, `attributes`, `derived` and `entity`, then `code_refs`. `aliases`, `from_types`, `to_types` and `code_refs` are sorted, so the file does not carry their stored order: the order `namespace.list_ontology` serves aliases and endpoint types in, and the delivered line prints aliases in.
- Code refs are in display form, `<owner>/<name>:<path>#<Symbol>`, so a file reads the same on every deployment that indexes the repository.

Every namespace inherits Loom's [seed relations](team-vocabulary.md#seed-relations). A document lists only the ones the namespace sets something of, each with one of three keys. The relation fields are `aliases`, `inverse`, `direction`, `authority_class`, `from_types`, `to_types` and `attributes`: a row that sets any of them is a copy. A pending row of a seed relation is a pending copy, `copy_of: seed` with `status: pending`, whether or not it sets a relation field; hidden, it is `hide: seed` with `status: pending`.

| Key             | Means                                                    | The entry holds                                                                                               |
| --------------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `follow: seed`  | The namespace follows the seed relation.                 | The fields it sets outside the relation fields: description, usage notes, cardinality, transitive, code refs. |
| `copy_of: seed` | The namespace keeps its own copy of the relation fields. | The fields of the copy, which replace the seed's, and those a follow holds.                                   |
| `hide: seed`    | The relation is hidden in the namespace.                 | The fields the row held before the hide, and `memory_facts` as it was.                                        |

A copy a register made also stores the seed's relation fields the register did not send, so the copy of `references` above lists the seed's `aliases` and `from_types` beside its own `inverse`.

`memory_facts: true` or `false` on a seed relation says the namespace chose whether memory facts use it; left out, the namespace takes the seed's default, not used.

## Comments

YAML carries two comments above an entry, which a reader of the file sees and nothing reads back:

- Above a `follow` or `copy_of` entry, the seed relation's shared fields as they were at export (`seed at export: …`), each value cut at 80 characters. The entry does not hold them, so a re-export after the seed changes changes only this line.
- Above a term with code refs in repositories you cannot read, how many: `# 2 code refs in repositories you cannot read are left out`. The refs are never named.

## Export

`namespace.export_ontology` (viewer) answers the namespace's vocabulary as a document.

| Input       | Default | Means                   |
| ----------- | ------- | ----------------------- |
| `format`    | `yaml`  | `yaml` or `json`.       |
| `with_meta` | `false` | Add each term's `meta`. |

The answer holds `document`, its `format`, `terms` (how many it holds) and `partial`:

- `code_refs_hidden`: the code refs left out, in repositories the caller cannot read. They are counted, never named.
- `unreadable`: terms this server cannot read, such as a row a later build wrote, as `kind/name`, left out of the document.

When the repository registry, or a grant that decides whether the caller reads a code ref's repository, could not be read and the export would leave that ref out, the op answers 503 `BACKEND_UNAVAILABLE` with `reason` `ref_access_unread` and no document, since the caller may read that repository and the file would say they cannot. Resend the call.

The same vocabulary, read by the same caller, exports to the same bytes.

### Loom's version of each term

With `with_meta`, each term ends with `meta`:

```yaml
meta:
  sha256: "50622338b52777a9037027ce8042a2cabc2ccd4947382242258359bdf3b8fb39"
  updated_at: "2026-05-01T12:00:00.000Z"
  changed_by: ann@example.com
  source: ""
```

`sha256` is the digest `namespace.list_ontology` serves for the term, so a client can tell whether Loom's term changed after the export. `updated_at` and `changed_by` name the last change, and `source` the file or starter it came from, or `""`.

Leave `meta` out of a file a repository keeps: it changes whenever Loom writes the term, so the file would change with every write made in Loom.

## The `loom ontology export` command

```bash
loom ontology export --namespace billing -o ontology.yaml
loom ontology export --namespace billing --format json --with-meta -o ontology.json
```

The command writes the document to `-o FILE`, or to standard output, and on standard error how many terms it holds and what it left out:

```text
Exported 40 terms. 3 code refs in repositories you cannot read were left out.
```

`--json` prints the answer, the document in `document`. A server that does not serve the op yet, during an upgrade, exits 1 with `this server does not support ontology files yet; try again after the upgrade`.

## In the dashboard

Settings → Structure → **More** → **Export vocabulary** opens a dialog with **Format** (YAML or JSON) and **Include Loom's version of each term**, off at first. **Export** downloads `ontology.yaml` or `ontology.json`, closes the dialog and says in the list's status line how many terms the file holds and what it left out. **Cancel** while it runs downloads nothing. A failed export stays in the dialog with why and **Retry**.

## How the YAML is written

Loom writes the YAML itself, so that a diff of two exports shows each changed field on its own line:

- Each term is a block mapping, one key per line.
- A list or mapping is in flow style (`[a, b]`) when it fits in 60 characters, else a block with one item per line.
- Text with a line break is a literal block (`|-`) when it reads back unchanged: its first character is no space, it does not end with a line break, and no line holds trailing whitespace or a character YAML does not print. Editing one word of a usage note changes one line.
- Other text is written plain only when the YAML 1.1 loaders read it back as the same text: it starts with an ASCII letter or `_`, holds only ASCII letters, digits, spaces and `_ . , / : # @ ( ) ' -`, is not a word YAML reads as a boolean or null (`yes`, `off`, `null`), holds no `: ` or ` #`, and does not end with `:` or a space; in flow style it holds no `,`. Anything else is JSON-quoted, with the characters YAML does not take raw written as `\uXXXX`.

Every document loads back as the tree it was written from under both PyYAML's loader and libyaml's.

## Where to use it

- `namespace.export_ontology` ([reference](../reference/operations/namespace.md#namespaceexport_ontology)): in the dashboard, Settings → Structure → **More** → **Export vocabulary**; `loom ontology export`; the SDKs' generated `export_ontology` (Python) and `exportOntology` (TypeScript) methods; over MCP, through `loom_op`.

## Related

- [Team vocabulary](team-vocabulary.md)
- [Team vocabulary internals](../architecture/team-vocabulary.md#ontology-files)
- [`namespace` operations](../reference/operations/namespace.md)
- [CLI reference](../reference/cli.md)
