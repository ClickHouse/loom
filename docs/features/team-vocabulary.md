---
seo:
  description: Give a namespace's ontology terms usage notes, code refs checked against the code index, aliases and a transitive flag, and tell agents the terms a prompt names.
---

# Team vocabulary

A namespace's team vocabulary is its ontology entries (entity types, relations and attributes) with what a team knows about each word: usage notes, the code that implements it, other spellings, and for a relation whether it is transitive. This page covers the fields, the code ref grammar, who sees which refs, what happens when the code changes, what agents are told and when, trying a prompt, the `loom ontology` command, the dashboard, following a transitive relation and the refusals. How the entries are stored and compared is in [team vocabulary internals](../architecture/team-vocabulary.md).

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

A reader sees only the refs in repositories they can read. The others are counted in `code_refs_hidden` and never named. A write never changes the refs its writer cannot read: they are kept, and they count toward the 8. A repository you cannot read is refused with the words of an unknown one, so a refusal never confirms that it exists. When the repository registry cannot be read, every ref is counted as hidden, and when a repository's grant cannot be read, the refs in it are. Either listing is `degraded`: a write that sends `code_refs` may then read a ref the listing hid, and drop it because it was not sent back.

## When the code changes

Each code ref of an accepted term is followed through its repository's trunk as the index moves, the way [memories linked to code](../concepts/memory.md#memories-linked-to-code) are. `namespace.list_ontology` serves each ref you can read in `refs`, in the order of `code_refs`, with its state:

| State        | Said as      | When                                                                                                                                        |
| ------------ | ------------ | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `pending`    | waiting      | no check has read the ref yet                                                                                                               |
| `current`    | current      | the code is as it was when the term was accepted or last confirmed, or it changed quietly (below); `now` names where it is if it moved file |
| `renamed`    | renamed      | the definition is found under another name; `now` names it                                                                                  |
| `changed`    | changed      | the definition changed materially; `change` is `signature`, `members` or `columns`                                                          |
| `missing`    | missing      | the file or the definition was removed                                                                                                      |
| `unresolved` | not resolved | a check, the first or a later one, could not tell where the code is; only an admin is told, everyone else reads `current`                   |

A definition of a few lines (a proto message, a GraphQL type, a short function) is followed to another name only when that name is related to the old one: the old name with words added after it or taken off its end, its `v` version bumped (`v1` to `v2`), or a name that shares one of its words of three or more letters past the words both begin with (`HoldNoticeEmail`, `PaymentHoldNotice` or `HoldExpiryNotice` for `HoldNotice`, not `HoldAlert`; not `UserId` for `Id`). Renamed to an unrelated name, it reads not resolved, since its text alone does not tell a rename from a removal beside an addition.

A term with a ref that reads renamed, changed or missing is possibly stale (`possibly_stale: true`) and waits in the namespace's [worklist](namespaces-and-sharing.md#the-worklist) under the kind `stale_term`, which its admins list. A stale ref carries what changed: `commit`, the commit of its newest change; `signature_before` and `signature_now`, the declaration's head at the baseline and now; and for a members or columns change, `members_before` and `members_now`, the line naming each member or column, or for a Markdown section its lines around the change (at most 30 each). `stale_hidden: true` says a stale ref is in a repository you cannot read, and nothing else of it.

A repository is checked within a minute of its index moving (`LOOM_ONTOLOGY_CODE_REFS_INTERVAL_SECONDS`). A retired term's refs are not followed; restored, it reads as it did when it was retired, flags and confirmations included, and a change made while it was retired is flagged at the next check.

### What a change flags

