# Write links from a source's metadata

A source's link profile says which of its items' metadata fields name other items,
people or entities, whether the URLs in their text are links, and which of those links
are strong. Each item's links are derived from its stored copy, so agents can follow an
issue to the change that fixed it, or a page to the pages it cites, without reading the
text again. This guide edits a profile on the dashboard, the server CLI and
HTTP, previews each change before it is written and applies it.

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

## Trust

A link is strong when a trust entry matches its origin or, for a field rule's link, when
its relation's authority class in the registry is `strong`, and a lead otherwise: a link
worth following that no trusted origin or strong relation stated. An entry sets at least
one of:

| Field       | Matches                                                          |
| ----------- | ---------------------------------------------------------------- |
| `rule`      | The field rule's id, or `text` for a URL link                    |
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
what the registry refuses and what is dropped. A writer
of the namespace may preview a change, and a namespace administrator applies it. A
refused rule names its place, such as `profile.links[1].relation`.

Apply writes the profile and records the change in the audit log. A profile equal to the
stored one writes nothing. Items take the change when they are derived again: at their
next write, and, for a Google Drive, Notion or recording source that is not
[mirrored](../features/knowledge.md#who-reads-a-sources-copies), at the sync turns that
compare its stored copies, which derive unchanged copies again from their stored text, up
to 2,000 a turn. An unchanged item of any other source, such as a Slack or a mirrored
source, keeps its links until it is written again.

A profile is written once every replica runs the link writers. Before that, an apply,
and an add that stores a profile, are refused with `rollout_incomplete` (503,
retryable); a dry run of an update or an add, which writes nothing, still answers. A
server that cannot read a row of the stored profile, which a later release wrote,
refuses both a dry run and an apply with `profile_unreadable` (409, naming the `row`):
change the profile from a server of that release.

## On the dashboard

Library → **Sources** → a source's details → **Content** holds **Link profile** for a
namespace administrator: the two switches, the **Field rules** and **Trust** lists, and
**Dry run** and **Apply**. **Add rule** opens the list's template as JSON, and a row's
menu edits or removes the rule. **Dry run** sends only the keys you changed; **Apply**
is enabled once a dry run of exactly those changes succeeded, and any edit asks for a new
one.

## With the server CLI

Read the stored profile, edit it, preview the change and apply it:

```bash
loom knowledge source inspect --namespace eng --name tickets --json | jq .profile > profile.json
# edit profile.json: keep the keys you change, or keep them all
loom knowledge source update --namespace eng --name tickets --profile-file profile.json
loom knowledge source update --namespace eng --name tickets --profile-file profile.json --apply
```

Without `--apply` the update is a dry run and prints the preview. `--json` prints the
answer as JSON. The file is sent alone: an update that also changes items, tags or
another setting, or that gives `--dry-run`, `--apply` or `--json` without the file, is
refused before any call. `loom knowledge source add --profile-file` stores a profile
with a new source; a refused profile stores no source. When the source is stored but its
profile then fails to be (the rollout check reads closed again, the sources lease is
busy, or a write fails), the add answers the source without `profile`, `degraded` names
`profile_not_stored`, and the command exits 1 with the update that sets it.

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

Stop writing links from a source, keeping its rules:

```json
{ "link_edges": false }
```

## Related

- [Links](../architecture/links.md#profiles-and-trust): how profiles are stored, derived
  and checked.
- [Knowledge documents](../features/knowledge.md#link-profiles).
