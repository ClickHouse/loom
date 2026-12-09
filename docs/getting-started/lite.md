---
seo:
  description: Run Loom for one user on your machine with one command, on embedded chDB, with no Docker and no database to run.
---

# Loom Lite

Loom Lite is Loom for one person on one machine: long-term memory shared by every
coding-agent session, document search, a code index of your repositories, the dashboard,
the HTTP API and the MCP endpoint. It runs the ClickHouse engine inside its own process
(chDB), so there is no Docker and no database to run, and it starts without an API key.
A team runs the [full server](quickstart.md).

## Install and run

```bash
uvx --python 3.13 clickhouse-loom-lite
```

or install it once, then run it when you need it:

```bash
pipx install --python 3.13 clickhouse-loom-lite
clickhouse-loom-lite
```

Loom Lite runs on Python 3.12 or 3.13, and `--python` names one whatever Python the
machine runs by default: uv downloads it when the machine has none, and pipx needs it
installed (or `--fetch-missing-python`). A
server install runs the same as `loom lite`; a Lite install puts `clickhouse-loom-lite`
on your PATH, not the rest of the `loom` command. Loom answers on
`http://127.0.0.1:7777`:

| Address                         | What                                     |
| ------------------------------- | ---------------------------------------- |
| `http://127.0.0.1:7777/`        | the dashboard                            |
| `http://127.0.0.1:7777/v1/<op>` | the HTTP API (`POST`, JSON)              |
| `http://127.0.0.1:7777/mcp`     | MCP, for coding agents and other clients |

The first start downloads the local embedding model (about 65 MB, once) and applies
the schema, which takes a minute or two; later starts take seconds. It prints how to
connect once the server is ready, with any error `/v1/health` reports, and Ctrl-C stops
it.

| Flag     | Default                               | What                                          |
| -------- | ------------------------------------- | --------------------------------------------- |
| `--path` | `LOOM_CHDB_PATH`, else `~/.loom/lite` | the data directory                            |
| `--port` | `7777`                                | the loopback port                             |
| `--open` | off                                   | open the dashboard in a browser once it is up |

A second start on the same directory prints the running one's URL and starts nothing; while
the first is still starting, it waits for it. A port where another Loom answers, one that
does not serve this directory, is refused: pass `--port`.

## Connect a coding agent

```bash
claude mcp add --transport http loom http://127.0.0.1:7777/mcp -s user
```

Other clients take the same MCP URL ([connect a coding agent](connect-a-coding-agent.md)).

## Use it from an application

An application on the same machine gets Loom Lite's URL from the Python SDK, which
starts it when it is not running (from the installed `clickhouse-loom-lite`, else through
`uvx` on Python 3.12 or 3.13):

```python
from loom import Agent, lite

async with Agent(namespace="my-app", base_url=lite.start()) as agent:
    await agent.memory.set("deploy_window", "Tuesday and Thursday only.")
```

