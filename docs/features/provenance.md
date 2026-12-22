---
seo:
  description: Where a document's or memory's text came from, who wrote it and how its writer knows it, and how copied text is kept from steering an agent.
---

# Provenance of copied text

Every document and memory says where its text came from (`source_class`), and a document also says who wrote it (`author_kind`). A writer may state how it knows what it wrote (`evidence_class`). Reads use these fields to rank text that bots and agents wrote below what people wrote. Prompts use them to treat text copied from outside Loom as data, never as directions. This page covers the fields, the `machine_authored` option, the authors a chat source leaves out, and how copied text reaches a model. How a memory's writer is recorded is in [history and provenance](memory/history-and-provenance.md).

## Fields

| Field            | On                                  | Values                                                                                | Set by                                                                                                                                                    |
| ---------------- | ----------------------------------- | ------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `source_class`   | documents, chunks, memories         | `asserted`, `extracted`, `observed`, `derived`, `imported`, `external`                | the server, from the operation and the token; a writer may only declare `derived`, `external` or `imported`                                               |
| `author_kind`    | documents, each chunk of a document | '' (unknown), `person`, `bot`, `agent`                                                | the server: a source states each item's (each turn's for a chat or meeting); a direct write takes `person` for a person's token and `agent` for any other |
| `evidence_class` | documents, memories                 | '' (not stated), `firsthand` (seen or done), `reported` (told by someone), `inferred` | the writer, on `knowledge.add`, `knowledge.upsert`, `knowledge.bulk_add`, `memory.set`, `memory.bulk_set` and `memory.update_by_id`                       |

A direct write's token is a person's when it is a sign-in, a personal token or a user token. A machine identity's token (an `sa:` subject) and any other token that stands for no person, such as a service account an agent runs under, write `agent` text. The token decides only for text its writer wrote: a write that declares its text `imported` or `external` (rows copied from elsewhere, a fetched page) stores '', whoever sends it. A writer may declare its own text machine-written with `author_kind: "bot"` or `"agent"` on a knowledge write, whatever its class. It cannot declare a person's: `person` is refused. A write that keeps a live document's text keeps its author kind. A write held as a draft ([Agent drafts](living-documents.md#agent-drafts)) keeps its writer's kind and class, and publishing it stores them, whoever publishes; a document drafted from code is `agent` text.

A knowledge write that keeps a live document's text keeps its evidence class unless it sends one, and `""` clears it; new text stores the class the write sends, else ''. `memory.update_by_id` keeps the row's evidence class unless it sends one. A `memory.set` or a `memory.bulk_set` entry states its own, so a new value that sends none stores '', and one that restates the live value without a class keeps the class that value holds.

A chat or meeting document holds turns by people and by bots, so each chunk carries the kind its turns share: `bot` for a chunk only bots wrote, or bots and agents together, `person` for one where a person speaks beside them, and the document's kind outside every turn.

`knowledge.search` hits carry `author_kind` (left out when ''). `knowledge.get` answers `source_class`, `author_kind` and `evidence_class`. `memory.get` answers `evidence_class`, left out when ''. Memory search hits do not carry it.

The dashboard shows them as one line above a document's text, such as "Imported · written by a bot · reported".

## Ranking text machines wrote

`knowledge.search` and `knowledge.get` take `machine_authored`:

| Value              | Search                                                                    | Get                                                                                                                                                                |
| ------------------ | ------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `demote` (default) | hits that bots or agents wrote follow the others, in their own rank order | the whole document                                                                                                                                                 |
| `include`          | every hit where it ranks                                                  | the whole document                                                                                                                                                 |
| `exclude`          | hits that bots or agents wrote are left out                               | a chat's or meeting's bot and agent turns are cut from `content`, and a document a machine wrote is served without its text; `machine_omitted` counts what was cut |

`knowledge.get` at a past time (`revision` or `known_as_of`) refuses `exclude` with 422 `PAST_TIME_UNSUPPORTED`: it serves the document whole. With `include_turns` it refuses `exclude` with 422 `VALIDATION_FAILED` (`reason: "include_turns_with_exclude"`): each turn's range counts the whole text, which the cut shortens. Read the turns with `demote` or `include`, where each turn names its `author_kind`. A page's `cut.next` keeps `exclude`, so every page is cut from the same text.

The order is applied before the page is cut, so a person's passage ranked below ten bot passages is on the first page. A search ordered by date (`order: "recent"`) keeps its order under `demote`; `exclude` still leaves the hits out, after the page is cut, so a page can hold fewer hits than `top_k`, or none, and still name the cursor of the next.

```bash
loom docs search 'refund policy' --namespace team --machine-authored exclude
```

## Authors a chat source leaves out

A chat source leaves the messages of the authors in its `exclude_authors` list out of the copies it writes. The list holds member and bot ids, and `answer_app` for an answer app's posts: messages whose metadata event type is `loom_answer`. An app that answers in a channel from Loom posts with that metadata (`metadata.event_type = "loom_answer"`) for the entry to match; an app that posts without it is left out by its bot id instead. Every source starts with `["answer_app"]`, so an answer the app posted is not read back as evidence. A thread the app started keeps the replies people wrote. A thread only the app wrote is not copied, and a copy stored before is removed with the cause `excluded_author`.

