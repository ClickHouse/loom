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
source without a copy, among them an import (`imports`: `@path` at the start of a line or
after a space, outside code and outside the file's own copy, whose import of a source that
names itself would remove the copy that holds it), and `target_drift` the drift of one
copy; `targets` runs both for every client. The header's hash (`digest`) is over the
rendered words, so a re-wrap is no drift, and over each line of a fenced code block, where
whitespace carries meaning, without trailing blanks, the indent the block's lines share
and the blank lines that end a fence left open, so a copy's blank line before its end
marker is not hashed.

**Command.** `sdk/python/loom/cli_instructions.py` reads every file before it writes one:
the source, `.loom/instructions.toml` and each client's target, refused when it is a
symbolic link, leaves the root, is not UTF-8 or is over 1 MiB. The target of a client it
does not write is skipped when it cannot be read. The files that decide a double load and
are never written, `.claude/CLAUDE.md` and `.gemini/settings.json` (`DECIDING`), are read
as their clients read them: through a symbolic link to a file inside the root
(`link_target`), and with U+FFFD for a byte that is not UTF-8. One that cannot be read
(a link that leaves the root, a second link, a linked folder, a file over 1 MiB) counts as
holding text (`UNREAD`), so the copy is written: a copy too many repeats the rules, a copy
too few loses them. A source in a `.git` folder is refused: a clone's config can hold
credentials. So is a source with a colon, which names a drive outside the root on Windows.
A refusal of any file writes nothing. A write goes through a temporary file renamed over
the target, with its mode kept, so a failure halfway leaves each file old or new. The
temporary file has a random name and is created only where nothing is (`O_EXCL`), so a
link committed under its name is refused, never followed.

**Lint.** `loom code lint-instructions` reads the same files at the clone's head
(`server/code/app/index/instructions_lint.py::_sync_drift`: the config, the source, the four
targets, and the two files that decide a double load through at most one link each, as
capped blob reads that skip a file the lint read already) and reports each copy's drift
with the rules' server copy, `server/code/domain/index/instruction_sync.py`, which holds
the SDK module's code byte for byte because the server does not import the SDK. A
symbolic link in the tree (`gitrepo.ls_tree_modes`) is no file to it, as to the command: a
file that decides a double load is read through a link whose blob names a regular file,
and the command refuses a link where it reads a file whole. The config, the source or a
configured target that is a link or lies in a linked folder is drift `link` on that file,
with the command's line (`link_refused`), and no other drift is reported. Where the config names
no client it renders no source, so only an orphaned block drifts. A generated block in an
instruction file that is no client's target is an orphan too, which the command does not
look for; a file the lint reads only through `--glob` holds no copy. A file over `code_ingest_max_file_bytes` is
reported as not linted, with no drift. Before it extracts references it empties the lines
of a generated block whose source the run lints (`blanked`), so a copy does not repeat the
source's stale references.

**One format, four readers.** The plugins' setup (`lib/agent-instructions.mjs`) puts its
block above a generated block, so the copy stays below it: its `SYNC_LINE_RE` and
`generatedAt` take a block exactly where `parse_sync` does, and the setup block and lesson
marker patterns are the plugins' and the server's. `memory.instructions_plan`
(`server/memory/domain/instruction_lines.py`) reads a generated block's lines as stated
rules, but for its code fences and comment blocks, and edits none of them. Its learned
section ends at the header, and a new one goes above the copy wherever the copy sits, so a
rule it adds stays above the copy. `tests/unit/test_instruction_sync_parity.py` fails
when the server copy, a shared pattern, a removal or the plan's block markers differ.

**Limits.** A copy holds the source's lesson lines, so one lesson marker can sit in two
files of a commit; `memory.instructions_sync` records the marker at the first of those
paths in path order (`server/memory/app/instructions.py::_apply_markers`). A plan for the
target that holds a copy lists a copied line whose memory changed with `applied` false:
the change reaches the copy through the source's own plan and the next sync. A `CLAUDE.md`
above the repository is not read, so every machine gets the same result. An edit of the
source's prose that changes only whitespace leaves the copies current until an edit that
changes a word.

**Source entry points.**

- `sdk/python/loom/instruction_sync.py`: `render`, `parse_sync`, `placed`, `digest`,
  `double_load`, `target_drift`, `targets`, `parse_config` and `config_text`.
- `sdk/python/loom/cli_instructions.py`: `run`, `plan_files`, `read_target` and
  `write_atomic`.
- `server/code/domain/index/instruction_sync.py`, the server copy, and
  `server/code/app/index/instructions_lint.py` (`lint_repo`, `_sync_drift`).

**Invariants.**

- Text outside the generated block keeps its bytes, line endings and byte order mark.
- A run writes nothing when it refuses: every file is read and every plan is built
  before the first write.
- The command writes only the four targets and `.loom/instructions.toml`, never through a
  symbolic link or outside the root.
- The SDK module and the server copy hold the same code, and the command and the lint
  take a target's block, skip reasons and drift from the same `targets`.
