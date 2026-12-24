# Write links from a source's metadata

A source's link profile says which of its items' metadata fields name other items,
people or entities, whether the URLs in their text are links, which references in their
text its extractors read, and which of those links are strong. Each item's links are
derived from its stored copy, so agents can follow an issue to the change that fixed
it, or a page to the pages it cites, without reading the text again. This guide edits a
profile on the dashboard, the server CLI and HTTP, previews each change before it is
written and applies it.

A profile belongs to a source that the server syncs. A source assigned to a worker takes
none, and no link of its items is derived from their fields or text: its items are its
worker's.

## What a profile holds

| Key            | Default | What it does                                                                     |
| -------------- | ------- | -------------------------------------------------------------------------------- |
| `link_edges`   | `true`  | Off: the profile writes no link of the source's items, from fields or text       |
| `person_edges` | `false` | On: a field rule with `to: "person"` links an item to the people the field names |
| `links`        | `[]`    | Field rules: the metadata fields whose values are links                          |
| `trust`        | `[]`    | Trust entries: the origins whose links are strong                                |
| `extractors`   | `[]`    | Reference extractors: rules that find references in each item's title and body   |
| `container`    | `null`  | How an item's own container and number are read from its address                 |

A change is a patch. Each key sent replaces that part of the stored profile, a key left
out keeps what is stored, and `[]` clears a list. So a change of one field rule sends
`links` alone, and the other keys stay as they are on every build.

## Field rules

A field rule turns each value of one metadata field into one link from the item:

```json
{
  "id": "parent",
  "field": "parent",
  "relation": "child_of",
  "to": "address",
  "template": "https://tracker.example.com/acme/{value}"
}
```

| Field         | What it holds                                                                                                                  |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `id`          | The rule's name in the profile, unique in its list; `text` is reserved                                                         |
| `field`       | The metadata field, a dotted path for a nested one (`fields.parent`); a list's values each make a link, at most 100            |
| `relation`    | A relation the namespace's registry holds, or one of its inverse spellings (`child_of` is stored as `parent_of` the other way) |
| `to`          | `address` (an item), `entity` (an entity of `entity_kind`) or `person`                                                         |
| `template`    | The address a value names, with `{value}` once; a `person` rule takes none                                                     |
| `entity_kind` | With `to: "entity"`: the entity's kind, as the relation's ends allow                                                           |
| `reverse`     | `true`: the link goes from the value's address to the item                                                                     |
| `attributes`  | Attributes the relation defines, written on every link of the rule                                                             |

A value that is not text or an integer, names no valid address, or holds a contact such
as an email address, plain or percent-encoded, alone or once its template is filled in,
is counted under the item, never written, and so is each value of a field past its
first 100. A `to: "person"` rule is the one that names people, by the principal the
field holds: an entity rule of kind `person`, or an address rule whose template is a
person's address, is refused. While `person_edges` is off, a value whose address is a
person's is counted under the item and never written, whatever the rule's `to`.

## URL links

With `link_edges` on, each absolute `http` or `https` URL in an item's prose is a
`references` link from the item to that address: fenced code and the frontmatter are not
read, a closing punctuation or Markdown emphasis mark (`**`, `~~`) is not part of the
URL, and an item states at most 500, each address past them counted under the item. Each
address is linked once, whichever of its forms the text holds (a document's edit and
view links, with or without a closing `/`), and an item never links to itself. Two URLs
that differ in their query name two items. A URL that holds a contact, such as an email
address in its path or query, plain or percent-encoded (`%40`), is counted under the
item, never written. The contact rule is deliberately broad, so a path that pins a
version after an `@` (`/npm/pkg@1.2.3/`) reads as one and is dropped too.

## Reference extractors