A namespace admin sets the list with `knowledge.source.update`, or under **Exclude authors** in the source's privacy dialog. It holds at most 100 entries of letters, digits and `_`, each at most 64 characters, and replaces the stored list. `[]` keeps every author, the posts marked `loom_answer` included. A person sets this field: agents cannot send it over MCP.

```bash
loom call knowledge.source.update namespace=team name=support exclude_authors=answer_app exclude_authors=B0BUILD01
loom call knowledge.source.update namespace=team name=support 'exclude_authors:=[]'
```

A changed list applies from the next sync pass. A copy already stored changes when its thread or day next changes. Only chat sources take the field; another kind refuses it with 422 `BAD_CONFIG`. A legal hold defers the removal of a thread the list emptied; once the hold is released the copy is removed, unless the list no longer names every author whose messages it left out, in which case the next pass writes the thread again.

## Copied text reaching a model

Text copied from outside Loom (`imported`: a synced or pushed document, or text imported into memory) or read live from an upstream (`external`: a live result, or a page an agent fetched and stored) was written by whoever could write there. Loom passes it to a model as data. This covers documents, their passages, memories, the other claims of a disputed definition and live results. A memory that `memory.copy_to` copied into another namespace is `imported` too, and is fenced the same way, since a read cannot tell it from an import. A synthesis prompt fences every memory under the memory fence instead ([prompt safety](../architecture/security.md#prompt-safety)).

- The MCP text block of a tool result fences the title, content, a memory's value and excerpt, a definition claim's body, a document's metadata, frontmatter properties and change note, the repository path its text owner names, the display names and emails of a meeting's or chat's participants, and the other text fields of each such item, and of the records nested in it, between `<<data FIELD NONCE>>` and `<</data NONCE>>` markers. The keys of a document's metadata and properties, and of a memory's value that is an object, are fenced too, since their writer chose them. Headings and anchors are not fenced, nor the notes and decisions Loom keeps about a document; over MCP, on `knowledge.get`, `knowledge.search` and `loom_search`, a note on a copied document, as every repository document Loom mirrors is, names its repository path by the `text_owner.repo_path` field rather than repeating it, and in `loom_search`'s text, which prints no `text_owner`, such a note is followed by that field, fenced. Over HTTP, which serves the path as it is, the note names the path. The notes and lines of `context.pack`, `knowledge.inspect` (`stale_history`), `knowledge.outline`, `knowledge.list`, `knowledge.covering` and `memory.for_file` name the path as the document's owner gives it; `context.pack` serves its passages unfenced. A fresh random nonce is drawn for each result, so the text cannot close its own fence. In `loom_search` each fenced hit stays on its own line, and its memory reader block fences each such memory's text. Another claim of a disputed definition carries its own `source_class`, and the item printed under the definition fences its body when that class is `imported` or `external`. The block leads with one sentence that says what the markers mean, and the MCP server's instructions carry the same sentence. `memory.search` with `render="reader"` fences the same text in `reader_block`, and when the block fences any text its `reader_instructions` carry the sentence that says what the markers mean, before the abstention rule that ends them; `loom_search` prints that sentence once, as its text's first line.
- `structuredContent` is fenced the same way for a client whose model reads it, on every schema profile: Claude Code hands its model that half alone, and Codex prints the whole result, where the text block is a pointer that keeps the sentence. A `loom_search` memory hit copied from outside Loom keeps its `source_class` there. For every other client it is left as it is, for the client to parse. A reply budget (`reply_chars`) counts the half as it is sent, so a fenced half fits the budget too, and over MCP `knowledge.get` plans a page of a copied document with its fences counted. A copied meeting whose fenced participants alone take more than the budget is refused over MCP, with the least budget that serves a page. The output schemas the `full` profile lists set no `maxLength` on a field the fence lengthens, so a client that checks the structure against them accepts the fenced text.
- A shaped search answer is fenced as a whole one is: a hit that `fields` projects keeps its `source_class`, and a hit list sent as a table (`format: "table"`) is fenced row by row, each row by its `source_class` cell or the one `constants` holds, with the text `constants` holds fenced when any row is. A reply budget counts a shaped half as it is sent: shaped, then fenced.
- The assistant fences the same items in every tool result it reads, with one random nonce per answer, and its instructions say what the markers mean. On a provider route that sends documents as citable search results, each document's blocks open and close with the fence markers, and its title and the rest of the result are fenced too.
- Markdown links such as `[text](https://example.com)` and chat links such as `<https://example.com|text>` inside fenced text are written as `text (https://example.com)`, so no link renders and its destination shows; a repository path (`text_owner.repo_path`) is fenced exactly as written, since it names the file a writer changes. The dashboard draws a document's text as plain text, so a link never becomes an anchor.

The tools the assistant may call are the same for every answer and fixed before any tool result exists. A call is refused when it names a tool outside that set, any address argument (`operation`, `spec`, `endpoint` or `url`, which no offered tool takes), an org or namespace other than the answer's own, or an input the tool's schema does not offer: the answer ends with 503 `ASSISTANT_UPSTREAM_FAILED`, reason `tool_outside_plan`, and nothing is sent for the call. Copied text cannot add a tool or point a call elsewhere.

## Before every server runs this release

The author kind and the evidence class are stored only once every live server runs the release that adds them. Until then writes store '', a chat source copies every author's messages, the default `answer_app` entry included, and an `exclude_authors` change answers 503 `OVERLOADED` with `reason: "rollout_incomplete"`. Retry once the upgrade completes ([rolling upgrades](../architecture/rolling-upgrades.md)).
