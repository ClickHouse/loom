# Import chat history

`loom ingest-transcript` copies an account export or a local session file onto the
conversation plane, one thread per conversation, so a later search can read those turns.

An export or a session file stays on disk until you import it. The import writes nothing
while the namespace has conversation logging off. Turn logging on first, import, then
read the thread back.

The examples use the stock single-user namespace `local` in org `dev`. A writer token
can import. Turning logging on takes an admin token.
[Tokens and grants](tokens-and-grants.md) covers both.

## Turn recording on

Conversation logging is off by default, and a namespace with no row is not recorded.
`conversation.import` and `conversation.append` share that check: both accept the call
and store nothing.

```console
$ loom call conversation.set_logging org=dev namespace=local enabled=true
{
  "namespace": "local",
  "enabled": true
}
```

While the switch is off, an append answers `stored: false` and `reason: "logging_disabled"`.
The dashboard's Conversations page has the same switch. See
[recording is the owner's choice](../features/conversations-and-sessions.md#recording-is-the-owners-choice).

## An account export

A `.zip` is a Claude or ChatGPT account export. Listing and a dry run read the archive
on the client and do not need logging to be on.

```console
$ loom ingest-transcript --file export.zip --list
Detected claude export: 2 conversation(s)
    1. 2026-06-01     2 msg(s)  Cache decision
    2. 2026-05-01     1 msg(s)  Deploy notes
$ loom ingest-transcript --file export.zip --namespace local --title Cache --dry-run
would ingest 2 turns across 1 claude conversation(s)
  conv-cache (2 turns): Cache decision
```

`--title`, `--since`, `--until` and `--select` apply to a zip only. `--select` takes a
listed index or a conversation id. `--list` does not need a token.

```console
$ loom ingest-transcript --file export.zip --namespace local --title Cache
✓ ingested 2 turns across 1 claude conversation(s) on local (0 skipped)
```

Each selected conversation is its own thread. The thread id is the export's conversation
id (`conv-cache` above) unless you pass `--thread-id`, and `--thread-id` applies only
when one conversation is selected. The turn keeps the timestamp from the export, and
its metadata carries `source_class` `imported`. A second run of the same archive writes
nothing new:

```console
$ loom ingest-transcript --file export.zip --namespace local --title Cache
✓ ingested 0 turns across 1 claude conversation(s) on local (2 skipped)
```

## Sessions the coding agent already stored

`--discover` lists Claude Code and Codex session files and writes nothing. With no
sessions it prints `No Claude Code or Codex sessions found.` When it finds some, each
line is the project path, the client, the session count, the date span and the size.
`--project` matches that path or its last path component, and it can be repeated.
`--newest N` keeps the N newest matches. `--retention-days N` keeps sessions whose last
turn is within N days, and it requires `--project`; `0` uses the namespace retention
setting, or no limit when that setting is unset. The tighter of the two windows wins
when both are set.

`--project` checks the logging switch before it writes. With logging off it prints
`recording is disabled for namespace local; skipping import` and exits 0. With logging
on, the thread id is the session id from the file, not a path hash. The turn
metadata records `source_class` `imported` and the client name. A second run
adds no turns:

```console
$ loom ingest-transcript --project my-app --namespace local
importing 1 session(s) into local (0 past retention)
✓ imported 1 session(s) (2 new turns) into local
$ loom ingest-transcript --project my-app --namespace local
importing 1 session(s) into local (0 past retention)
✓ imported 0 session(s) (0 new turns) into local
```

`--thread-id` cannot be combined with `--project`. `--file` and `--project` cannot be
combined either.

## One file

A `.md` file is alternating `# user` and `# assistant` sections (also `# system` and
`# tool`). A `.json` file is an array of `{role, content}`. A `.jsonl` file is a Claude
Code or Codex session. `--dry-run` counts turns and names the thread. Without
`--thread-id` the thread id is `ingest-` plus the first 16 hex characters of a hash
of the resolved file path, so moving the file starts a new thread.

```console
$ loom ingest-transcript --file notes.md --namespace local --dry-run
would ingest 2 turns into thread ingest-6b36fd0e6c333f63
  [0] 44 bytes
  [1] 72 bytes
$ loom ingest-transcript --file notes.md --namespace local --thread-id notes-demo
✓ ingested 2 turns into thread notes-demo on local
$ loom ingest-transcript --file notes.md --namespace local --thread-id notes-demo
✓ ingested 0 turns into thread notes-demo on local
```

The CLI writes as `--agent` (default `ingest-cli`). A `.jsonl` file records
`source_class` `imported` on the turn metadata. A markdown file and a JSON array do not.

## Check the import

`conversation.threads` lists recent threads. Its `window_days` defaults to 30 and cannot
exceed 365. An export whose turns are older than that window is stored and still absent
from the default list. The older export in the listing above showed up only after
`window_days` was widened. The file imported in the same run was already in the
default list, because its turns were stamped at import time.

```console
$ loom call conversation.threads org=dev namespace=local agent='*' window_days=365
```

The thread you imported is in `threads`, with `agent` `ingest-cli` unless you passed
another `--agent`. Read it back with `conversation.get` (`include_messages` true) or
`conversation.list`. Search it with `conversation.search`, or from a coding agent with
`loom_search`, whose conversations section is that search. A hit carries `ref`,
`thread_id`, `msg_id`, `said`, `content_excerpt`, `ts` and `title`, and `namespace` when it
is not the one searched. Pass `agent` `*` when the turns were written as `ingest-cli` and
the caller is another agent.

Ranking and the excerpt length are in
[searching past sessions](../features/conversations-and-sessions.md#searching-past-sessions).
`conversation.get` is not on the default MCP tool list; call it by name through `loom_op`
(`{"op": "conversation.get", "arguments": {...}}`). See
[`conversation.get`](../reference/operations/conversation.md#conversationget).

## Limits

- **Logging off stores nothing.** A zip import stops and prints
  `recording is disabled on <namespace>; stopped after 0 turn(s)`. A `--project` import
  prints `recording is disabled for namespace <namespace>; skipping import`. Both exit 0.
  A single file does not check `stored`. With logging off it still prints
  `✓ ingested N turns`, and `conversation.threads` stays empty. Turn logging on and run
  the same command again: the turns were never stored, so the second run writes them.
- **A zip turn is redacted and cut on the client** before the request. The client
  redacts private keys, tokens, secret assignments, and the caller's own token, then
  cuts the text to
  [`LOOM_TRANSCRIPT_EXPORT_MAX_CONTENT_CHARS`](../reference/configuration.md#transcript-export-import)
  (8000). A `.jsonl` file and a `--project` import run the same redaction and are not
  cut to that cap. A markdown file and a JSON array are sent as parsed: no redaction
  and no cap.
- **The default thread list is 30 days.** Widen `window_days` to see an older export.
  `conversation.get` and `conversation.search` still find those turns.
- **Conversation retention drops a turn that is already too old.** The default is no
  limit: [`LOOM_RETENTION_CONVERSATIONS_DAYS`](../reference/configuration.md#retention)
  is 0, and a namespace `retention_days` of 0 inherits it. When either is positive, a
  turn whose timestamp is older than that many days is not stored. A zip import uses
  `conversation.import`, which answers `stored: false`, `reason: "deleted"`, and counts
  that turn in its skipped number. A `--project` import drops those sessions first and
  prints how many were past retention.
- **A repeated import skips turns it already stored.** It does not refresh a turn whose
  text you edited in the file. Delete the session first
  ([`conversation.delete`](../reference/operations/conversation.md#conversationdelete),
  as the writer who imported it or an admin) if you need to load a corrected copy.
- **Imported turns are transcripts, not facts.** A fact extracted from them is a
  separate write. See [extraction](../features/memory/extraction.md).

## Related

- [Conversations and sessions](../features/conversations-and-sessions.md)
- [Search your past sessions](../features/integrations/claude-code.md#search-your-past-sessions)
  in the coding-agent plugins
- [CLI reference](../reference/cli.md) for the `ingest-transcript` command
