# Coding-session control

How the parts that let a person steer what a coding agent reads are built. Each section
names the modules that implement one part, the files and statements it reads and writes,
and how it fails. The user-facing behaviour is in the feature pages each section links.

## One instruction source

A repository keeps its rules in one file and `loom instructions sync` copies them into the
files other coding agents read
([one source for every client](../features/integrations/agent-instructions.md#one-source-for-every-client)).
Everything runs on the client: no op, no table and no setting.

**Rules.** `sdk/python/loom/instruction_sync.py` holds them as pure functions over text.
`render` reads the source without Loom's setup block and without a block generated from
another file. `parse_sync` takes a file's generated block: one header line, whole and
alone on its line, with one end marker after it, and no other `<!-- loom-sync:` text. A
configured client's target that holds that text otherwise is malformed; any other file
only quotes it. `placed` writes the block in place, or at the end when the setup block or
a lesson line follows it (`order_ok`), and `without_span` removes one as the plugins'
`withoutBlock` removes the setup block. `double_load` gives the reason a client reads the
source without a copy, and `target_drift` the drift of one copy; `targets` runs both for
every client. The header's hash is over the rendered words, so a re-wrap is no drift.

**Command.** `sdk/python/loom/cli_instructions.py` reads every file before it writes one:
the source, `.loom/instructions.toml` and each client's target, refused when it is a
symbolic link, leaves the root, is not UTF-8 or is over 1 MiB. A file it only reads, such
as `.gemini/settings.json` or the target of a client it does not write, is skipped when it
cannot be read. A refusal of any file writes nothing. A write goes through a temporary
file renamed over the target, with its mode kept, so a failure halfway leaves each file
old or new.

**Lint.** `loom code lint-instructions` reads the same files at the clone's head
(`server/code/app/index/instructions_lint.py::_sync_drift`, at most eight capped blob
reads) and reports each copy's drift with the rules' server copy,
`server/code/domain/index/instruction_sync.py`, which holds the SDK module's code byte for
byte because the server does not import the SDK. Where the config names no client it
renders no source, so only an orphaned block drifts. A generated block in an instruction
file that is no client's target is an orphan too; a file the lint reads only through
`--glob` holds no copy. A file over `code_ingest_max_file_bytes` is reported as not linted,
with no drift. Before it extracts references it empties the lines of an instruction file's
generated block (`blanked`), so a copy does not repeat the source's stale references.

**One format, three readers.** The plugins' setup (`lib/agent-instructions.mjs`) puts its
block above a generated block, so the copy stays below it: its `SYNC_LINE_RE` and
`generatedAt` take a block exactly where `parse_sync` does, and the setup block and lesson
marker patterns are the plugins' and the server's. `tests/unit/test_instruction_sync_parity.py`
fails when the server copy, a shared pattern or a removal differs.

**Limits.** A copy holds the source's lesson lines, so one lesson marker can sit in two
files of a commit; `memory.instructions_sync` records the marker at the first of those
paths in path order (`server/memory/app/instructions.py::_apply_markers`). A `CLAUDE.md`
above the repository is not read, so every machine gets the same result.