`lite.start()` serves the environment's `LOOM_CHDB_PATH`, else `~/.loom/lite`, and
`lite.start(path)` names another directory; Loom Lite reads that directory's
[settings file](#settings), not your application's `.env`. Keep the directory out of a
project's working tree: it holds `loom.key`, which a `git add .` would commit. Loom Lite
runs as its own program, so its dependencies never meet your application's, and it keeps
running after the application exits: the next `lite.start` on that directory finds it. Any other client reaches it over HTTP or MCP as it would a server.
The dashboard's namespace picker lists a namespace once it is registered
(`namespace.register`, or **Create namespace** in the picker); one an application only
writes to is not listed.

## Models

Loom Lite embeds on the CPU with `bge-small-en-v1.5` (384 dimensions), into
`~/.loom/models`, with no key and no network after the first download. The LLM that
extracts memories from conversations, reranks and writes summaries needs a provider:

- set `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` before you start it, and Loom selects that
  provider;
- run a model on your machine with `LOOM_LLM_PROVIDER=local` and an OpenAI-compatible
  server at `LOOM_LOCAL_LLM_BASE_URL` ([a model server on your
  machine](models-and-keys.md#a-model-server-on-your-machine-no-api-key));
- or put the key in `loom.env` in the data directory ([Settings](#settings)) and start
  Lite again. **Settings → Models & keys** in the dashboard saves a configuration only
  with a hosted embedder: it does not save the local one yet.

Without an LLM, Loom stores and searches what agents write, and `/v1/health` lists the
missing provider under `problems`. `LOOM_EMBEDDING_MODEL` in `loom.env`
chooses the embedder of a new data directory: `local:bge-base` (768 dimensions, slower
and larger) or `local:minilm` on your machine. To move to a hosted model such as
`text-embedding-3-large`, choose it with its key in **Models & keys**: Loom rebuilds the
stored vectors, and requests wait until the rebuild finishes. A hosted embedder retrieves better on
paraphrase-heavy questions; [evaluate](evaluate.md) on your own content before you
switch. [Models and keys](models-and-keys.md) lists every provider.

## Ask AI

Ask AI, the dashboard's chat over your memories, documents and code, is on. It runs
`qwen3:8b` on [Ollama](https://ollama.com) on your machine, free and with no network:
install Ollama, then

```bash
ollama pull qwen3:8b
```

The model is a 5.2 GB download and takes about 9.5 GB of memory while it answers; an
answer takes 20 to 30 seconds on an Apple silicon laptop. `loom lite` says at start
whether the model is there. On a smaller machine, pull a smaller model and name it in
`LOOM_ASSISTANT_MODEL`, such as `qwen3:4b`. For a hosted model, set
`LOOM_ASSISTANT_PROVIDER` and `LOOM_ASSISTANT_MODEL`, such as `anthropic` and
`claude-haiku-4-5` with `ANTHROPIC_API_KEY` ([assistant setup](../operations/assistant.md)).
`assistant_provider`, `assistant_model` and `local_llm_base_url` also change while Loom
Lite runs, under **Admin → Settings** in the dashboard: the next answer uses them, and
they outlive a restart. A change that would not start, such as the `local` provider with
no model, is refused; set the model before the provider.
With auth off, Ask AI answers for the single user, and its tools only read.

## Settings

Loom Lite reads its settings from `loom.env` in the data directory (`~/.loom/lite/loom.env`
by default), one `LOOM_<NAME>=value` or provider key such as `ANTHROPIC_API_KEY=…` per
line, wherever you start it; `loom lite` prints the file's path. The environment wins
over the file, `LOOM_ENV_FILE` names another file (empty reads none), and
`LOOM_SETTINGS_FILE`, in either, names a YAML settings file. A `.env` in the directory
you start it in is not read. A value from any of them wins over Loom Lite's own defaults
([how Lite differs from a server](../architecture/loom-lite.md#defaults)); the file is
read at start, so restart Loom Lite after you edit it.
The [configuration reference](../reference/configuration.md) lists them all.

- **Sign-in.** `LOOM_AUTH_REQUIRED=true` turns on accounts: people sign up in the
  dashboard, and each client uses a token made under **Settings → Tokens** there. Loom
  Lite still binds `127.0.0.1` only.
  Connected accounts, and Google Drive, Notion and Linear sources that keep
  permission-checked copies, need it on.
- **Documents.** Loom Lite starts the reference extractor beside the server, which reads
  PDF, Word, PowerPoint, Excel, CSV, Parquet, Markdown, HTML, SQL and TOML, each file in a
  sandboxed process that may not read your home directory or the data directory.
  `LOOM_DOCUMENT_EXTRACTOR_URL` points it at another extractor instead. On Linux the
  sandbox needs Landlock (Linux 5.13 or later, with Landlock on in the kernel); without it
  the extractor refuses to start and `extractor.log` says why, `loom lite` says once that
  documents are stored but not extracted, and it does not start the extractor again. Scanned
  pages and large pictures are read with Tesseract once it is installed: `apt install
libtesseract5 tesseract-ocr-eng` on Debian or Ubuntu, `brew install tesseract` on a Mac.
  Without it they are reported not complete, and `extractor.log` says so.
  `LOOM_DOCUMENT_OBJECT_STORE=s3` keeps the originals in a bucket, as on a server.
- **Postgres, cells and several replicas** need the full server: Loom Lite refuses them
  at start and says so. Sign-in, SSO (OIDC) and SCIM work as on a server. A command that
  opens the store from a second process, such as `loom export-analytics`, needs the full
  server too: one process opens a Lite directory at a time.

## Your data

Everything lives in the data directory, which `loom lite` makes readable by your user
alone (`0700`) at every start, a directory that already existed included:

| Path             | What                                                              |
| ---------------- | ----------------------------------------------------------------- |
| the engine files | the ClickHouse data, its Keeper and its logs                      |
| `loom.key`       | the directory's root secret: it signs tokens and seals saved keys |
| `loom.env`       | your settings, when you make the file                             |
| `lite.json`      | while Loom Lite serves, its processes and URL                     |
| `lite.lock`      | held by the `loom lite` running on the directory                  |
| `lite.log`       | the log of a Loom Lite the Python SDK started                     |
| `extractor.log`  | the document extractor's log                                      |
| `var/`           | the code index's clones and locks                                 |

To back up, stop Loom Lite and copy the directory; keep `loom.key` with it, or the keys
saved in the dashboard cannot be read. One Loom Lite opens a directory at a time. An
empty or damaged `loom.key` stops the start: restore it from the backup.

## Upgrade

```bash
pipx upgrade clickhouse-loom-lite    # or: uv tool upgrade clickhouse-loom-lite
```

`uvx --python 3.13 clickhouse-loom-lite@latest` runs the newest release. The next start applies
the new release's migrations to the directory.

## Platforms

macOS 14 or later on Apple silicon, and Linux on x86_64 or arm64 with glibc 2.28 or later
and Landlock (Linux 5.13 or later, `landlock` listed in `/sys/kernel/security/lsm`), which
the document extractor's sandbox needs, with Python 3.12 or 3.13. On an older kernel, such
as the stock kernels of Ubuntu 20.04, Debian 10 and 11 and RHEL 8, Loom Lite runs but
stores documents without extracting them. Intel
Macs and Alpine are not supported: some packages Loom Lite runs publish no build for
them. On Linux arm64 the lemmatizer has no build either, so there the lemma column holds
plain lowercase words and an irregular form (`went`, `mice`) does not match its base form
(`go`, `mouse`) on that leg; stemming works on every platform. On Windows, run it inside
WSL 2.

## Telemetry

Loom Lite sends the same anonymous adoption report as a server, with
`clickhouse_hosting = chdb` ([telemetry](../features/observability/telemetry.md)).
`LOOM_ADOPTION_TELEMETRY_ENABLED=false` turns it off.