An extractor reads each item's title and body for references, such as `closes #12` or a
ticket key, and links the item to each one it accepts. An entry is either a rule Loom
ships, named by its id, or a [reference rule](../architecture/links.md#reference-rules)
of your own:

```json
{
  "extractors": [
    { "default": "closing_references" },
    {
      "id": "ticket_refs",
      "pattern": "\\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\\b",
      "address": {
        "template": "https://tracker.example.com/{project}/{number}",
        "context": "none"
      },
      "output": [{ "type": "link", "relation": "references" }]
    }
  ]
}
```

A shipped rule runs at the version this server ships, so an upgrade that ships a new
version derives the items again with it; `knowledge.source.list` names the shipped
rules in `extractor_defaults`. An inline rule names its own `version`: raise it when
you change the rule, so its counts start again. Each id is used once in the list
(`extractor_duplicate`) and by no field rule (`rule_id_shared`), and a profile runs at
most `knowledge_extractors_per_source_max` extractors (64 by default).

The extractors run in the order listed and share each item's
`knowledge_extractor_matches_per_item_max` matches (500 by default), so an earlier
extractor's matches are kept first and the rest are counted `capped`. An extractor
matches a reference once over the item's title and body, so one named in both is one
link, strong when either field's is. Your own rules read at most 8,192 characters of
each item in all, its title and body once per rule and the text around each match
their exclusions read, in text order: a rule within every compile bound may read
slowly, and this bound keeps one item's scans to about a tenth of a second. So only
the first of your rules in the list read a longer item whole: at most two read an item
of 4,096 characters, and on one past 8,192 the first reads its start and the later ones
little or nothing. Put the rules that matter most first. A scan stops at the last
blank, line end or list separator before the bound, or at the bound itself in text with
none, and a match that runs into the stop is not read. A rule cut there reads nothing
more of the item, is counted `read_in_part` under its rule, in the list's counters and
the preview's totals, and the item keeps the links that rule holds, since the
references past the cut are unknown. Loom's shipped rules read each item whole. A
`link` output links the item to the match's address under its relation, and a
`mention` output links it to the entity its capture names (`mentions`, to
`entity:<kind>/<value>`). A match whose end holds a contact, such as an email address,
is counted `contact_dropped`, and one that names a person while `person_edges` is off
is counted `person_edges_off`; neither is written. A `key` output writes no link: it
keys the item's chunks (see [Key outputs](#key-outputs)).

A reference that names no container of its own, such as a bare `#12`, takes the item's
own: set `container` to the pattern that reads it from the item's address and the
prefix its fields fill.

```json
{
  "container": {
    "pattern": "^https://tracker\\.example\\.com/(?P<project>[A-Z]+)/(?P<number>[0-9]+)$",
    "prefix": "https://tracker.example.com/{project}/"
  }
}
```

The pattern names each container field as a group, and `number` for the item's own
number. A `range` validator then reads the highest number stored under the prefix, or
the item's own when it is larger, and drops a number past it plus the margin
(`out_of_range`). An item's own container and number are read from its address in
canonical form (scheme and host lower-cased, a web address's fragment dropped), and the
stored highest from each address as the source stored it: for a source whose stored
addresses differ from that form, write the pattern to match both and the prefix as
stored, or the stored numbers are not counted. `"container": null` removes the rule. A
bare reference takes the fields its rule's address needs from the container by name, so
one whose container rule has no group of that name is counted `unknown_container`.

### Shipped rules

Each shipped rule links to an address of the form `github://<owner>/<repo>/...`. A bare
form, one that names no repository, resolves only in the item's own container, so for
items stored under `github://<owner>/<repo>/issues/<number>` a profile that runs one
sets a container rule whose groups are `owner` and `repo`, the fields of the rules'
addresses:

```json
{
  "extractors": [{ "default": "closing_references" }, { "default": "commit_references" }],
  "container": {
    "pattern": "^github://(?P<owner>[^/]+)/(?P<repo>[^/]+)/issues/(?P<number>[0-9]+)$",
    "prefix": "github://{owner}/{repo}/issues/"
  }
}
```

- `closing_references` links an item to each issue it closes, under `fixes`: a line or
  list item that starts with `close`, `fix` or `resolve` in any form (`closes`, `fixed`,
  `resolved`), then `#12`, `owner/repo#12` or the issue's URL, so `does not close #12`
  inside a sentence links nothing. It skips code blocks and spans, HTML comments and
  quotes, and drops a number more than 500 past the highest known in the container
  (`out_of_range`). A bare `#12` needs the container rule above; without one it is
  counted `unknown_container`.
- `url_references` links an item to each issue URL in its text, under `references`. A
  URL names its repository, so the rule needs no container rule.
- `commit_references` links an item to each commit it names by its full 40-character
  hash, under `references`: bare, as `owner/repo@<hash>` or as the commit's URL. A bare
  hash needs the container rule above; a short hash matches nothing.

## Key outputs

A `key` output turns each accepted match into an exact lookup key, `<kind>:<value>`,
on the chunks of the item's body that hold the match: `kind` is the output's key kind
and `value` its capture, case-folded. One extractor can mention an entity and key the
same match:

```json
{
  "extractors": [
    {
      "id": "error_codes",
      "pattern": "\\berror (?P<code>[0-9]{1,5})\\b",
      "address": { "template": "error:{code}", "context": "none" },
      "output": [
        { "type": "mention", "entity_kind": "error_code", "capture": "code" },
        { "type": "key", "kind": "error_code", "capture": "code" }
      ]
    }
  ]
}
```

An item whose text says `failed with error 62` gets a `mentions` link to
`entity:error_code/62`, and the chunk that holds the match gets the key
`error_code:62`. A match that spans two chunks keys the chunk it starts in, and one in
the overlap of two chunks keys both. A value the text repeats is one match, so only the
chunk where it first appears outside a hidden passage gets its key. A search that sends
the key kind in `kinds` looks the query's terms up as its keys, so `search.query` for
`62` with `kinds: ["error_code"]` finds that item
([searching by key kind](../features/knowledge.md#searching-by-key-kind)).

- **Kinds.** A key kind is lowercase letters, digits and `_`, starting with a letter,
  as the profile's schema checks every kind, and at most 32 characters
  (`profile_key_kind`). It is not a kind a source carries, such as `recording`, or
  `mcp` for a worker's source (`profile_key_kind_reserved`).
- **Text.** Keys come from the body only, and never from a passage the text hides, so
  no key holds hidden text. A value longer than 128 characters gives no key. A `range`
  validator reads the highest number stored in the item's container, as it does for a
  link.
- **Limit.** The extractors with a key output share the item's match limit and scan
  budget among themselves, in profile order, apart from the link and mention outputs,
  and your own rules among them read at most 8,192 characters of each item, as they do
  for links. A match past the limit, or past the budget or the characters read, gives
  no key, and a match in a hidden passage takes none of the limit. An extractor whose
  outputs are all keys runs only in a write that keys the item's chunks (see **When**),
  never in the derive, so it takes none of the links' limit and `knowledge.source.list`
  counts no match of it.
- **When.** An item's chunks are keyed, with the profile stored at that moment, by
  every write that leaves the sync as the item's author: the sync's own write, and a
  write that sends a synced item's text again unchanged, such as `loom rechunk` or
  `knowledge.update_metadata` with `reindex=true`. A write that makes an agent, a
  person or an uploader the author, with new text or a new original, keys nothing.
  After an apply that changes a key output, the backfill writes again each stored item
  whose chunks do not hold the keys the profile gives
  ([apply, backfill and cancel](#apply-backfill-and-cancel)). Keys are not part of what
  is embedded, so a write that only changes keys reuses every stored vector.

## Trust

A link is strong when a trust entry matches its origin or, for a field rule's link, when
its relation's authority class in the registry is `strong`, and a lead otherwise: a link
worth following that no trusted origin or strong relation stated. An entry sets at least
one of:

| Field       | Matches                                                          |
| ----------- | ---------------------------------------------------------------- |
| `rule`      | The field rule's or extractor's id, or `text` for a URL link     |
| `field`     | The metadata field                                               |
| `container` | A prefix of the item's address, its scheme and host without case |
| `author`    | The item's author as the source stored it, compared without case |

An entry matches when every field it sets does, so `{"id": "own", "rule": "parent",
"container": "https://tracker.example.com/acme/"}` makes the `parent` links of the acme
project's items strong. A relation the registry marks as a lead stays a lead whatever
the entry says. The preview names what made each link strong: the first entry that
matched, or `relation:<name>`.

## Preview, then apply

A dry run checks the change and previews it on a stable sample of up to 200 of the
source's stored items that you can read, with nothing written: the rule ids it adds,
removes and changes, the links each item would gain, keep with a new authority, trust
entry or attributes, and lose (up to 50 items and 20 links of each), and the counts of
what the registry refuses and what is dropped. With extractors, each item lists its
first 10 matches with their text, up to 60 characters either side and the end each
asserted or why it asserted none, and the totals add what the extractors matched and
dropped by reason (`match_out_of_range`, for example). With a key output, each item
lists the first 20 keys a write would give its chunks, one for each key output of a
match, with the characters each was matched at, and the totals count the key matches
that give a key, those that give none (`key_too_long`, `key_capped`), the candidates in a
hidden passage the preview reads (a hidden slide or sheet, or one a person showed to
agents; `key_hidden`, counted before the exclusions, validators and repeats are checked)
and the extractors whose scan stopped short (`key_read_in_part`); an item with a key is
listed even when its links do not change. The preview reads each item as an agent reads
it: a [hidden passage](../features/knowledge.md#hidden-text) no person showed to agents
gives no match, link, key or count, and the characters a match or key names count in that
text. Applying the change still derives links from the whole stored text, so the preview
may list fewer links than a write under the change adds. A range check in a preview reads
the highest number among the sampled items you can read. A dry run leaves a
[read receipt](../architecture/read-receipts.md) of each item it lists, as a read of the
item would. A writer of the namespace may preview a change, and a namespace administrator
applies it. A refused rule names its place, such as `profile.links[1].relation`. A change
that sends neither `extractors` nor `container` does not check the stored extractors
again, which passed when they were stored: it is refused only for a field rule that takes
an extractor's id, or for turning `person_edges` off while an extractor names people.

The dry run also counts the stored items the apply's backfill would examine and names
the profile classes whose digests change (`backfill`). A preview that changes no link,
extractor or key output answers no items, and so does a preview of a
[mirrored](../features/knowledge.md#who-reads-a-sources-copies) source, whose counts are
not shown.

## Apply, backfill and cancel

Apply writes the profile and records the change in the audit log. A profile equal to the
stored one writes nothing. An apply that changes the profile starts a backfill: a
background pass walks the source's stored items in address order and derives again,
from the stored text and with no upstream fetch, each one derived under the old profile.
An item whose key outputs change is written again through the sync's write path, with
its stored vectors reused. The rewrite keeps the item's title and text, so a fact that
cites the item is not listed under the worklist's `evidence_changed`; a definition taken
from it is, as `source_changed`, since that rule lists a definition whose document was
written after it, as after any other write of the same text. The answer names the
backfill (`derivation`, state `backfill`, at the new profile version), and the source's
list entry shows its progress: how many items it examined of how many, and the items it
gave up on by reason (`unprocessed`, such as `too_large` for an item that no longer fits
after a rewrite, or `checks_required` for one whose rewrite a required check suite
holds; once the backfill ends, the items the hourly repair of failed derives gives up on
are added). Items the sync writes meanwhile take the new profile at once, and the sync
turns of a Google Drive, Notion or recording source that is not
[mirrored](../features/knowledge.md#who-reads-a-sources-copies) also derive the
unchanged copies they compare. A build that applies a new profile class, or a new
version of an extractor Loom ships, starts the same walk as a catch-up.

A namespace administrator cancels a running backfill and resumes a cancelled one. A
cancel stops the backfill walk where it is; items the sync reads again still re-derive.
Until a resume or a new apply, a cancel also holds the hourly repair of failed derives
and any catch-up a new build would start. A resume continues from the item the walk
stopped at and tries again the items the backfill gave up on, and an apply after a
cancel starts a new backfill. `--derivation resume` restarts a cancelled backfill,
while `--resume` resumes a paused source.

A profile is written once every replica runs the link writers. Before that, an apply,
and an add that stores a profile, are refused with `rollout_incomplete` (503,
retryable); a dry run of an update or an add, which writes nothing, still answers. A
server that cannot read a row of the stored profile, which a later release wrote,
refuses both a dry run and an apply with `profile_unreadable` (409, naming the `row`):
change the profile from a server of that release.

## On the dashboard

Library → **Sources** → a source's details → **Content** holds **Link profile** for a
namespace administrator: the two switches, the **Field rules**, **Trust**,
**Extractors** and **Container** lists, and **Dry run** and **Apply**. **Add rule**
opens the list's template as JSON, and a row's menu edits or removes the rule; in
**Extractors** it also offers each rule Loom ships that the profile does not name, added
by its id. **Container** holds one rule, and removing it clears the key. **Content** also
lists the extractors the stored profile runs, with what each matched, linked and dropped
since its version first ran, and the items its scan read in part. **Dry run** sends only
the keys you changed, and its preview marks each match in its context with its outcome
and lists each item's **Keys**, with "+N more" past the 20 listed, and says how many
items the apply would re-derive; **Apply** is enabled once a dry run of exactly those
changes succeeded, and any edit asks for a new one.

While a backfill runs, the source's row in the list reads `Re-deriving 1,200 / 5,000`
when no sync progress is shown, and **Coverage** in its details shows the backfill's
state with the items it gave up on by reason. **Jobs**, for a namespace administrator,
has **Cancel** while a backfill runs and **Resume** once it is cancelled.

## With the server CLI

Read the stored profile, edit it, preview the change and apply it:

```bash
loom knowledge source inspect --namespace eng --name tickets --json | jq .profile > profile.json
# edit profile.json: keep the keys you change, or keep them all
loom knowledge source update --namespace eng --name tickets --profile-file profile.json
loom knowledge source update --namespace eng --name tickets --profile-file profile.json --apply
```

Without `--apply` the update is a dry run and prints the preview, with one
`key error_code:62 12-20` line for each key an item would get and, when the answer
counts any, a `backfill: 5,000 items` line for the stored items the apply would examine;
the apply prints `backfill: started for profile version 3` when it starts one. `--json`
prints the answer as JSON. The file is sent alone: an update that also changes items,
tags or another setting, or that gives `--dry-run`, `--apply` or `--json` without the
file, is refused before any call. `loom knowledge source add --profile-file` stores a
profile with a new source; a refused profile stores no source. When the source is stored
but its profile then fails to be (the rollout check reads closed again, the sources
lease is busy, or a write fails), the add answers the source without `profile`,
`degraded` names `profile_not_stored`, and the command exits 1 with the update that sets
it. `loom knowledge source list` notes one line per extractor a source runs:
`tickets: extractor default/closing_references@1: 40 matched, 38 linked, 2 dropped since
this version first ran`, with `, 3 items read in part` before `since` when its scan of
some items stopped short, and one line for a source whose backfill is under way or
cancelled: `tickets: derivation backfill v3, 1,200 / 5,000, unprocessed: too_large 2`.

Cancel a running backfill, and resume it later, as a namespace administrator:

```bash
loom knowledge source update --namespace eng --name tickets --derivation cancel
loom knowledge source update --namespace eng --name tickets --derivation resume
```

`--derivation` is given alone: with `--profile-file` or any other change it is refused
before any call. A server that does not know the field changes nothing, and the command
exits 1.

## Over HTTP

```bash
curl -fsS -X POST "$LOOM_BASE_URL/v1/knowledge.source.update" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "eng", "name": "tickets", "dry_run": true,
       "profile": {"links": [{"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"}]}}'
```

The answer holds `preview`. The same call without `dry_run` answers `profile` with the
stored version, its digest and whether it changed. A server that does not run profiles
yet writes nothing for either call: it refuses the dry run with 422 `UNKNOWN_ARGUMENT`,
naming `dry_run` and `profile` in `ignored_args`, and reads the apply as an update that
names no change, which it refuses (403 for a writer, 422 `BAD_CONFIG` for an
administrator). Such a server stores a source that `knowledge.source.add` registers
without its profile and names `profile` in `ignored_args`;
`loom knowledge source add --profile-file` then exits 1 with the command that sets the
profile after the upgrade.

## Recipes

Link issues to the changes that fixed them, and trust only the source's own field:

```json
{
  "links": [{ "id": "fixed_by", "field": "fixed_by", "relation": "fixed_by" }],
  "trust": [{ "id": "own_fields", "field": "fixed_by" }]
}
```

Link items to the people their `assignee` field names, as leads (`mentions` is a lead
relation):

```json
{
  "person_edges": true,
  "links": [{ "id": "assignee", "field": "assignee", "relation": "mentions", "to": "person" }]
}
```

Link tickets to the tickets their text names by key, strong when the source's own
rule found them:

```json
{
  "extractors": [
    {
      "id": "ticket_refs",
      "pattern": "\\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\\b",
      "address": {
        "template": "https://tracker.example.com/{project}/{number}",
        "context": "none"
      },
      "output": [{ "type": "link", "relation": "references" }]
    }
  ],
  "trust": [{ "id": "own_keys", "rule": "ticket_refs" }]
}
```

Stop writing links from a source, keeping its rules:

```json
{ "link_edges": false }
```

## Related

- [Links](../architecture/links.md#profiles-and-trust): how profiles are stored, derived
  and checked.
- [Knowledge documents](../features/knowledge.md#link-profiles).
