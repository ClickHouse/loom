# Loom Lite

[ClickHouse Loom](https://github.com/ClickHouse/loom) for one user on this machine:
long-term memory, document search and a code index for AI agents, with the dashboard,
the HTTP API and the MCP endpoint. It runs on an embedded ClickHouse engine (chDB): no
Docker, no database to run, and no API key needed to start.

> **This is not an officially supported ClickHouse product.** [Details](https://github.com/ClickHouse/loom/blob/main/README.md#support)

## Run it

Both the Python and npm commands install the embedded engine (`chdb-core`)
automatically. Loom publishes both packages once the required engine release
is on PyPI.

With Node.js 22.15 or later in the 22 series, or 23.11 or later, run

```bash
npx @clickhouse/loom-lite
```

The first run uses the system `tar` to unpack uv and installs Python 3.13 and
the matching Lite package under `~/.loom/runtimes`. Each release has its own
executable. Later runs reuse it.

With uv, run

```bash
uvx --python 3.13 clickhouse-loom-lite
```

With pipx, install it once and run it whenever you need it.

```bash
pipx install --python 3.13 clickhouse-loom-lite
clickhouse-loom-lite
```

It runs on Python 3.12 or 3.13, which `--python` names whatever Python the machine
runs by default. Lite needs a machine with at least 4 GiB of memory. Loom answers on
`http://127.0.0.1:7777`: the dashboard at `/`, the API at `/v1/<op>` and MCP at `/mcp`.
Its data stays in `~/.loom/lite` (or `LOOM_CHDB_PATH`); to back it up, stop Lite and
copy the directory and the settings it starts with
([backup and recovery](https://github.com/ClickHouse/loom/blob/main/docs/operations/backup-and-recovery.md#loom-lite)).
`--path` names another directory, `--port` another port, and `--open` opens the
dashboard once Loom is up. A second start on the same directory prints the running
one's URL; a port where another Loom answers is refused.

Connect Claude Code:

```bash
claude mcp add --transport http loom http://127.0.0.1:7777/mcp -s user
```

## Start at login

For a solo coding agent that needs Loom across sessions, install the user service
on Windows x86_64, macOS or Linux with `systemd --user`. Stop any foreground Lite
on the same directory first. Run the commands as your own user. On Windows,
use a normal PowerShell window.

```bash
npx @clickhouse/loom-lite service install
npx @clickhouse/loom-lite service status
npx @clickhouse/loom-lite service logs --follow
```

To upgrade the service, run `npx @clickhouse/loom-lite@latest service install`
with the same path and port. With a persistent Python installation such as
pipx, use the same commands with `clickhouse-loom-lite`.

```bash
clickhouse-loom-lite service install
clickhouse-loom-lite service status
clickhouse-loom-lite service logs --follow
```

Install waits for readiness and prints the loopback URL and where to find the logs.
Use `service install --path DIR --port PORT` to change the directory or port.
Save settings and keys in `loom.env` in that directory and run
`service restart` to read them. The service definition does not copy your shell
environment.

Use `service stop` and `service start` for a temporary stop.
`service uninstall` stops the service and removes its login entry. Your data,
settings and key stay in place. Prefix each command with
`npx @clickhouse/loom-lite` or `clickhouse-loom-lite`, as above.

On Windows, install starts Lite immediately and adds a shortcut to your
Startup folder. It runs without a console at sign-in and writes to
`logs/lite.log` in the data directory. Keep the Python environment that you
used to install the service. Run `service install` again after switching
environments. To run Lite in a terminal, omit `service` altogether.

## Models

Loom Lite embeds on the CPU with a local model, `bge-small-en-v1.5` (384 dimensions),
downloaded once into `~/.loom/models`. Memory extraction and reranking use an LLM: set
`OPENAI_API_KEY` or `ANTHROPIC_API_KEY` before you start, run a local model through an
OpenAI-compatible server with `LOOM_LLM_PROVIDER=local`, or save a key under Settings →
Models & keys in the dashboard. Without one, Loom stores and searches what agents
write; extracting memories from conversations needs the LLM, and `/v1/health` lists
the missing key as a problem until one is set.

Everything is a setting, from the environment, `loom.env` in the data directory
(`~/.loom/lite/loom.env`) or the dashboard; Ask AI's provider, model and local model
server change while it runs, under Admin → Settings. To change
the embedder, choose it under Settings → Models & keys: `local:bge-base` (768
dimensions) or `local:minilm` on your machine, or a hosted model such as
`text-embedding-3-large` with its key. Loom rebuilds the stored vectors, and requests
wait until the rebuild finishes. `LOOM_EMBEDDING_MODEL` chooses the embedder of a new
data directory, and `LOOM_LLM_MODEL` the LLM.

Ask AI, the dashboard's chat, runs `qwen3:8b` on [Ollama](https://ollama.com) on your
machine, free: install Ollama and run `ollama pull qwen3:8b` (a 5.2 GB download, about
9.5 GB of memory while it answers). `LOOM_ASSISTANT_PROVIDER` and `LOOM_ASSISTANT_MODEL`
choose another model, hosted or local.

To run extraction and Loom's other model jobs on Ollama too, with no key, start Lite
with `--local-llm ollama`: it writes the local-LLM preset, the one `install.sh` writes
for the Docker stack, into `loom.env`, and names the model to pull.
`LOOM_LOCAL_MODELS=ollama` writes it too, but only on the first start of a new data
directory with no LLM key, provider or model set, so a start that repeats it keeps your
edits. Lite edits only that directory's `loom.env`: with `LOOM_ENV_FILE` naming another
file or empty, the option, and the variable where it would write, print the lines to set
in that file or in Lite's environment instead and stop the start (exit 2). On a
directory Lite has served, which can hold a key saved under Models & keys, the variable
writes nothing, and with no local LLM chosen it prints a line naming
`--local-llm ollama`, or naming `LOOM_ENV_FILE` when that names another file or is
empty. The first start of a new data directory, run from a terminal,
asks when Ollama is running, no LLM is set and Lite reads that directory's `loom.env`
(`LOOM_ENV_FILE` unset or naming it); a start from the SDK, the user service or
the background of a shell never asks, nor does `--local-llm off`.
Run Ollama with `OLLAMA_CONTEXT_LENGTH=32768`, since extraction prompts are longer than
its default window. Ask AI keeps `qwen3:8b`, so Ollama loads both models, about 18 GB
of memory at that window; `LOOM_LLM_MODEL=qwen3:8b` in `loom.env` runs one model for
both. With the user service running, run the command once with `--local-llm ollama`
and with `--path` set to the `Data:` directory that `service status` prints, then
`service restart`; with the service stopped, that command starts Lite in the foreground.
[Models and keys](https://github.com/ClickHouse/loom/blob/main/docs/getting-started/models-and-keys.md#on-loom-lite)
says when Lite writes the preset and how its lines differ from the installer's.

## Platforms

macOS 14 or later on Apple silicon, and Linux on x86_64 or arm64 with glibc 2.28 or
later and Landlock (which the document extractor's sandbox needs), with Python 3.12 or
3.13. Scanned pages are read once Tesseract is installed
(`apt install libtesseract5 tesseract-ocr-eng`, or `brew install tesseract`).

On Windows x86_64 use Python 3.12.4 or later in the 3.12 or 3.13 series. Keep the
store in a private local directory. Document extraction requires AppContainer. Use
WSL 2 for repository indexing, instance transfers and OCR.

[Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/architecture/loom-lite.md)
covers its settings, the document extractor, sign-in and telemetry.