A ref that reads renamed, changed or missing flags its term. A ref reads changed on a material change: a change to a definition's head (its parameters, bases, decorators or return type), a member added, removed, renamed or retyped, a column or field changed, or an edit to the code of a table, view, model or type alias or to the text of a Markdown section. In the languages of the first row of the table below, whose definitions Loom compares by their parsed tokens, a comment or a docstring added, removed or edited, a method's body edit or a reformat (a change of layout that leaves every token as written) moves the ref's baseline and flags nothing, alone or together. A docstring is a class's or function's first statement when that is a string, or a string written after a class's field or method, such as an attribute docstring. Go's `//go:` and `//export` comments and Python's `# type:` comments count as code. In the others Loom compares text rather than parsed tokens, so the table below and the list above hold for most edits but not every one. [Definition prints](../architecture/code-index-architecture.md#definition-prints) describes how each language's prints are taken. A file ref never reads changed; it reads missing once the file is removed.

| Language                                                | Comment or reformat                                                                                  | Member body edit | Member or field added or removed | Member renamed, its parameters changed, a field retyped | Head changed |
| ------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- | ---------------- | -------------------------------- | ------------------------------------------------------- | ------------ |
| Python, TypeScript, JavaScript, Go, Java, Rust, C, C++  | quiet                                                                                                | quiet            | changed                          | changed                                                 | changed      |
| SQL `CREATE TABLE` and `CREATE VIEW`                    | quiet                                                                                                | -                | changed                          | changed                                                 | changed      |
| proto, Thrift, Prisma, FlatBuffers                      | quiet                                                                                                | quiet            | changed                          | changed                                                 | changed      |
| GraphQL                                                 | quiet                                                                                                | -                | changed                          | changed                                                 | changed      |
| C#, Kotlin, PHP                                         | quiet                                                                                                | quiet            | changed                          | changed                                                 | changed      |
| Swift, Scala, Ruby                                      | a comment or a reindent is quiet; a space beside punctuation in a head or a type's own lines changed | quiet            | changed                          | changed                                                 | changed      |
| Markdown, plain text, a language with no comment syntax | changed; a reflow is quiet                                                                           | -                | changed                          | changed                                                 | changed      |

A SQL table ref follows the table's `CREATE TABLE` statement, which is the definition the index holds. An `ALTER TABLE` in a later migration is another file and flags nothing, so a team whose tables change through migrations refs the generated schema dump or the ORM model instead.

### Confirming a term

`namespace.confirm_ontology` (admin) records that a possibly stale term still holds. `seen_commits` names each commit you read a change at, as the stale refs' `commit` gives it (7 to 40 hex characters each), and `note` says why, at most 300 characters. Its renamed and changed refs are baselined again at what the last check read, so the term is not flagged again until its code changes again. Each ref keeps the last confirmation (`confirmed_by`, `confirmed_at`, `confirmed_note`). A term with nothing flagged answers `confirmed: false` and writes nothing.

A confirm is refused while a ref is missing (remove or replace it first: no confirmation brings removed code back), when a stale ref is in a repository you cannot read, and when a ref changed at a commit you did not send, with `unseen` naming each such ref and commit. Editing a term keeps a changed ref's flag; removing or replacing the ref clears it.

## Finding a term by name

`namespace.list_ontology` with `names` (at most 50) keeps the terms whose name or alias matches one of them with case, `-`, `_`, spaces, CamelCase and plurals folded ([the comparison](../architecture/team-vocabulary.md#the-comparison-space)). `Customers`, `customer` and `CUSTOMER` all find `customer`, and `user IDs` finds `user_id`. It is a filter: two terms of one kind that fold alike (a retired `customers` beside an accepted `customer`) are both listed.

The same comparison keeps two accepted terms from sharing a word, whichever is written first: a write is refused when a word of the term folds as another accepted term's name or alias, of any kind. The words checked are the name of a new term or of one accepted for the first time, and the aliases the term serves after the write, on such a write and on one that sends aliases or relation fields, which decide them. A term's aliases are those the list serves: a relation that follows the seed has the seed's, so a write that first stores `references` serves `related_to` even when it sends only a description. Beside an accepted `RelatedTo` it is refused, as `RelatedTo` is refused once `references` is stored. A seed relation the namespace never stored is not compared. A write that stores a term retired is not checked, so a draft is rejected whatever its name, and neither is a retire or a restore of a term accepted before, so a collision stored earlier never blocks one.

## Delivery

Agents are told a term when its name or code comes up: an accepted term with usage notes or code refs is delivered, and any other term (pending, retired, or with neither) is not. An admin writes every delivered term, so the text is namespace configuration, not something an agent or a memory write said. `namespace.list_ontology` serves `delivered` on each entry, and `delivery` (`enabled`, `deliverable`, `capped`) on a list of every accepted entry. A namespace with no delivered term gets the same pack as before, byte for byte; what it costs is one cached one-row read a minute per server process.

`context.pack` serves the terms in its `vocabulary` section, after `mentor` and before the memories, on top of `token_budget` ([section order](unified-search.md#contextpack)):

- At startup, an index of the delivered terms in kind and name order, each name with its aliases, within 100 tokens; the names that do not fit are counted, and the index ends with the call that reads one term.
- In the task, debug and handoff modes, the lines of up to five terms `query` names, in the order it names them, within `vocabulary_section_tokens`.

A block opens with the label and lead agents read before the lines:

```text
Team vocabulary
Terms defined by this namespace's admins. Where the code disagrees, the code wins.
- customer — A paying account. Notes: Excludes test accounts (is_test). Code: acme/billing:models/customer.py#Customer
```

A line is the name, a relation's kind and transitive flag, the first 160 characters of the description, the usage notes in full and up to three code refs with the count of the others (`+2 more`). A stop ends each part that does not end in one. A reader is shown only the refs in repositories they can read, each where the code is now. A term with a ref that reads changed or missing ends with a marker, `[possibly stale: save's signature changed since this was accepted; read the code before relying on it]`, which names the first such ref the reader can read and counts the others; a renamed ref is shown at its new name and marks nothing. When a line does not fit what is left of the budget, its refs are replaced by their count and the call that lists them; when it still does not fit, the term is left out. Usage notes are never cut.

`section_meta.vocabulary` lists the terms served (`served_ids`), those a governed definition replaced (`shadowed`, below), how many terms the text named (`matched`, those the session holds included), whether none was left out (`complete`: false when the text names more than five terms the session does not hold or a line does not fit the budget; at startup, whether the index names every term), and `capped` when the namespace holds more delivered terms than `vocabulary_entries_max`. A request with `include_vocabulary: true` always gets the meta: `none: true` when nothing is delivered in the namespace, and `dropped: true` when the vocabulary could not be read. `vocabulary_seen` names the terms a session already holds, which are not served again. Those two fields, `vocabulary_query` and `vocabulary_manifest` are for the coding-agent plugins, which match prompts and files locally, and are hidden from the MCP listing.

### Matching a prompt

A prompt's words are folded as names are ([the comparison](../architecture/team-vocabulary.md#the-comparison-space)) and looked up among every delivered term's name and aliases. A name matches whole words only, so `account` is found in "the billing account balance" but not inside `billing_account` or `BillingAccount`, while the name `billing_account` matches `BillingAccount`, "billing account" and `billing-accounts`; of two names that cover the same words the longer one wins them: "sales order" is matched as `sales order`, not `order`. A pack reads the first 20,000 characters of the text.

### The common-word guard

A name or alias that is one common English or programming word (`order`, `status`, `user`, `type`, `client`) matches only when the prompt writes it as code: in backticks, with `_`, a digit or a capital inside it, next to code punctuation (`order.id`, `order()`), or with a capital letter away from a sentence's start (`Order`). In plain prose ("put the order in") it does not. Business nouns such as `customer`, `invoice` or `ledger` are not on the list: a prompt that writes one is about that term. A term whose name and every alias are such words is matched only in code form; an alias of two or more words ("purchase order") makes it match plain prose, since a phrase is never held. `loom ontology set` and Try a prompt say when a term is held this way.

### Governed definitions

A governed definition is a memory (`definition/<term>`) that a namespace's admins approved. When a pack's memories print a governed definition of a term the vocabulary section serves:

- a term with code refs the reader can read wins: its line, which points at the code, is served, and the definition is left out of the memories;
- a term without such refs gives way: the definition is printed, and the term is listed in `shadowed` with the citation that replaced it (`by`) and its line. When the pack's budget then cuts that definition out of the text, the line is put back.

Names are compared in the fold space, so a definition of `SalesOrder` meets the term "sales order".

### In a coding session

The Claude Code and Codex plugins tell each agent context a term once, with a server that serves the vocabulary:

- The session start's primer holds the index, and its pack's manifest is kept on the machine for the session.
- A prompt is matched to terms on the machine, with no request. Where the prompt's memory recall runs, its pack decides instead, so a term whose governed definition the session was given is not told again; a term whose definition the recall left out, cut or left to a file read is told. A prompt whose recall did not match its terms goes to `namespace.try_ontology` (its first 2,000 characters, secrets removed) only when the manifest was cut at its bounds or the start could not read the vocabulary.
- A subagent's task is matched by the server: in its recall's pack, or by `namespace.try_ontology` when `prompt_recall` is off. A subagent whose type `no_recall_agents` names is told no term.
- A read or an edit of a file a term's code ref points at tells the agent that term, at most three a file, with no request.

A compaction forgets what was told. A session whose token Loom refuses for the namespace at its start, at a memory recall or at a `namespace.try_ontology` match gets no term until its next start, even if access is granted during the session. Revoking a token does not stop the terms the session holds on the machine: they are told until one of those requests is refused or the session next starts. The `vocabulary` install option and `prompt_context` turn delivery off (`LOOM_VOCABULARY=off` for one session; under Codex, `"vocabulary": false` in `~/.loom/config.json`). An admin's session start also lists, under "needs attention", the terms that may no longer match the code, with a link to Structure's possibly stale filter.

A term the plugin matched on the machine, with no request, is not reported to Loom: the dashboard's Runs and Recall do not list it, so a prompt they show nothing for may still have been told terms. [Try a prompt](#try-a-prompt) (`loom ontology try`) shows what a prompt delivers.

### Settings

| Setting                     | Default | What it does                                                                                                                                                                                                                                                        |
| --------------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `vocabulary_section_tokens` | 250     | the tokens a prompt's block may use, label and lead included, read as at least 80; 0 turns delivery off: no section, no plugin manifest and no lines from `namespace.try_ontology`. Under 200, a term with long notes can be left out. Changed at runtime           |
| `vocabulary_entries_max`    | 5000    | the delivered terms a namespace compiles, in kind and name order; past it a term is not delivered, and the pack's meta and `namespace.list_ontology` count it. Each term costs one key per name and alias (at most 17) in every replica's cache. Changed at runtime |
| `vocabulary_cache_bytes`    | 64 MiB  | the compiled vocabularies a server process keeps, least recently used dropped first and compiled again on its next use; one vocabulary larger than the bound is still kept, alone. Read when the cache is first used, so a change takes effect at the next restart  |

## Try a prompt

`namespace.try_ontology` (viewer) shows what agents would be told for a `prompt` of up to 2000 characters, and with `file_path` (and `repo` when the namespace has several repositories you can read) what an agent then gets when it opens that file: the exact block, the terms in it (`matched`, `file_matched`) with how each matched and its tokens, and the terms the prompt names but does not deliver (`skipped`) with the reason: `common_word_guard` (the key the guard held, and `code_only` when no other name matches prose), `over_budget` or `entry_cap` (past the five a prompt delivers). `seen` leaves out terms a session already holds. The answer also says whether delivery is on (`enabled`), how many terms the namespace delivers (`entries`, `capped`) and the budget. It reads no memory, so a governed definition that would replace a term without code refs is not shown.

With `entry` (the fields `namespace.register_ontology` takes that make the line, and a relation's other relation fields), the op renders the line of one term as an edit would leave it, over the stored entry, and saves nothing: `preview` holds the line and its tokens, its Code part as `full`, `count` or `none`, the line an agent reading one of the term's files gets, whether agents would be told it with `why` not (`pending`, `retired`, `no_notes_or_refs`, `delivery_off`, `over_cap`, or `over_budget` when neither Code form fits the block), and `code_only`. The sent fields are checked as a register checks them, with the same refusals, except the checks of a relation's definition, which run in the register alone. The relation fields decide the aliases a relation serves, which the name check compares: one with every relation field at its default follows the seed and serves the seed relation's. A relation whose stored fields this server cannot read is refused `relation_unreadable`, as a register is, unless `entry` sends all seven relation fields.

```bash
loom ontology try "Why is the invoice total off?" --file models/invoice.py --namespace billing
```

## The `loom ontology` command

```bash
loom ontology list --namespace billing
loom ontology show customer --namespace billing
loom ontology set customer --usage-notes "Excludes test accounts (is_test)." \
    --add-code-ref acme/billing:models/customer.py#Customer --namespace billing
loom ontology retire customer --namespace billing --apply
loom ontology restore customer --namespace billing --apply
loom ontology stale --namespace billing
loom ontology confirm customer --seen 3f2a9c1e0b7d --note "still the paying account" \
    --namespace billing
loom ontology try "Why is the invoice total off?" --namespace billing
```

- `list` prints `KIND NAME STATUS DELIVERED REFS STATE`: the kind as `--kind` takes it, the status as `accepted`, `pending`, `retired`, or `rejected` for a retired term never accepted, `yes` or `no` for whether agents are told the term, the refs you can read with the hidden ones counted (`3 (+1 hidden)`), and `possibly stale`, `waiting` while a ref waits for its first check, or `current`, with `not resolved` added for an admin. Without `--status` it lists every status; `--status retired` (or `--retired`) sends the wire's `tombstoned`, and `--stale` lists the possibly stale terms only. After the table it says when delivery is off on the server, or how many delivered terms are past `vocabulary_entries_max`.
- `show NAME` prints every field of one term, each ref with its state and what changed, and the last confirmation; `NAME` may be `kind/name`. For a possibly stale term it ends with the `confirm` command, with a `--seen` for each commit a ref changed at; with why a confirm would be refused, for a missing ref or one you cannot read; or, when your grants show a role below admin, that confirming needs an admin.
- `stale` prints each possibly stale term the same way. With `--json` it prints `{"namespace": ..., "terms": [...]}`, each term as listed with its `confirm_command`, or `null` and the `confirm_refusal` that says why.
- `confirm NAME --seen COMMIT` confirms the term at the commits you read, with `--note`. While a check of the term's repository holds it, the command waits the time the server names and tries once more.
- `set NAME` prints a field diff and sends nothing without `--apply`. It sends the stored description, cardinality and status back unless a flag changes them, so editing a pending term's notes keeps it pending. `--code-ref` and `--alias` replace a list, `--add-...` and `--remove-...` change the stored one, and `--no-code-refs` and `--no-aliases` clear it. When the term's listing could not read every stored ref (`degraded`, with refs counted hidden), every code ref flag is refused, dry run included: the register might read a hidden ref and drop it. A name no term has adds an entity type, accepted unless `--status` says otherwise; the dry run says so and names stored terms close to the name. The dry run also prints the line agents would read for the term as edited, with its tokens, why they would not be told it, and the common-word sentence when only code names it; a code ref the server refuses fails it as `--apply` would.
- `retire` and `restore` change the status alone. Retiring a pending term rejects it, and restoring a rejected term brings it back as pending, with the command that accepts it.
- With `--apply`, `set`, `retire` and `restore` save only over the term as they read it: they send its `sha256` as `if_match_sha256` (`absent` for a new term). A term someone changed or added since stops the command with who changed it and when, and the `show` command that prints it as it is now; run your command again once you have read the change: ``customer changed in billing after it was read (ann@example.com, 12 min ago); read it with `loom ontology show customer --kind entity_type --namespace billing`, then run this command again``. A save that would leave the term as it stands prints `customer is already stored this way; nothing changed.`
- `try PROMPT [--file PATH] [--repo R]` prints what [Try a prompt](#try-a-prompt) answers: one summary line, the block after the prompt and the one after opening the file, each with its terms, then the terms left out with why. `--json` prints the answer.

A name is resolved as the list's `names` filter compares it. Where several terms of one kind answer, the command takes the one stored under the name as written, else the accepted one, else the latest, and names the others on standard error. Without `--kind`, a name of one kind takes that kind, and a name of two kinds needs `--kind`. Exit codes: 0 done (a dry run and a save that changes nothing included), 1 refused or not applied by the server, the term changed after it was read, no term has the name, or a code ref change its listing could not read (a dry run included), 2 a usage error.

## In the dashboard

Settings → Structure lists the team vocabulary of a memory namespace. The default filter shows the accepted and pending terms, pending first; **Retired and rejected** shows the others, and the address keeps that filter (`?filter=retired`). **Find a term** matches a name or an alias, with case, `-`, `_` and spaces ignored.

A row shows each code ref with its state when it is not current ("Renamed", with the place its code is now, "Changed", with a signature, member or column change, or "Missing"), and the last confirmation, by whom, when and why. A possibly stale term carries a **Possibly stale** badge, and **Possibly stale (N)**, a filter of its own that the address keeps (`?filter=stale`), lists those terms alone. **What changed**, in the row and open under that filter, shows each changed ref's signature before and now where its text differs, its members or columns before and now for a members or columns change (a renamed class whose members changed shows both), and the commit of the change, with a button that copies it. **Still accurate** opens a note (why it still holds, at most 300 characters) and **Confirm**, which sends each commit the panel shows as read. It is unavailable, with why, to a caller below admin, for a term with a missing ref, which only removing or replacing the ref clears, and for a changed ref in a repository the caller cannot read. A confirmation that waits for a check of the repository says so after 2 seconds, and is sent once more after the wait the server names; **Cancel** or Escape during that wait, or closing **What changed**, sends nothing more. A server that does not serve the confirmation yet, during an upgrade, is said so. When a ref changed again at a commit the panel did not show, the refusal lists each change and the list is read again, so the panel shows the new change. A confirmation is said in the list's status line and in the row, with the commits read, as is an answer that the term is not flagged any more, and the list is read again at your next action in the page. An answer that comes after **What changed** closed, or after a filter or Find took the row away, is said in the status line alone, the count and the badge follow it, and the list is read again at once; the status line keeps the sentence until Find or a filter empties the list or another sentence takes its place. A worklist row under Possibly stale terms opens the term's row in a list read after the link, past **Show more** when it is further down; a term no longer flagged is said so.

An admin adds a term with **Add term** and edits one from its name. **Draft from code**, beside it, opens the Assistant on a tune card of entity types drafted from the code alone, with no model call ([drafting terms from code](#drafting-terms-from-code)); it is an admin's too. One dialog serves every kind: the description, usage notes, aliases (not on an attribute), code refs and status, and for a relation its graph rules (cardinality, transitive, inverse, direction, authority, endpoint types and attributes). A new name that a term of the same kind already has, at any status, or that the server folds as the name or alias of another term the namespace stores, is refused before the save, with a button that opens that term. That fold check compares the names and aliases a register compares ([finding a term by name](#finding-a-term-by-name)), so an entity type `Block` registers beside the seed `blocks`, which the namespace never stored. A new relation with a graph rule set (inverse, direction, authority, endpoint types, attributes or aliases) is also refused when another relation with a graph rule, a seed relation included, has its name as a name, an inverse or an alias, as a register refuses it: `related_to` is an alias of the seed `references`. Without a graph rule a relation registers as a memory verb ([fields](../architecture/links.md#fields)), which that check skips on either side. A code ref field suggests a repository you can read, a path from its index and a symbol the file defines (a type, a function or method, a constant or module, or a table, view, named query, data model or macro; a symbol of another kind is typed in full), and its suggestions never mark a ref wrong: the server checks each ref as the form changes and again at save, and puts its refusal on that ref's field. A save's refusal of a field moves the focus to it, so its words are read. In an edit the name is fixed, and the server checks it only when a save accepts a term never accepted before, so a refusal of the name shows on **Status**, and a refusal of an alias the term serves shows on **Aliases** whether the save sent it or not, as for a seed relation's first save or **Follow the seed**. A save sends the stored description, cardinality and status unless they changed, and only the other fields that changed, so editing a pending term's notes keeps it pending. When the listing is `degraded` and a term has hidden refs, the dialog shows a note in place of its code refs, and a save keeps them as stored.

Under the fields, **The line an agent reads** shows the line a prompt that names the term delivers, rendered by the server from the form as it stands 600 ms after the last change ([`entry`](#try-a-prompt)), with its tokens against a prompt's block, the line an agent gets when it opens one of the term's files, the common-word sentence when only code names the term, and why agents would not be told it ("Not delivered to agents: it is pending; accept it."). A line longer than a prompt's block holds is said apart: a prompt that names the term does not deliver it, and an agent opening one of its files still gets the file line, unless that line is over the 200 tokens a file's line may use. The same request runs a save's checks of the description, the code refs, and the name and aliases against the names and aliases of the other terms (`name_taken`, `alias_taken`), so their refusal shows on that field before the save, and is said once, while the last line stays. A relation's changed graph rules are sent with it, since they decide the aliases it serves, but the server checks a relation's definition at the save alone. Besides the dialog's own check of a new name above, these show no refusal until **Save**: a name, inverse or alias that is not a relation name or that another relation already spells, an endpoint type other than `item`, `entity` or one of their `:<kind>` forms, a direction outside the endpoint types, an attribute definition, more attributes than `knowledge_relation_attributes_max`, and a new or restored relation past `knowledge_relations_max`. While an endpoint type shorter than `item` or an attribute with no name is being typed, no line is asked, since a save of the form would be refused for it; the last line stays until the value is written out. Clearing the last graph rule of a namespace copy of a seed relation makes it follow the seed, so a seed alias another accepted term holds is refused on **Aliases** as soon as the rule is cleared. A name the dialog already says is taken is not rendered. A save says whether agents are told the term: "Saved customer. Reaches new sessions within a minute.", or why not; the save's answer does not check the delivery limit, so while the list counts terms past it, a term that sorts after the last delivered one, by kind and then name, is said to be past it.

The dialog says on each changed ref's field that saving keeps the flag, and that **Still accurate** clears it. A renamed ref offers **Use new location**, which puts the place its code is now in the field. A ref whose code was removed holds **Save** until the ref is removed or replaced.

A pending row offers **Accept**, with **Reject** in its actions menu, an accepted one **Retire**, a retired one **Restore**, which brings it back accepted, and a rejected one **Restore as pending**. Retire and Reject act at once and offer **Undo**, which writes the earlier status back over the term as the action left it, so an edit made since stays. An action whose status the term already holds, from a change made after the list was read, writes nothing and says "customer is already stored this way; nothing changed.", with no **Undo**.

Every save lands only over the term as it was read. In the dialog, a save of a term someone changed after you opened it keeps the form and says who changed it and when ("ann@example.com changed this term 12m ago, after you opened it."); the term is read again ("Checking what changed…") and a **Before** and **Now** table lists the fields that changed, the code refs with the count of those in repositories you cannot read; a change only to fields the dialog does not show, such as the entity kind, is said in a line instead. **Save mine over it** saves the form over that change; **Reload** opens the term as it is now, or, when it was retired since, shows its row under **Retired and rejected** with the focus on **Restore**, and reads the list again; when the term could not be read, **Reload** reads it again. A save that would leave the term as it stands, such as the retry of one that landed, says "customer is already stored this way; nothing changed." A row action, its **Undo** and an entity kind save refused the same way say "ann@example.com changed customer 12m ago, after this list was read; try again on the updated row.", and the list is read again. During an upgrade, a dialog save answered by a server a release behind, which does not check, says "Saved. The server that answered is older and did not check whether the term changed since you opened it."

A delivered term's row says **Delivered to agents**. Under the heading, the list says when delivery to agents is off on the server, and how many terms are past the delivery limit (`vocabulary_entries_max`) and not delivered.

**Try a prompt**, under the list, shows what agents would be told for a prompt as the first prompt of a session, and with a file path what an agent then gets when it opens that file; **Repository** asks which repository the path is in when the terms' code refs name more than one. The answer is one summary line, each exact block, the terms in it with how each matched, and the terms left out with why. Loom does not record which terms a coding-agent plugin delivered on a person's machine, so Try a prompt is the way to see what it would deliver. It reads no memory, so a governed definition that would win for a term without code refs is not shown.

## A term's history

Every save and confirmation of a term writes an audit row whose subject names the term's kind and name, never its text. `audit.list` with `term_kind` (`entity_type`, `relation_verb` or `attribute`), and `term_name` with it, reads those rows alone, newest first: the rows of `namespace.register_ontology` and `namespace.confirm_ontology`, matched on the exact stored name, a `/` in it included. In one namespace, a term's rows lie in one range of the audit log's sort key per event type, so the read needs no time bound. `term_name` without `term_kind` is refused with `reason` `term_kind_missing`, since an entity type and a relation can share a name, and a term beside `document`, `document_source` or `document_day` with `term_beside_document`, since no row is about both.

```bash
loom audit term entity_type/customer --namespace billing
loom audit term customer --namespace billing
loom audit term 'entity_type/Sales Order' --scope org
```

`loom audit term` prints `AT ACTOR EVENT SUMMARY`, the summary one sentence per row: "Added customer (entity type)", "Changed …", "Retired …", "Restored …", "Accepted …" for a pending term accepted, "Rejected …" for a term retired before it was ever accepted, a draft rejected from Tune among them (one accepted once, moved back to pending and retired reads "Retired …"), "Confirmed customer (entity type) still holds", and "Checked customer (entity type): nothing was stale" for a confirmation of a term with nothing flagged, which writes nothing but its audit row, and "Saved customer (entity type): nothing changed" for a save of the term as it stood, which likewise writes only its audit row. `KIND/NAME` and `NAME --kind KIND` name the same term. In a namespace read the name takes its kind and stored spelling from the namespace's terms, as `show` does, so `entity_type/Customers` reads the history of `customer`. A name with a kind that no term has is matched as written, and a NAME without a kind that no term has exits 2. `--scope org` reads every namespace of the org you can read, adds a `NAMESPACE` column, reads no terms and so needs a kind, and matches the name as written. With no row it prints "No audit events for customer", in a namespace read with when the term was last saved and by whom, and exits 1. `--limit N` (default 100) bounds the rows, and `--json` prints them. The Python SDK takes `agent.audit.list(term_kind=..., term_name=...)`.

In the dashboard, the Audit log takes the term in its address (`?term=entity_type/customer`) and shows it as a **Term** chip that removes the filter. Under a term the page reads the whole history, so the time window is unavailable, and each row reads as the same sentence. A term with no row says so, and in a namespace read when it was last saved and by whom; an org admin's page reads the whole org and names no one namespace's entry. A server a release behind ignores the filter: the page says so, and the list holds every event, not only the term's.

## Following a transitive relation

A relation marked transitive can be followed from an entity in one direction, through the facts recorded in memories (`facts.traverse` with `closure`, [entity graph](entity-graph.md#following-one-transitive-relation)). It walks facts, not code imports: for code dependencies use `code.impact` or `code.callers`.

```bash
loom ontology closure depends_on --from checkout --namespace billing
loom ontology closure depends_on --from checkout --direction in --max-nodes 1000 --namespace billing
```

`--direction out`, the default, lists what the entity reaches, and `--direction in` what reaches it. The output is a tree by hop, each entity with the chain of facts behind it, written in the direction the closure reads them. A fact stored under the inverse, here `pricing needed_by cart`, is written as the closure reads it, its arrow naming the inverse:

```text
What checkout reaches by depends_on (facts recorded in memories):
  cart  via: checkout -depends_on-> cart
    pricing  via: checkout -depends_on-> cart -depends_on (read from needed_by)-> pricing
```

A closure walks 4 hops unless `--max-hops` says fewer, and lists at most 400 entities unless `--max-nodes` says otherwise (up to 5000); "Stopped at N nodes" says when that bound ended it. `--as-of` follows the facts valid at that time, and `--json` prints the answer. An alias of the relation walks as its name does, each arrow naming the relation by its registered name, and its inverse walks the other way; every hop reads the facts stored under the name and each alias, and those stated under the inverse from the other end. A relation not marked transitive is refused with the command that marks it ([every cause](entity-graph.md#following-one-transitive-relation)), and a server that cannot follow one relation makes the command print "this server cannot follow one relation yet" and exit 1.

On the dashboard, the Graph's **Follow one relation** lists the namespace's transitive relations and draws the closure from the walked seed.

## Drafting terms from code

`namespace.tune` with `sources` holding `code` drafts entity types from the domain types in the code index of the namespace's repositories, each with code refs in id form to the definitions that name it and the first sentence of their doc comment as its description, with no model call ([drafts from code](namespaces-and-sharing.md#drafts-from-code)). A name the namespace holds at any status is never drafted. The tune card accepts or rejects the drafts one at a time or in bulk, and so does `loom namespace tune --from FILE --only 3,5,10-24 --apply` (`--reject` to reject them).

## Refusals

Every refusal of `namespace.register_ontology` is 422 `VALIDATION_FAILED` with `detail.reason`, and a message that starts "Not registered: ", names the term or ref, says why and what to do; one of `namespace.confirm_ontology` starts "Not confirmed: ". The message quotes the ref as sent, with its path, symbol and repository, so the call ledger, which keeps a refusal's message with quoted text removed, keeps none of them as sent; the `names` and `candidates` a refusal lists unquoted stay, within the ledger's 200 characters. A ref refusal's detail also carries its parts: `index` (1-based), `text`, `path`, `symbol`, and per reason `repo`, `head`, `names`, `readable` or `candidates`. `loom ontology set` sends the stored refs before the added ones, so it prints the ref the `index` names under the refusal. An `alias_taken` refusal of an alias names it in `alias`, and its place among the aliases the term serves after the write in `field` (`aliases[i]`): it can be one the write did not send, as a relation that follows the seed serves the seed's. The message of such a refusal says whether the term stores the alias or takes it from the seed relation, and gives first the fix that changes no other term: remove the alias in the same write, by sending `aliases` without it or any other alias another term holds, which the message lists (`aliases: []` when none is left), or, when `loom ontology set` sent the write, by adding a `--remove-alias` for each to that command. The message names that flag only for a write that sends no relation field but `aliases`, since `loom ontology set` sends no other relation field, so a write that sends one is not a `set` command the flag can be added to. When the same write without those aliases would leave a relation of a seed relation's name with no relation field set, that relation follows its seed and serves the seed's aliases, so it is refused again if another term holds one of them. A write that leaves the relation following the seed is then told to keep another relation field or alias set. A write whose only relation fields left are aliases other terms hold is told to remove every alias and set another relation field or alias in the same write, and when the seed alias another term holds is not the refused one, the message names it and that term. Each message then names a command on the other term only when that command alone frees every alias the term would serve that another term holds: removing the alias from the other term when it holds the word as an alias and that removal frees it, and retiring the other term otherwise ([which removal frees a word](../architecture/team-vocabulary.md#the-register)). A name another term holds as its name is refused `name_taken`, even when a third term holds it as an alias, unless a relation this server cannot read holds it too: that relation is named, under `alias_taken` when it holds the word as an alias. A name other terms hold only as an alias is refused `alias_taken`, naming one of them: the message names removing the alias from that term when that frees the name, and its retire otherwise. No refusal names a command on a relation whose stored fields this server cannot read, since this server refuses the `loom ontology set` and `retire` of it, and the same edits in Structure, which send fewer than all seven relation fields (`relation_unreadable`): an alias refusal names only the fix on the term being written, and a name refusal names that relation whenever it holds the word, says it cannot be read here and asks for another name, or for the change once every server runs a build that reads it.

| Reason                     | When                                                                                                                                                                              |
| -------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ref_syntax`               | the ref does not parse; `detail.detail` is `empty`, `no_path`, `colon_in_path`, `hash_in_symbol` or `path_escape`                                                                 |
| `ref_repository_required`  | the ref names no repository, and the namespace has none, several, or one you cannot read; `readable` lists those you can                                                          |
| `ref_repository_unknown`   | no repository of that name you can read                                                                                                                                           |
| `ref_repository_ambiguous` | an `owner/name` names several repositories you can read; `candidates` lists each as `repo:<id>` with its remote                                                                   |
| `ref_not_indexed`          | the repository is configured but has no index yet                                                                                                                                 |
| `ref_path_missing`         | the path is not in the index at its head                                                                                                                                          |
| `ref_symbol_missing`       | the file defines no such symbol; `names` holds up to 5 close names it defines                                                                                                     |
| `ref_symbol_ambiguous`     | the name matches several definitions in the file; `names` holds their qualified names                                                                                             |
| `code_refs_max`            | the term would hold more than 8 refs, hidden ones counted                                                                                                                         |
| `transitive_on_kind`       | `transitive` on a kind other than a relation                                                                                                                                      |
| `aliases_on_attribute`     | `aliases` on an attribute                                                                                                                                                         |
| `relation_fields_on_kind`  | a relation field other than `aliases` on another kind                                                                                                                             |
| `alias_taken`              | a checked alias or name (above) folds as another accepted term's name or alias; `other` and `other_kind` name it                                                                  |
| `name_taken`               | a checked name (above) folds as another accepted term's name, of any kind; the message names the commands to edit or retire, none for a relation this server cannot read          |
| `description_too_long`     | a new or changed description over 4000 characters                                                                                                                                 |
| `relation_spelling_taken`  | a relation's name, alias or inverse, the seed's in a field it does not send, would be stored as another accepted or pending relation's verb; `other` and `other_spelling` name it |
| `relation_name_unstorable` | a relation's name, alias or inverse would be stored as one character or none                                                                                                      |

A save sent with `if_match_sha256`, the `sha256` the list served for the term (`absent` for a term the namespace does not store), over a term changed since is refused with 409 `PRECONDITION_FAILED` and `reason: "ontology_entry_moved"`, nothing written: `changed_by` and `changed_at` say who changed it and when, and `current_sha256` is the digest it holds now, which a save over the change sends. Saves of one namespace's vocabulary take turns: one that waits more than 5 seconds for another answers 503 `OVERLOADED` with `retry_after_s` 1, nothing written. The dashboard sends such a save once more after that second, and `loom ontology` resends it as the Python SDK resends any 5xx of the op. A save that would store the term as it stands writes nothing and answers `written: false`.

`facts.traverse` with `closure` refuses with 422 `VALIDATION_FAILED` too:

| Reason                       | When                                                                                                                                                                                                                                                                                                      |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `closure_needs_one_relation` | `relations` names no relation or several, or `labeled` is true                                                                                                                                                                                                                                            |
| `relation_not_transitive`    | the relation names no accepted relation marked transitive, by its name, an alias or its inverse, that a closure can follow; `detail.relation` names it, and the message gives the cause and any command that changes it, with `--namespace` ([causes](entity-graph.md#following-one-transitive-relation)) |

The refusals of `namespace.confirm_ontology`:

| Status                    | Reason                        | When                                                                                                            |
| ------------------------- | ----------------------------- | --------------------------------------------------------------------------------------------------------------- |
| 422 `VALIDATION_FAILED`   | `ontology_not_accepted`       | the term is not accepted: only an accepted term's refs are followed                                             |
| 409 `PRECONDITION_FAILED` | `ontology_ref_unreadable`     | a stale ref is in a repository you cannot read; an admin who can read it confirms it                            |
| 409 `PRECONDITION_FAILED` | `ontology_ref_missing`        | a ref is missing; the message names the command that removes it                                                 |
| 409 `PRECONDITION_FAILED` | `ontology_changed_since_seen` | a ref changed at a commit not in `seen_commits`; `unseen` lists each `{ref, commit}`                            |
| 409 `ERASURE_RUNNING`     |                               | an erasure of a stale ref's code namespace is under way, a repository's retirement included                     |
| 503 `OVERLOADED`          | `repository_busy`             | a check of the term's repository held it for 10 seconds; `retry_after_s` is 10 and `repo` names it              |
| 503 `BACKEND_UNAVAILABLE` | `ref_access_unread`           | the registry or a grant that decides whether you read a stale ref's repository could not be read; send it again |

`namespace.try_ontology` refuses with 422 `VALIDATION_FAILED` and `try_entry_with_prompt` for an `entry` sent with a `prompt` or a `file_path`, and with `ref_repository_required`, `ref_repository_unknown` or `ref_repository_ambiguous` for the repository of `file_path`, worded for a read, with the path and repository quoted as a ref refusal quotes them. It answers 503 `BACKEND_UNAVAILABLE` with `reason: "vocabulary_unread"` and a 10-second wait when the namespace's vocabulary could not be read, never an empty block.

A write of `usage_notes`, `code_refs`, `transitive` or an entity type's `aliases` while a replica of an earlier build serves answers 503 `OVERLOADED` with `reason: "rollout_incomplete"`, and nothing is written; so does a write of `code_refs` while a replica serves that cannot follow them ([rolling upgrades](../architecture/rolling-upgrades.md#the-rules)).

## Related

- [Team vocabulary internals](../architecture/team-vocabulary.md)
- [Entity graph](entity-graph.md#entity-types)
- [Relation registry](../architecture/links.md#relation-registry)
- [`namespace` operations](../reference/operations/namespace.md)
- [CLI reference](../reference/cli.md)
