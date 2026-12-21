# Team vocabulary internals

The team vocabulary is the usage notes, code refs, aliases and transitive flag an ontology entry carries in `loom.namespace_ontology`. This page describes the columns, the comparison space every name check uses, how a code ref is resolved and who sees it, the register's order of checks, the rolling upgrade, tenant isolation and the audit. What a term is from the caller's side, the command and the refusals are in [team vocabulary](../features/team-vocabulary.md).

## The columns

`schemas/migrations/315_ontology_vocabulary.sql` adds four columns to `loom.namespace_ontology` (`ReplacingMergeTree(version)`, key `(org, namespace, kind, name)`):

| Column          | Holds                                                                                                      |
| --------------- | ---------------------------------------------------------------------------------------------------------- |
| `usage_notes`   | at most 300 characters                                                                                     |
| `code_refs`     | at most 8 refs in id form, `<repo_id>:<path>[#<symbol>]`, the 10-hex repository id first                   |
| `transitive`    | 1 for a relation verb a closure walk follows; 0 on every other kind                                        |
| `ever_accepted` | 0 while the entry was never accepted; the column default, 1, is what a row written before the column reads |

Every register writes every column, so the newest version of a key holds the whole entry. A field the call leaves out is copied from the stored row (`vocabulary.kept`). An entity type's `aliases` lives in the existing `aliases` column, which a relation verb already used for its upstream spellings.

`ever_accepted` is server-written: 1 once a write stores the entry accepted, kept by later writes, and 0 for a new entry that is not, unless it is a seed relation's, which was accepted before the namespace stored it. It is served as `rejected` on a retired entry and decides what a restore brings back: an entry never accepted comes back pending, so it does not join extraction's entity types unreviewed. A row written before the column reads 1, which restores as accepted, as every entry did before.

The ontology cache (`namespace_ontology._snapshot`) reads `transitive` beside the relation fields and nothing else of the vocabulary: `load_transitive` answers the accepted transitive verbs as the triple writer stores them (`lemma_relation`). The notes and refs are read only by the list and the register.

## The comparison space

`server/identity/domain/vocabulary_fold.py` is the one comparison of names, version 1. `fold_tokens(text)` normalises the text to NFKC, splits it into subtokens and singularises each:

- **Subtokens.** A split at every character that is not a letter or a digit, at lower to upper (`billingAccount`), before the last capital of an acronym that starts a word (`HTTPServer` gives `http`, `server`), and between a letter and a digit (`v2Api`). Upper and lower are Unicode's, so `ЗаказКлиента` splits as `BillingAccount` does, and a script without case is never split inside a run. Each subtoken is lowercased with `str.lower()`. An acronym's plural `s` (`APIs`, `IDs`) stays with the acronym and is dropped, since once lowercased the singular rules could not tell it from a word's last letter.
- **Singular.** By the first rule that applies: three characters or fewer, or in `INVARIANT_S` (`news`, `series`, `alias`), as is; in `PLURALS` (`caches`, `cookies`, `quizzes`), its listed singular; `ies` with five characters or more, `y`; `sses`, `uses`, `xes`, `ches` or `shes`, without `es`; `ss`, `us` or `is`, as is; `s`, without it.

`key_text(name)` joins the tokens with `_`: `sales_orders`, "sales orders", `SalesOrder` and "Sales-Order" all give `sale_order`. The list's `names` filter, `alias_taken` and `name_taken` compare `key_text`, so a name one of them finds is a name the others find. The fixture `integrations/claude-code-plugin/tests/fixtures/vocabulary-fold.json` holds about 160 texts with their tokens and key; `tests/unit/test_vocabulary_fold.py` holds the fold to it, and a port of the rules to another language reads the same file. A change to a rule or a list is a new fold version and changes the fixture.

The module also holds `COMMON_WORDS`, generic English and programming words each its own singular, with `code_only` and `guarded`, which say whether a term is named only by such words.

## Resolving a code ref

`server/identity/domain/code_refs.py` parses `[<repo>:]<path>[#<symbol>]`: the text splits on its first `#`, then its head on its last `:`, so a repository written as a remote with a `:` of its own (`git@host:owner/name.git:src/x.py#X`) parses. A repository part holds a `:` only where it names a host first, after a scheme, or as `repo:<id>`: past any `scheme://`, a `:` after the first `/` of the repository part was meant for the path, which cannot hold one, and is refused (`colon_in_path`), while a port or the `:` of `login@host:` before that `/` is accepted (`ssh://git@host:2222/acme/billing.git:x.py` parses). The path is normalised and may not leave the repository.

`server/identity/app/code_refs.py` resolves the refs of one register in parallel; the first refusal by position is raised. For each ref:

1. **The repository.** Omitted, it is the namespace's one repository, counting the namespace's own (`namespace_repo_tag`), its anchor rules' document repository and the repositories the stored refs of its entries that are not retired point at, and the caller must be able to read it. A namespace with several, or with one the caller cannot read, refuses the ref as one with none does, listing only the repositories the caller can read, so the refusal confirms nothing about the others. A bare `owner/name` that several configured repositories share takes the one the caller can read and refuses several, listing them by id. Any other form goes through `readable_repository`, which answers an unknown and an unreadable repository alike.
2. **Kept.** A ref equal to one the entry stores is kept as stored once its repository is readable, with no index read.
3. **The index.** The repository's indexed head (`ref_not_indexed` without one), the path in the index at it (`present_paths`), and the file's definitions of the symbol's bare name (`indexed_file_definitions`, one read of that file's rows). The exact qualified name wins; else every definition the symbol is a dotted suffix of. Several answer `ref_symbol_ambiguous`. None reads the file's names (`names_in_file`, at most 50 rows) and lists the 5 closest by edit distance.

A resolved ref carries its definition's kind and signature: the signatures of the name's overloads in line order, joined and cut at 500 characters (`code_symbols.signature`).

## The register

`handle_namespace_register_ontology` runs, in order:

1. a field the kind does not take: `transitive` off a relation verb, `aliases` on an attribute, another relation field off a relation verb;
2. the fleet gates: the relation registry's for a relation field, `VOCABULARY_MIGRATION`'s, uncached, for `usage_notes`, `code_refs`, `transitive` or an entity type's `aliases` ([rolling upgrade](#rolling-upgrade)), and for `code_refs` also `code_refs.require_code_refs_writable`, the one gate every writer of refs asks, read at most once per 30 s per process;
3. the stored entry, and the namespace's snapshot rows where a check reads them, under sequential consistency;
4. `description_too_long` for a new or changed description over 4000 characters;
5. a relation's definition and count checks;
6. `alias_taken` and `name_taken` against the other accepted entries, for sent aliases, and for the name of a new entry or of one never accepted (`ever_accepted` 0) that the write accepts. A write that stores the entry retired checks nothing, as a retired entry matches no words, so a draft is always rejected; a status change of an entry accepted before checks nothing, so a collision stored earlier never blocks a retire or a restore;
7. the refs: the sent ones resolved, then the stored refs the writer cannot read appended, never dropped; `code_refs_max` counts both;
8. the insert, and the snapshot dropped (`_forget`).

## Isolation

Every statement reads and writes one `(org, namespace)`. A ref names a repository of the same org. A reader sees the refs of the repositories it can read (`readable_repo_ids`, one `readable_repository` per distinct repository, failing closed); the others are counted and never named. A writer cannot read, so cannot remove, a ref into a repository it does not read: the register appends those to what it stores. A refusal never names or counts a repository the caller cannot read, and an unreadable repository answers with the words of an unknown one ([security](security.md#team-vocabulary-code-refs)).

## Identity and provenance

An entry is namespace configuration, written by an admin: the row carries `org`, `namespace` and the writer (`created_by`), as the relation registry's rows do, and no agent, user or session. The census classifies the table as holding no memory content: a usage note and a code ref are an admin's declaration, not something a memory write or an agent said.

## Audit

The register's audit subject holds before and after of the entry without free text: the description and the usage notes as their sha256 and length, the code refs as their count and a sha256 over the sorted id forms the writer reads and the count of the others, and `transitive`. A write never changes the refs its writer cannot read, so an equal digest means the refs were kept, and nothing of a repository the writer cannot read can be guessed from it.

## Rolling upgrade

A build before the migration rewrites a row without the four columns, which resets them. So the register stores a vocabulary field only once `machines.fleet_at` says every live replica runs `VOCABULARY_MIGRATION`; before then it answers 503 `rollout_incomplete`, and no row holds a vocabulary value while that build serves. An older build names the three fields and the list's `names` in `ignored_args`, and the SDKs raise `NotAppliedError` (`APPLIED_FIELDS`). The full rule is [entry 582](rolling-upgrades.md#the-rules).

## Source entry points

- `server/identity/domain/vocabulary.py`: the bounds, `VOCABULARY_MIGRATION`, `kept`.
- `server/identity/domain/vocabulary_fold.py`: `fold_tokens`, `key_text`, `COMMON_WORDS`.
- `server/identity/domain/code_refs.py`: `parse_ref`, the stored and display forms.
- `server/identity/app/code_refs.py`: `resolve_refs`, `readable_repo_ids`, the refusal texts.
- `server/identity/app/namespace_ontology.py`: the register, the list, `load_transitive`, the audit subject.
- `server/code/app/memory_links.py`: `indexed_file_definitions`, `names_in_file`.
- `sdk/python/loom/cli_ontology.py`: `loom ontology`.

## Invariants

- Every name check compares `key_text`; the fixture pins it.
- A write never drops a stored ref its writer cannot read.
- A reader is never told the name of a repository it cannot read, nor whether it exists.
- No row holds a vocabulary value while a replica of an earlier build serves.
