# Loom chat app

The chat app answers direct messages and mentions on a chat platform with Loom's
assistant. It runs apart from the Loom server and reaches Loom only through the Python
SDK (`clickhouse-loom`), asking as its own subject acting for the person who asked, under
the audience of the conversation, once it has checked the conversation, the person and
its limits. Each chat event is stored once
as a turn, and turns run in order across replicas. How it works is in the
[architecture page](../docs/architecture/chat-app.md), and running it on its first
platform in [chat app operations](../docs/operations/chat-app.md).

The package contains no Loom server or ClickHouse client code. A platform adapter plugs
into it under `loom_chat_app/adapters/`: `slack` is the first chat platform's, and the
`testing` adapter keeps a platform in memory for the tests.

## Configuration

The app reads one YAML file: `--config PATH`, else `LOOM_CHAT_APP_CONFIG`, else
`/etc/loom-chat-app/config.yaml`. A static error refuses the file before anything starts,
with `config refused: <code> at <key>: <detail>` and exit code 2. The message never holds a
value from the file. The codes are `unreadable`, `not_a_mapping`, `duplicate_key`,
`unknown_key`, `missing_key`, `out_of_bounds`, `invalid_value`, `unknown_adapter`,
`help_pointer_form`, `email_domains_empty`, `canary_is_person`, `delegation_needs_key`,
`delegation_return_url_required`, `delegation_state_key_required`,
`delegation_needs_sources_command`,
`audience_names_person`, `audience_map_not_group`, `audience_map_duplicate`,
`owner_contact_required`, `personal_namespace`, `marks_not_distinct`,
`history_messages_over_cap`, `command_word_space`, `command_word_duplicate`,
`home_markdown_unreadable` and `home_markdown_too_long`. `serve` then asks Loom what only
Loom can tell, and refuses the same way with `unmapped_service_refused` and a reason
(`audit_reads_required`, `restricted_namespace`, `not_trusted_caller` or `unchecked`)
before it opens the platform's event connection. With `delegation.enabled` it also refuses
a `delegation.state_key_file` it cannot read (`unreadable`) or that holds under 32 bytes
(`invalid_value`).

