# Coding-session control

The coding-agent plugins (`integrations/claude-code-plugin/`, and the Codex plugin that
runs the same scripts) let the person steer what one session gives Loom. Everything here
runs on the client: the server sees only what a hook sends, and no op or tool changes a
session's controls.

## Off the record

A person types `loom: off-record` as the first line of a prompt, and the rest of the
session is kept out of Loom until `loom: on-record`. `loom: no-recall` answers one prompt
without recall. The user-facing behaviour is in
[the Claude Code plugin page](../features/integrations/claude-code.md#off-the-record);
this section is how the plugin holds it.

### The session record

Each session has one record, `~/.loom/state/sessions/<first 12 hex of sha1(lowercased
session id)>.json`, written by `lib/durable-state.mjs`: a private temporary file renamed
over the record, so no reader sees half of one. It holds:

- `off` and `ever_off`, and `spans`: the off ranges `[start_ms, end_ms | null)`, at most
  50 (the two oldest merge, so the off range only widens);
- `closes`: for each span an `on-record` ended, the hash of the text typed after the
  switch, so that text, stamped by the host a moment before the end, is still sent;
- `inherited_before_ms`: history before this time was copied from another session and is
  never sent;
- `lineage` and `parent`: the session it continues;
- `no_recall`: the prompt a pending `loom: no-recall` covers;
- `durable_fail`, `carried` and `client`.

A record that cannot be read (no permission, a symlink, a hard link, torn JSON, a wrong
shape) reads as off and is never written. A record whose session never went off is
removed after 90 days untouched; one that ever went off is kept, so a later import of the
session's notes can skip what its spans cover.

When the record cannot be written, the switch writes an offhold file,
`$TMPDIR/loom-offhold-<12 hex>.json`, whole through a temporary file and a rename. While it
exists the session reads off, whatever the record says, and its spans are merged in; one
whose spans cannot be read holds the whole session off. It lasts as long as the temp
directory, which the confirmation says. The stale-state sweep leaves it for 24 hours,
then removes it once the transcript it names is gone, and always after 90 days.

### Applying a switch

`lib/session-switches.mjs` parses the first line of a prompt (`parseSwitch`): the
switch words in any case and spacing, then any punctuation and the prompt's text
(`loom: off the record, fix it`), the skill form `/…:loom-switch <word>` or
`$loom-switch <word>`, and a near miss (`loom: offrecrd`, a one-edit typo of `off` or
`help`), which is refused rather than passed to the model as text. A one-word form
(`off`, `on`, `help`) with text after it on its line is refused too, since the line may
be ordinary text. A `loom:` line that names no switch passes through. Claude Code's
launcher (`hooks/loom-record.mjs`) and the Codex and generic prompt hook
(`hooks/loom-session-switch.mjs`) call `applyPromptSwitch`, which writes the record and
returns one line for the person and one for the agent.

Codex runs its prompt hooks side by side, so a hook beside the switch writer may read the
record first. Every hook therefore reads the session through `offView`, which reads an
`off-record` prompt as off before its writer ran and any other prompt as stored: no hook
sends what an `off-record` prompt typed, and none treats an `on-record` as done before it
was written.

### What an off session sends

The one transport, `requestJson` in `lib/loom-client.mjs`, asks the send gate
(`lib/off-record-gate.mjs`) first. A hook arms the gate when it reads its payload: a job
the launcher stamped `loom_off_record`, or a session that reads off. The gate sets
`LOOM_GATE_OFF=1`, which the detached copies and flushers it starts inherit. While armed,
only the run ledger's mark leaves: a `run.begin` with goal `(off the record)`, an empty
`user_request` and `metadata.off_record`, and a `run.complete` with an empty
`final_response` and no recalled keys. Every other request answers as one that got no
response.

The hooks also return early while off, so the gate is a second wall, not the only one.
Claude Code's launcher runs only `OFF_RECORDERS` (the ledger at a prompt and at the
session's end) and only the waited scripts that send nothing (`local`). A PreToolUse hook
on the Loom MCP tools (`hooks/loom-tool-hold.mjs`, wired by both plugins: Codex runs it
for an MCP tool and honours its deny) denies the agent's own calls, and
`bin/loom-brief.mjs` refuses with exit code 3. Codex runs that hook only once the person
trusts it and the generic wiring has none, so under both every prompt of an off session
also tells the agent not to call the tools.

### What is never sent later

Every send of a session's turns, also in a session that never went off, passes the
filters `keptTurns` (journal and parsed turns) and `keptObjs` (raw transcript rows). They
drop a turn timed inside a span or before `inherited_before_ms`, a turn after an
`off-record` line that no span accounts for up to the next `on-record` line, every switch
line and skill echo, and a compaction summary written after the session first went off. A
line a span accounts for (one that covers it, or starts within two minutes after it) is off
as far as that span reaches: a bare `on-record` that ended it may leave no row. A turn
with no time is dropped from a session that ever went off or holds copied history. A
switch line found in sent turns that no span accounts for (a prompt hook that did not run,
such as an untrusted Codex hook) becomes a span of the record (`noteLineSpans`). A session
brief condenses its whole window, so it skips a window that touches a span, and one whose
unaccounted line could not be kept as a span holds its cursor until it can.

### Lineage at session start

`startSession` in `lib/session-lineage.mjs` resolves the record before the start hook
sends anything, by the first rule that matches:

1. a readable record stands (a resume, also after a reboot cleared the temp directory);
2. an unreadable one is off and never written;
3. a fork of a session with a readable record takes its lineage, its spans (open ends
   closed at the fork) and its copied-history bound, and is off from the fork when that
   session is;
4. a fork of an unknown session never sends its copied history;
5. a `/clear` of a session that is off stays off;
6. otherwise a fresh record.

A fork names its parent in its transcript's first rows (Claude Code's `sessionId`,
Codex's `session_meta`). A `/clear` names no parent: the start hook reads the session the
same client process ran before from the MCP project context file
(`$TMPDIR/loom-mcp-project-<12 hex>.json`), which every start publishes for any client,
before it publishes the new session there. A new record that must hold spans or a
copied-history bound but cannot be written holds the whole session off through an
offhold file; when that fails too, the start says the session reads on.

An off session's start sends no request: it does the local setup (the plugin options, the
pytest result file, the command-convention state), prints the agent's line and the
person's notice and exits.

### Codex hook trust

Codex runs a plugin hook only once the person trusts it: an untrusted prompt hook never
applies a switch, and an untrusted tool hold lets the agent call Loom tools while off.
Each Codex hook touches a marker per script and event under `~/.loom/state/hooks/`;
`loom-status` compares the markers of the scripts one event starts together and warns
about one that has not run since its neighbours did. The tool hold runs only before a
Loom tool call, so a PostToolUse hook that sees one marks it, and `loom-status` warns when
the hold has not run since.
