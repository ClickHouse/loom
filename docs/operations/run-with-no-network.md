# Run with no network

Loom runs where nothing may leave the machine: an air-gapped host, a CI job with the
network off, a laptop under a policy that asks for proof. Set up as this page describes,
it embeds with a local model on the CPU, and its LLM is the fake client, which sends
nothing. This page gives what to put on the disk while the machine still has a network,
the settings that refuse the server's outbound calls to hosts you did not list, the
embedder each install starts with, how to confirm the setup, how to index a checkout
that is on the same disk, the senders those settings do not cover, and what CI checks of
all this.

## What it gives

- **A start that fetches no model file.** With the local model's files on the disk, a
  start checks them by their sha256 and requests none of them.
- **A setting that refuses.** `LOOM_OUTBOUND_HOSTS_MODE=enforce` with
  `LOOM_OUTBOUND_HOSTS_IMPLICIT=false` makes the
  [outbound host check](../architecture/security.md#the-allowlist-alone) refuse every
  send it covers to a host that is neither loopback nor in
  `LOOM_OUTBOUND_HOSTS_ALLOWLIST`, before any byte is sent, and record it. A call to an
  endpoint setting left at a hosted provider's default is refused, not sent.
- **A list of what stays outside.** The check covers the outbound calls of a server
  process. ClickHouse, DNS lookups and the installers are among the
  [senders outside the check](#senders-outside-the-check), which network rules outside
  the process still have to cover.

## Before the network goes

### Install

`clickhouse-loom-lite` is not on PyPI yet, and `@clickhouse/loom-lite` is not on npm,
so a Loom Lite install from a package index does not run today. Use the
[Docker installer](../getting-started/quickstart.md) while the machine has a network,
and take those images with you. Once a release publishes the packages, each entry
point below downloads:

| Entry point, once published | Downloads                                                                                                                                                             |
| --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| the npm launcher            | the launcher, which on its first run downloads uv; uv then installs Python 3.13 and the `clickhouse-loom-lite` package with its dependencies under `~/.loom/runtimes` |
| `uvx` with Python 3.13      | the package with its dependencies                                                                                                                                     |
| `pipx` with Python 3.13     | the package with its dependencies                                                                                                                                     |

Run that install while the machine has the network. With no network, start the command it
installed: `clickhouse-loom-lite` after a `pipx` install, or the launcher's
`~/.loom/runtimes/<platform>/<version>/bin/clickhouse-loom-lite`. This page gives no
start with no network for `uvx`.

### The model directory

The local embedding models and the `builtin:local` rerankers are files in one directory,
which `LOOM_LOCAL_EMBEDDING_MODEL_DIR` names:

| Install          | Default                                                                         |
| ---------------- | ------------------------------------------------------------------------------- |
| Loom Lite        | `~/.loom/models`                                                                |
| From source      | `var/models` under the working directory, for the server and the fetch command  |
| The server image | `/app/models`, which holds `bge-small` and the `jina-v1-tiny` reranker as built |

An embedding model's files are in `<directory>/<alias>/<revision>/`, and a reranker's in
`<directory>/rerank/<alias>/<revision>/`. Each file is pinned by its sha256, which a
process checks at its first load and again once the file's stat changes
([providers](deployment.md#providers)): one that does not match is refused.

Fill the directory on a machine that has the network:

- **From source**, with the `local-embedder` extra installed, the fetch command fills it,
  as the image's build does:

  ```bash
  LOOM_LOCAL_EMBEDDING_MODEL_DIR=<directory> python -m server.embedding.local_models fetch bge-small
  LOOM_LOCAL_EMBEDDING_MODEL_DIR=<directory> python -m server.embedding.local_models fetch-reranker jina-v1-tiny
  ```

  Each command fetches the alias's files at their pinned revision, checks them, runs the
  model once and prints its directory. `fetch` takes `bge-small` (the model
  `LOOM_EMBEDDING_MODEL=local` names), `bge-base`, `minilm`, `arctic-m-v2` or
  `qwen3-0.6b`; `fetch-reranker` takes `jina-v1-tiny` or `jina-v1-turbo`. Without the
  variable the files go to `var/models` under the working directory.

- **On Loom Lite**, one start with the network fetches the embedding model before the
  server starts. A reranker is fetched by the first search that names `builtin:local`
  ([local reranker](deployment.md#providers)), so run one such search while the network
  is there, or copy `rerank/` in from a machine that has it.

Then copy the whole directory to the path the other machine reads. For Loom Lite's
default:

```bash
tar -C ~/.loom -cf models.tar models                  # on the machine with the network
mkdir -p ~/.loom && tar -C ~/.loom -xf models.tar     # on the machine without
```

## Settings

Four lines go in the startup settings of every Loom process:

```dotenv
LOOM_OUTBOUND_HOSTS_MODE=enforce
LOOM_OUTBOUND_HOSTS_IMPLICIT=false
LOOM_ADOPTION_TELEMETRY_ENABLED=false
LOOM_LLM_PROVIDER=fake
```

| Line                                    | What it does                                                                                                                                                                                  |
| --------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_OUTBOUND_HOSTS_MODE=enforce`      | A send the check covers, to a host that is not listed, is refused before any byte is sent (`EGRESS_REFUSED`), and logged, counted and recorded.                                               |
| `LOOM_OUTBOUND_HOSTS_IMPLICIT=false`    | Only `LOOM_OUTBOUND_HOSTS_ALLOWLIST` and loopback are listed: no endpoint setting's host is, a default's included. `enforce` then loads with an empty allowlist.                              |
| `LOOM_ADOPTION_TELEMETRY_ENABLED=false` | No [adoption report](../features/observability/telemetry.md#self-hosted-adoption) is built. Left on, each pass of its worker sends nothing and Health counts the collector's host as refused. |
| `LOOM_LLM_PROVIDER=fake`                | The LLM is the fake client, which sends nothing, and Health lists `fake_llm`. Left unset, the provider is inferred from the model's name, then from a provider key present.                   |

`LOOM_LLM_PROVIDER=none` in place of `fake` runs no server-side LLM job at all, and Health
then reports `llm_jobs_enabled: false` and no `fake_llm` problem. Delete the
`LOOM_LLM_MODEL` line with it (the stack's `env.example` and the checkout's `.env.example`
set one), since the server refuses to start with a model beside `none` ([no server-side
LLM](../getting-started/models-and-keys.md#no-server-side-llm)).

**A saved model setup wins over these lines.** A setup saved in **Settings → Models &
keys** sets the LLM and the embedder it names over the environment's at every start, and
its calls to a hosted provider are then refused (`EGRESS_REFUSED`). Choose **Use
environment configuration** there first, which restores the startup settings
([use the dashboard](../getting-started/models-and-keys.md#recommended-use-the-dashboard)).

Where the lines go:

| Install              | Startup settings                                                                                                                                     |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| Loom Lite            | `loom.env` in the data directory (`~/.loom/lite/loom.env`), or the environment                                                                       |
| From source          | the environment, or `.env` in the working directory                                                                                                  |
| The standalone stack | `~/.loom/.env`, then `docker compose --project-directory "$HOME/.loom" up -d --force-recreate loom`, which recreates the server                      |
| The Helm chart       | `env` in the release's values for the first three lines and `llm.provider: fake` (or `none`) for the last, then `helm upgrade`, which rolls the pods |

**The embedder is a setting of its own.** The four lines do not choose it, and a
provider named in `LOOM_EMBEDDING_PROVIDER` (the chart's `embedding.provider`) is used
whatever the model's name, so for the local model that setting is unset or `local`.
What each install starts with:

- Loom Lite's defaults and the stack's `.env` already name the local model
  (`LOOM_EMBEDDING_MODEL=local`).
- A server from source reads the same lines from a `.env` made from `.env.example`
  (`LOOM_EMBEDDING_MODEL=local`, `LOOM_EMBEDDING_DIM=384`), and needs the
  `local-embedder` extra for them; with no embedding model set at all it embeds with a
  fake one
  ([what works without provider keys](../getting-started/models-and-keys.md#what-works-without-provider-keys)).
  An existing `.env` keeps the embedder it names, and its tables keep their width. To
  move it to `local`, choose that model in Settings → Models & keys, which rebuilds the
  vector tables at its width, or set both lines and recreate the local database
  (`make down-all`, or a fresh `dev/ci_start_clickhouse.sh` container): editing
  `LOOM_EMBEDDING_DIM` alone leaves the tables at the old width
  ([a model of another width](maintenance.md#re-embed-and-re-extract)).
- The Helm chart sets `LOOM_EMBEDDING_MODEL` and `LOOM_EMBEDDING_DIM` from
  `embedding.model` and `embedding.dim`, by default a hosted model
  (`text-embedding-3-large`, 3072). Under the four lines that embedder's calls are
  refused when its key is set, and without the key the server refuses to start. To embed
  locally, leave `embedding.provider` empty and set `embedding.model: local` and
  `embedding.dim: 384`, the width of `bge-small`: the chart always sets the dimension,
  which has to be the model's. The image holds that model's files in `/app/models`, so
  the chart needs no volume for them; [providers](deployment.md#providers) says where
  another alias's files go. On a running release a change of `embedding.*` does not
  roll ([changing what cannot roll](kubernetes.md#changing-what-cannot-roll)).
- An embedder that counts with cl100k (an OpenAI, compatible, Gemini or Bedrock model,
  such as a compatible endpoint on the same network) reads the cl100k file. The image
  holds it in `/app/tiktoken`. A server from source reads it from the directory
  `TIKTOKEN_CACHE_DIR` names: fill it while the machine has the network, with
  `TIKTOKEN_CACHE_DIR=<directory> python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"`.
  Without the file such a server refuses to start
  ([input limits](../architecture/llm-architecture.md#input-limits)).

**Hosts to list.** On Loom Lite the document extractor is on loopback, so the allowlist
stays empty. On the standalone stack the extractor is another host
(`LOOM_DOCUMENT_EXTRACTOR_URL=http://extractor:8790`), so add one line:

```dotenv
LOOM_OUTBOUND_HOSTS_ALLOWLIST=extractor
```

On the Helm chart with `extractor.enabled`, the entry is the host of the
`LOOM_DOCUMENT_EXTRACTOR_URL` the chart sets, the release's extractor Service. With
`transcriber.enabled` the chart also sets `LOOM_DOCUMENT_EXTRACTORS_JSON` to the
release's transcriber Service, a second host that needs an entry. ClickHouse is outside
the check on the stack and on the chart and needs no entry. With
`LOOM_CODE_GIT_PROXY_URL` set, the proxy's host needs an entry of its own while the
listing is off
([git through a forward proxy](code-index-operations.md#git-through-a-forward-proxy)).

**Startup settings, not stored ones.** Both outbound lines go in the environment or the
settings file. A value stored from the dashboard or with `loom settings set` applies
once a process has read the stored overrides: a send made before that, such as the
fetch of a missing model file, goes by the startup settings
([the allowlist alone](../architecture/security.md#the-allowlist-alone)).

**A deployment that calls other hosts** does not start at `enforce`. Set the listing off
under `report`, where every call is still sent, read the hosts the check reports, add
each expected one to the allowlist, then set `enforce`:
[the allowlist alone](../architecture/security.md#the-allowlist-alone) gives the order
and where to read the hosts.

**During a rolling upgrade** a save of `outbound_hosts_implicit=false`, or of `enforce`
beside it, answers 409 `PRECONDITION_FAILED` with reason `fleet_not_ready` while a
process of an older release serves. The environment form passes no gate: set it once
every process runs the release that reads the setting, and on every process alike. An
older release does not read the setting. With an empty allowlist it does not start on
`enforce` from its own startup settings, and it ignores a stored `enforce` and runs the
mode it started with. [Outbound host enforcement](upgrades.md#outbound-host-enforcement)
gives both, and what to do before a rollback.

## Start and confirm

1. Start Loom. With the model's files in place, Loom Lite's start does not print
   `Fetching the local embedding model`.
2. Ask how outbound hosts are checked. `"enforced"` is the answer under these settings;
   `"pending"` means a live process runs a release that does not apply them yet. With
   sign-in on, add a token (`-H "Authorization: Bearer $TOKEN"`).

   ```bash
   curl -s -XPOST http://127.0.0.1:7777/v1/ops.capabilities \
     -H 'Content-Type: application/json' -d '{}' | jq .egress
   ```

3. Read Health. `fake_llm` is `true` and the problems include `fake_llm`; under `none`,
   `llm_jobs_enabled` is `false` instead, and no `fake_llm` problem is listed. Anything
   else means the line is not in this process's startup settings, or a saved model setup
   applies over it ([settings](#settings)).

   ```bash
   curl -s http://127.0.0.1:7777/v1/health | jq '{fake_llm, llm_jobs_enabled, problems: [.problems[].code]}'
   ```

   An `egress_refused` problem means a sender asked for a host that is not listed in the
   last hour, and the send was refused. The server's log names the host and the
   component (`egress: refused a call to unlisted host <host> (<component>)`), and so do
   `loom doctor` and Health for a platform admin
   ([health problems](monitoring.md#v1health)).

**When a model file is missing**, its download is refused, or fails for want of a
network, and Loom logs one line that names the directory to copy in:

```text
local:bge-small: a model file is missing from <directory>/bge-small/<revision> and its download failed (EgressRefused: huggingface.co is not on the outbound host allowlist (outbound_hosts_mode=enforce)); with no network, copy that directory in from a machine that has it (docs/operations/run-with-no-network.md)
```

Loom Lite's start prints it on standard error, then
`✗ could not fetch the local embedding model; see the error above`, and exits. A server
from source or the image logs it when it first loads the model, which its boot does,
once for each model and kind of error. With the outbound settings off and the network
down, the cause in the brackets is the failed request (`URLError`).

## Indexing a checkout on the same disk

A repository that is already on the machine's disk needs no remote. On a single-user
server that only this machine reaches, Loom Lite included, list the directory that holds
the checkout in `LOOM_CODE_LOCAL_ROOTS`, a startup setting, and add the repository by
its path with `code.repo.add`:
[a checkout on a single-user server](../features/code-index/repositories.md#a-checkout-on-a-single-user-server)
gives the paths that are taken, the entry's name and its branch. Loom reads the checkout
inside the [repository-job sandbox](code-index-operations.md#repository-job-sandbox),
with no network, and a host without the sandbox answers `SANDBOX_UNAVAILABLE`. The
index holds what the branch has committed.

## Senders outside the check

The check covers the outbound calls of a server process.
[Outbound hosts](../architecture/security.md#outbound-hosts) lists what it leaves to
network rules outside the process, and says why for each:

- ClickHouse and Postgres;
- the SMTP relay and the telemetry exporter;
- DNS lookups;
- the cloud SDKs' own credential providers;
- repository code a build runs without the sandbox, and the host a listed remote
  redirects a git job to on a host without the sandbox;
- a forward proxy the process's environment names;
- an address a resolver or a hosts file maps `localhost` to.

Two more senders are not a server process:

- Loom Lite's supervisor, whose own requests go to its server on loopback and, for Ask
  AI on a local model server, to the one `LOOM_LOCAL_LLM_BASE_URL` names: loopback by
  default, another host when the setting names one;
- the installers: the `npx` launcher, `uvx` and `pipx`, and the standalone stack's
  installer with the images it pulls.

Network rules still apply to them: a container network with no route out, a firewall,
or the chart's [per-component egress rules](kubernetes.md#per-component-egress).

With sign-in off, as on Loom Lite and the standalone stack's default, any process on the
machine can change the three outbound settings (`outbound_hosts_mode`,
`outbound_hosts_implicit` and `outbound_hosts_allowlist`) through
`/v1/admin/settings.set`, and a stored value wins over the startup one until it is reset.
The settings history (`loom settings history outbound_hosts_mode`, or
`/v1/admin/settings.history`) shows each change with the value before and after, not
which process made it: with sign-in off every caller is recorded under one subject
([runtime settings](runtime-settings.md#see-and-undo-past-changes)).

## What CI checks

Three checks run Loom where it cannot reach the network. Each sets its own part of the
settings above.

**The `no-network` job** of the `ci` workflow runs a server from source on a Linux
runner. It sets the four lines and leaves the allowlist empty, with the local embedder,
sign-in off and its ClickHouse on loopback. The server and the script that asks it run
in one group and no other. For a socket a process of that group makes, the runner's
firewall rejects and counts every packet that does not leave through loopback, and every
DNS packet, on loopback too (`scripts/gates/no_network_fence.sh`). That script puts its
rules up on a GitHub-hosted runner only: it changes the host's firewall and takes
nothing down. The job asserts, in this order:

1. A name lookup and two connects to a public address, made in that group, fail, and
   each IPv4 rule of the fence counts one of them. The two DNS rules of IPv6 count a
   datagram and a connect to port 53 of `::1`. The third IPv6 rule, for a packet that
   does not leave through loopback, is installed and not shown to count: a runner with
   no IPv6 route sends it nothing.
2. `scripts/gates/no_network_smoke.py` runs as one user that is not root, in the fenced
   group and in no other, with no capability and with `no_new_privs` set, before it
   starts anything, and so does the server it starts, before the first write.
3. With no token, the script writes three memories and three documents. Each document's
   write names the local model, at its width, as what embedded it. A question that
   shares no content word with one memory finds it first, and so does one for a
   document: the local model's vectors find them, not the words.
4. A checkout added by its path gets its first index. `code.search` answers the function
   asked for first, `code.symbol` its definition and `code.callers` its caller.
5. No refused call is recorded so far: Health counts no unlisted host, and the outbound
   host check has recorded no row since the run began. Health is read more than a minute
   after the step before, since a process reads those rows for Health once a minute at
   most.
6. `ops.capabilities` answers `enforced` for the outbound host check.
7. A webhook to `api.openai.com`, the default host of an endpoint setting, answers 422
   with the allowlist's refusal. Health then counts one unlisted host, and the outbound
   host check has recorded one row since the run began, for that host.
8. After the run, a failed one too, the jump into the fence's chain is still in place
   for IPv4 and for IPv6, and no rule has counted a packet: the fence rejected no packet
   of the group.

The script runs outside the fence too, on a machine whose firewall stays as it is, with
`--fence-gid` left out:

```bash
LOOM_CH_HOST=127.0.0.1 LOOM_CH_PORT=8123 python scripts/gates/no_network_smoke.py \
  --server source --work <new directory> --models <model directory>
```

That run needs an empty ClickHouse at the address,
[the model directory](#the-model-directory) with the local embedding model in it, and
the sandbox a path add clones in. The script reads that ClickHouse over http, in the
database `loom`: it starts the server over http whatever the port, and refuses
`LOOM_CH_DATABASE` and `LOOM_CH_SECURE`. It makes assertions 3 to 7: what the settings
refuse, not that nothing else was tried. Given `--fence-gid`, a run outside the fence
fails before it starts anything: its own process keeps the caller's groups.

**The offline phase of the standalone stack's smoke**
(`scripts/gates/docker_quickstart_smoke.py`, in the `docker-smoke` workflow) starts the
stack again on a container network with no route out. It sets the two outbound lines and
the telemetry line, with `extractor` on the allowlist; the fake LLM and the local
embedder are the ones the stack's `.env` names. A connect from the server's container to
a public address fails, the server embeds with the model its image carries, a question
finds a memory that shares no content word with it, a webhook to the host an endpoint
setting names is refused, Health counts a refused host, and the server still reaches the
extractor service.

**Loom Lite's smoke**, in the `lite` workflow on Linux x86_64 with Python 3.12, puts up
the same fence and runs the `no-network` job's script inside it against the installed
`clickhouse-loom-lite --ephemeral`, with the model an earlier start fetched. It sets the
four lines over Loom Lite's defaults, and asserts what the job asserts, except the two
reads of the recorded rows: Loom Lite keeps them in its own store, which the script does
not read.

What these checks leave unproven:

- **Processes outside the fence.** The fence matches a socket by the primary group of
  the process that made it. ClickHouse runs outside it, and every installer ran before
  it went up. A repository job runs in a network namespace of its own, where it has no
  network and the fence counts nothing. The script and the server run as the runner
  user, with no capability and with `no_new_privs` set, which the second assertion
  reads: neither changes its own group, and no child of theirs changes it through
  `sudo`, `newgrp` or another setuid or setgid program.
- **A request handed to a daemon outside the group.** A process of the group keeps none
  of the runner user's other groups, which the second assertion reads, so a daemon's
  socket that one of them opens, the container runtime's among them, is closed to it. A
  unix socket the runner user owns or any user may open is not: a process of the group
  still runs as that user. What a daemon behind such a socket sends for a caller is not
  the group's. The first assertion shows a name lookup is not answered that way; no
  check looks for another such request.
- **An attempt that builds no packet.** The fence counts packets. A connect to a literal
  IPv6 address on a runner with no IPv6 route fails with `ENETUNREACH` before a packet
  reaches the firewall's `OUTPUT` chain, and nothing counts it.
- **A sender's refused call to the same host.** A process records a host it refuses once
  a minute, however many calls it refused, and every sender of a server process is
  recorded under one component. A sender refused on `api.openai.com` shares that one row
  with the webhook, and nothing tells the two apart, from just before the script's read
  of the rows before the webhook to a minute after the webhook. The stretch starts
  before that read, not at it: a row is written with the next batch, up to a tenth of a
  second and an insert after its refusal, and one refused that close to the read lands
  after it. On Loom Lite, where the script reads no recorded row, the stretch starts at
  the read of the rows behind Health's answer before the webhook, which that answer
  follows by up to a minute, and lasts to Health's answer after the webhook.
- **A refused call that leaves no record, on any host.** A call refused under
  [private work](../architecture/live-broker.md#private-work) or later in a
  [marked request](../architecture/live-broker.md#marked-requests) writes no row. A row
  that meets a full queue, or whose batch fails to insert, is dropped. So is the row of
  a call made in a thread while its server starts or stops, before the writer of that
  queue runs or after it has stopped. A server that stops gives the writer a bounded
  time to empty the queue: a row still queued then is dropped, and one queued after the
  writer has stopped is never written. Both fall after the script's last read. And
  Health counts no host when its own read of the rows fails while the rest of it
  answers, which on Loom Lite is the only evidence before the webhook. No check looks
  for another way a refused call goes unrecorded.
- **The steps of this page as written.** No check runs the commands under
  [start and confirm](#start-and-confirm): the script asks `ops.capabilities` and Health
  itself. No check starts Loom with a model file missing: the line that start logs has
  a unit test.
- **A call into another file.** The checkout's caller and the function it calls share a
  file, so a call into another file of the same first index is not shown.
- **The reranker.** No check searches with a `builtin:local` reranker.
- **The compiler tiers.** They are off in the job, as they are on Loom Lite: the index
  the script reads is the parser tier's.
- **A sender on a timer longer than the run.** The job's server lives a few minutes, and
  a worker whose first send comes later is not seen.
- **What the checks do not call.** A sender behind an op, a worker or a dashboard page
  that no check reaches is not exercised.
- **macOS and Windows.** The fence is a Linux firewall.

## Related

- [A checkout on a single-user server](../features/code-index/repositories.md#a-checkout-on-a-single-user-server):
  adding a repository by its path
- [Outbound hosts](../architecture/security.md#outbound-hosts): what the check covers,
  the modes and the record of a refused call
- [Outbound host enforcement](upgrades.md#outbound-host-enforcement): the settings
  during a rolling upgrade and before a rollback
- [Loom Lite](../architecture/loom-lite.md): its settings, its extractor and its start
- [Providers](deployment.md#providers): the local embedder and the local reranker