| Key                                | Default                               | Meaning                                                                                                                |
| ---------------------------------- | ------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `loom.url`                         | required                              | the Loom server, an address without `user:password@`                                                                   |
| `loom.org`                         | required                              | the org the app asks in                                                                                                |
| `loom.namespace`                   | required                              | the home namespace answers read: printable ASCII with no space at either end, never `@me`                              |
| `loom.namespaces`                  | `[]`                                  | further namespaces answers may read, at most 100, each under the same rule; sent with each question                    |
| `loom.consumer`                    | `loom-chat-app`                       | the consumer stamped on each request                                                                                   |
| `loom.client_id`                   | `""`                                  | a bot's client id; with `loom.key_file`, the app signs in as that bot and renews its token                             |
| `loom.key_file`                    | none                                  | the bot's private key file                                                                                             |
| `loom.token_file`                  | none                                  | a bearer token another process keeps renewed; read again when the file changes                                         |
| `loom.session_protection_dir`      | `/run/chat-app/session-protection/v1` | the absolute directory of the session protection capsules, private to the app's user and its replicas                  |
| `platform.adapter`                 | required                              | the platform adapter's name                                                                                            |
| `platform.credential_files`        | `{}`                                  | the adapter's credential files by name; `slack` needs `bot_token` and `app_token`                                      |
| `identity.email_domains`           | `[]`, at most 100                     | the email domains whose confirmed addresses are Loom subjects; a leading dot takes subdomains; required under `refuse` |
| `identity.required_grant`          | `true`                                | answer a person only once Loom confirms they hold a grant of their own                                                 |
| `identity.unmapped`                | `refuse`                              | a person the app cannot map: `refuse`, or `service` to ask as the app naming them                                      |
| `identity.automations`             | `[]`, at most 100                     | the platform bot ids whose posts are asked as the app                                                                  |
| `identity.canary_subject`          | `canary@chat-app.invalid`             | the subject readiness asks Loom to act for; a domain of `email_domains` is refused                                     |
| `identity.owner_contact`           | `""`                                  | the platform user id the owner alerts go to; required once an audience names a group                                   |
| `audience.workspace`               | `everyone`                            | the audience of an answer in a public conversation: `everyone`, `public` or `group:<id>`                               |
| `audience.private`                 | `asker`                               | a private conversation `audience.map` does not admit: `asker` (the asker alone), `everyone`, `public` or `group:<id>`  |
| `audience.map`                     | `{}`, at most 1000                    | private conversation id to `group:<id>`, answered under the group once every member is in it                           |
| `audience.membership_cache_s`      | 600 (60–600)                          | seconds a conversation's members, and whether they are all in its group, are kept                                      |
| `audience.group_check_s`           | 3600 (600–86400)                      | seconds between counts of the full members outside each group `workspace` or `private` names                           |
| `audience.public_while_incomplete` | `everyone`                            | a public conversation's audience while that group misses full members: `everyone`, or `keep` the group                 |
| `ui.help_pointer`                  | `""`                                  | where a person gets help, on one line of at most 200 characters with no end mark                                       |
| `ui.marks.start`                   | `eyes`                                | the platform mark, such as a reaction name, on a question while it is answered                                         |
| `ui.marks.done`                    | `white_check_mark`                    | the mark that replaces `start` once the question is answered or stopped                                                |
| `ui.marks.failed`                  | `x`                                   | the mark that replaces `start` once the question failed                                                                |
| `ui.marks.limited`                 | `hourglass`                           | the platform mark, such as a reaction name, on a question past `limits.per_person`                                     |
| `ui.stop_button`                   | `true`                                | a Stop button on the progress message, which only the asker may use                                                    |
| `ui.late_reply_after_s`            | 60 (10–3600)                          | seconds after its question past which an answer starts with how many messages were posted since                        |
| `ui.edit_window_s`                 | 240 (10–3600)                         | seconds after a direct message within which an edit adding the app's mention asks it, if it has no turn                |
| `ui.docs_base_url`                 | `""`                                  | Loom's documentation, an http(s) URL with no user, query or fragment: a docs source links to its page there            |
| `ui.dashboard_url`                 | `""`                                  | Loom's dashboard, by the same rule: a document with no link links to the library, a cut answer to its run              |
| `ui.show_statements`               | `false`                               | show a statement the answer ran as written, with its document sets as comments, not as what it counted                 |
| `ui.owner_line`                    | `true`                                | an answer that found nothing names who maintains its sources, read from Loom acting for the asker                      |
| `ui.cost_footer`                   | `false`                               | each answer ends with how long it took and what it cost                                                                |
| `ui.commands.help`                 | `help`                                | the word a direct message holds alone to get the welcome and the commands; `""` turns it off; one word of at most 32   |
| `ui.commands.sources`              | `sources`                             | the word that lists the sources the asker can search, by the same rule                                                 |
| `ui.commands.status`               | `status`                              | the word that says whether answers run normally, by the same rule                                                      |
| `ui.home_markdown_file`            | none                                  | the welcome text of the Home, a new conversation and `help`: Markdown, UTF-8, at most 3,000 characters and one message |
| `ui.suggested_prompts`             | `[]`, at most 4                       | prompts a new conversation in the agent view offers, each a `title` of at most 40 and a `message` of at most 300       |
| `charts.enabled`                   | `true`                                | an answer's charts post after it as images; off, each posts as a table of its rows                                     |
| `feedback.enabled`                 | `true`                                | an answer offers thumbs up and down that record the voter's label in Loom; Delete shows either way                     |
| `threads.history_messages`         | 50 (1–50)                             | the newest messages of its thread a follow-up sends; above 50 is refused with `history_messages_over_cap`              |
| `threads.dm_message_cap`           | 50 (1–500)                            | human messages in a thread of a direct conversation after which a question gets the cap note                           |
| `store.dsn_file`                   | none                                  | a file holding a Postgres DSN: the shared store, for two or more replicas                                              |
| `store.embedded_file`              | `/var/lib/chat-app/turns.db`          | the SQLite file of the embedded store, used without `store.dsn_file`, for exactly one replica                          |
| `store.retention_days`             | 7 (1–90)                              | days a turn or a fallback feedback row is kept                                                                         |
| `store.lease_ttl_s`                | 30 (3–300)                            | seconds a replica's lease on a turn lasts unless renewed                                                               |
| `store.max_attempts`               | 5 (1–20)                              | attempts before a turn is dead                                                                                         |
| `store.shutdown_grace_s`           | 60 (1–600)                            | seconds a stopping replica gives its turns in flight                                                                   |
| `limits.inflight_per_replica`      | 8 (1–256)                             | answers one replica runs at once; as many admission passes run beside them                                             |
| `limits.queue_wait_s`              | 30 (0–600)                            | seconds a turn waits for an answer slot before the asker is told the app is busy                                       |
| `limits.per_person.questions`      | 6 (1–100)                             | questions one person may ask in `limits.per_person.window_s`                                                           |
| `limits.per_person.window_s`       | 60 (10–3600)                          | the window of `limits.per_person.questions`, in seconds                                                                |
| `readiness.check_interval_s`       | 60 (10–600)                           | seconds between readiness passes                                                                                       |
| `readiness.token_warn_days`        | 14 (1–90)                             | with `loom.token_file`, warn once a day while the token ends within this many days                                     |
| `readiness.token_min_left_s`       | 900 (360–3900)                        | not ready while the token ends within this many seconds; at most 1740 with a key, renewed a minute earlier             |
| `readiness.status_file`            | `/run/chat-app/ready.json`            | the file each pass replaces with the readiness state, for the probes                                                   |
| `telemetry.otlp_endpoint`          | `""`                                  | an OTLP/HTTP collector's base URL; empty exports no metrics                                                            |
| `telemetry.service_name`           | `loom-chat-app`                       | the exported `service.name`: Prometheus's job is `loom/<service_name>`                                                 |
| `telemetry.export_interval_s`      | 60 (10–300)                           | seconds between metric exports                                                                                         |
| `delegation.enabled`               | `false`                               | serve the consent callback and keep the grants people give the bot; needs `loom.key_file`                              |
| `delegation.return_url`            | none                                  | the bot's redirect URI that reaches the callback, https, sent exactly as written; required when enabled                |
| `delegation.state_key_file`        | none                                  | the key that signs a consent link's state, 32 bytes or more, read at use; required when enabled                        |
| `delegation.prompt_interval_days`  | 7 (1–90)                              | days before a private line of one kind may go to one person again                                                      |
| `delegation.callback.port`         | 8080 (1024–65535)                     | the port the callback listens on                                                                                       |
| `delegation.callback.path`         | `/delegation/callback`                | the callback's path, which must be the path of `delegation.return_url`                                                 |

The credential is exactly one of `loom.client_id` with `loom.key_file`, or
`loom.token_file`, and it is the only one the app sends: no `LOOM_API_KEY`, `loom login`
session or other credential of the host is read. Files the config names must exist when
it loads. `loom.key_file` and `loom.token_file` are read when used, so a rotated Loom
credential is picked up; the platform's credential files are read once at start, so a
rotated platform token takes a restart. While the token file is empty, not UTF-8,
missing, or holds a token the SDK refuses (such as one with a line break inside, logged
as `token_refused`), the app keeps the token it last read, and asks nothing before the
first usable one. A bot's token lives an hour and the SDK renews it halfway through at
the latest, so with `loom.key_file` a `readiness.token_min_left_s` above 1740 is refused
with `out_of_bounds`. A `ui.help_pointer` that holds a line break or ends in `.`, `?` or
`!` is refused with `help_pointer_form`: the app ends a note with "For help: <pointer>.".

```yaml
loom:
  url: https://loom.example.com
  org: acme
  namespace: handbook
  client_id: chat-app
  key_file: /run/secrets/loom-key.pem
platform:
  adapter: slack
  credential_files:
    bot_token: /run/secrets/chat-bot-token
    app_token: /run/secrets/chat-app-token
store:
  dsn_file: /run/secrets/chat-store-dsn
identity:
  email_domains: [example.com]
ui:
  help_pointer: "#help"
```

## Commands

```text
chat-app [--config PATH] [--json] serve
chat-app [--config PATH] [--json] check-config
chat-app [--config PATH] [--json] replay TURN_ID
chat-app [--config PATH] [--json] replay --list [--limit N]
chat-app [--config PATH] [--json] forget --person ID [--workspace W]
chat-app [--config PATH] [--json] preview ENTRY [--adapter NAME] [--var K=V]
```

- `serve` runs one replica: it first runs the checks only Loom can answer, then its
  readiness checks, then takes the platform's events, answers turns and posts, until
  SIGTERM or SIGINT. With `delegation.enabled` it also serves the consent callback on
  `delegation.callback.port`
  ([consented delegation](../docs/operations/chat-app.md#consented-delegation)). While a readiness check fails, each question gets the unavailable
  note. Then it drains: no new event or turn is taken, the turns in flight get
  `store.shutdown_grace_s` to end, the rest go back to the store, and it exits 0. When
  the platform's event stream ends first, it drains the same way and exits 4. Any other
  error that ends intake drains the same way and then ends the process with that error.
  It logs one JSON object per line on stderr, with or without `--json`.
- `check-config` loads the config file as every command does and prints `ok`, or
  refuses it as below. It opens no store and calls no service.
- `replay TURN_ID` sends a dead turn back to be answered, with its attempts reset. The
  turn first looks for an answer its last attempt posted, and settles from it without
  asking Loom again. A turn id that names no dead turn exits 1.
- `replay --list` lists dead turns, newest first (`--limit`, 1 to 1000, default 50), then
  how many it showed of how many there are.
- `forget --person ID` deletes the person's turns, fallback feedback rows, delegation
  rows (grants and PKCE verifiers) and prompt records on the configured platform, in every
  workspace or in `--workspace W`, and prints the four counts (`--json`: `turns`,
  `feedback`, `grants`, `prompts`). `ID` is the person's platform member id.
- `preview ENTRY` prints the payload an adapter posts for a message inventory entry, as
  indented JSON (one line under `--json`): the entry's example, with each `--var` in
  place of its value. It uses `--adapter`, else the config's adapter, and needs no
  credential and no network call. An unknown adapter, entry or var exits 1.

Output is text by default; `--json` prints one JSON object per line instead. The exit
codes are the same either way: 2 for a config refusal and 3 when the store cannot be
reached, each with its message on stderr, and 4 when `serve` stopped because the
platform's event stream ended. A refusal under `--json` is
`{"refused": <code>, "key": <key>}`, with `"reason"` when the code has one.

## Install

The app installs from its lock (`uv.lock`), which takes the Python SDK from
`sdk/python/` in this repository: the floor `clickhouse-loom>=1.4` does not guarantee the
SDK keywords the app uses (`Agent(auth=)` and the assistant's `turn_key=`).
`.github/workflows/chat-app.yml` builds the wheel and installs it with the lock's
dependency set.

## Image and chart

`chat_app/Dockerfile` builds the image from the repository root
(`docker build -f chat_app/Dockerfile .`), and [`chart/`](chart/README.md) runs it on
Kubernetes with its probes, NetworkPolicy and alert rules.

## Tests

The suite runs every store case on the embedded store, and on Postgres when
`LOOM_CHAT_APP_TEST_DSN` names one. Each Postgres case uses a schema of its own and drops
it. `uv sync` builds Pillow from the source archive the lock verifies, so it needs a C
compiler and the JPEG, zlib and FreeType headers
(`sudo apt-get install -y build-essential libjpeg-dev zlib1g-dev libfreetype-dev` on
Debian/Ubuntu, `brew install jpeg-turbo freetype` on macOS).

```bash
docker run -d --name chat-app-pg -e POSTGRES_PASSWORD=chatapp -p 127.0.0.1:55432:5432 postgres:18
cd chat_app && uv sync --frozen --group test && cd ..
LOOM_CHAT_APP_TEST_DSN=postgresql://postgres:chatapp@127.0.0.1:55432/postgres \
  chat_app/.venv/bin/python -m pytest -q chat_app/tests
chat_app/.venv/bin/ruff check chat_app && chat_app/.venv/bin/mypy --strict chat_app/loom_chat_app
docker rm -f chat-app-pg
```

The fake Loom's streams (`ok`, and `ok_partial` in one lifecycle test) and its refusal of
a turn key already answered or running (`duplicate`) come from `tests/fixtures/streams/`,
one file per stream of the assistant's contract snapshot
(`tests/unit/snapshots/assistant_contract.json` at the repository root), which
`tests/test_contract_fixtures.py` and Loom's unit suite hold them to. Any other error a
test sets for one question is the test's own. After a snapshot change, write the files
again from the repository root, in Loom's own virtualenv, instead of editing them:

```bash
LOOM_UPDATE_CHAT_FIXTURES=1 .venv/bin/python -m pytest tests/unit/test_chat_app_stream_fixtures.py
```
