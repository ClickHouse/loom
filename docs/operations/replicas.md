# Running N replicas

Every Loom process is a full replica. Run as many as you need on one ClickHouse service
behind one URL, with no sticky sessions: each one serves every op, verifies every token and
writes to the shared service. The work that must happen once runs on whichever process holds
the workers lease, and moves when that process stops:

| Once per deployment                       | Where it runs                                                                                              |
| ----------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| Schema migrations                         | the first process to boot a build with pending migrations, under the migrate lease; the others wait for it |
| Background workers                        | the holder of the `workers_supervisor` lease ([deployment](deployment.md))                                 |
| Publishing the deployment's configuration | the same lease holder (below)                                                                              |

Each process keeps its own git mirrors (a history read clones a missing one;
`LOOM_CODE_HISTORY_CLONE_ON_READ`), its own caches, and its own rate-limit
buckets.

## One env for all of them

Start every replica from the same env, with `LOOM_DEPLOYMENT=1`:

```bash
LOOM_DEPLOYMENT=1
LOOM_CH_HOST=...                 # the one ClickHouse service
LOOM_CH_PORT=8443
LOOM_CH_USER=...
LOOM_CH_PASSWORD=...
LOOM_JWT_SECRET=...              # the same signing root on every replica
LOOM_SEALING_SECRET=...          # the same sealing root on every replica
LOOM_EMBEDDING_MODEL=...         # the same model and width on every replica
LOOM_EMBEDDING_DIM=...
OPENAI_API_KEY=...               # each replica makes its own provider calls
LOOM_TRUSTED_PROXIES=...         # the load balancer, so per-client limits see the client
```

`LOOM_JWT_SECRET` signs as kid `default`, so with one value every token works on every
replica, and `LOOM_SEALING_SECRET` seals every other signing key and every stored
credential, so with one value every replica opens them.
Signing keys, revocations, grants and service accounts are rows in the shared
service; a rotation or a revoke reaches every replica within
`LOOM_JWT_KEYRING_REFRESH_SECONDS` and `LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS`.

## Configuration drift

Each process writes a heartbeat row to `loom.instances` every
`LOOM_INSTANCE_HEARTBEAT_SECONDS` (10 s by default): its build, a fingerprint
of its MUST_MATCH settings (the embedding space: `LOOM_EMBEDDING_PROVIDER`, `_MODEL`,
`_DIM`, `_BASE_URL` and `_SEND_DIMENSIONS`), a
fingerprint of its root secret and its start time. A row not renewed for three
intervals, or one its process marked stopped at shutdown, is not live.

The lease holder publishes its configuration to `loom.deployment_config`: the
MUST_MATCH settings and an HMAC fingerprint of its root secret. Every process
compares itself with that snapshot at boot and on every heartbeat. A different root
secret (its tokens and stored credentials would not open elsewhere) or a
different MUST_MATCH value (its vectors would be in another space) is drift:
the process is not ready, so the load balancer sends it nothing, and
`/v1/health` reports the `config_drift` problem with what differs. A
`LOOM_EMBEDDING_BASE_URL` value names a host, so only a platform admin's answer carries
it; anyone else's, the readiness reason in `/v1/health/ready` and the workers lease's
reason name the setting alone. `loom deployment publish --check`, run with a replica's env,
prints every value that differs, and the server log carries them too. Not-ready
only stops new connections, so the process also answers every API, MCP and
sign-in call with `503 CONFIG_DRIFT` and closes the connection: a client's
retry lands on a replica that agrees. The values
compared are the env's: a model switch from the dashboard is the deployment's
(every replica reads it from ClickHouse), so it is no drift, and a replica
started with the same env after it is ready.
`/v1/health` `deployment_config` shows the last check and how many live hosts serve, and,
in a platform admin's answer, who published the snapshot (`loom deployment publish`
stamps its host name).

The lease holder never publishes over a snapshot it drifts from: a replica
with the wrong root secret or embedding model that wins the lease stays not
ready, and the replicas on the published env stay ready. A snapshot it agrees
with is rewritten only once no other live replica runs the stored one, so the
differently shaped snapshots of N-1 and N during a rollout never flip back and
forth.

**Changing a MUST_MATCH setting or `LOOM_JWT_SECRET`** cannot roll: replicas on
the new value are not ready while replicas on the old one serve. Stop every
replica, change the env, run `loom deployment publish --yes` with the new env
(it lists what changes), then start them again (a full re-embed follows an
embedding change, `loom reembed`). After a secret change re-mint tokens and
store the credentials again.

Processes without `LOOM_DEPLOYMENT` (a branch or A/B server on the same
service) heartbeat too, but never publish, are never checked and do not count
as replicas.

## Rate limits

The configured rates are deployment-wide. Web workers of one host share one bucket table
([deployment](deployment.md)), so each replica holds one copy of every bucket. With
`LOOM_RATELIMIT_SHARED=off`, or a table that cannot be opened (`/v1/health` names the
backend and its reason), each web process holds its own copy instead. A copy refills at
the configured rate divided by the hosts with a live `loom.instances` row, or by those
hosts times `LOOM_WEB_WORKERS` with per-process buckets, so adding or removing a replica
resizes every bucket within a heartbeat. `LOOM_REPLICA_COUNT` is the floor of that host
count, and the count while the rows cannot be read.

Each copy keeps the configured capacity. A load balancer deals requests to replicas at
random, so one caller's requests reach a replica in uneven gaps, and a capacity divided
by the replica count would refuse a namespace that stays inside its limit: at fifty
replicas, about a quarter of the memory ops a namespace sends at its limit. The sustained
rate still holds across the replicas; a caller can spend each copy's capacity once before
the divided rate bounds it, at most the number of copies times the configured burst. The
per-tenant in-flight cap bounds how many of those calls run at once, not how many run.

`skill.delete` divides its capacity too, never under one token. Each call queues a
rewrite of the one table that holds every org's skills and answers before the rewrite
runs, so every copy keeping the configured burst would pile up rewrites until ClickHouse
delays, then refuses, every org's next one.

A bot's daily request bucket divides its capacity too, never under one token: its
capacity is the whole day's requests, so copies that each kept it would admit that many
requests a copy. A client pinned to one replica is refused after that copy's share
([rate limits](../architecture/failure-and-recovery.md#rate-limits)).

The `identity.members_in` bucket, one per caller in an org, divides its capacity too,
never under one token. It makes probing for groups cost something, so the setting bounds
the burst across the copies rather than at each: a caller whose calls all reach one copy,
over a kept-alive connection, is refused once that copy's share is spent, and a setting
below the number of copies still gives each copy one token.

## Code repositories

Every process re-reads `loom.code_repos` every `LOOM_CODE_REPOS_REFRESH_SECONDS`
(30 s by default), so a repository added or restricted on one replica applies on
every replica within that time.

A host that should serve no git history (an edge with no disk for mirrors) sets
`LOOM_GIT_HISTORY=none`: blame, commit checks and PR history then answer without
it. The `memory_code_links` worker on such a host follows no links: its pass outcome
counts the legs it left under `skipped`, and the server log names each with the reason.
Run it on a host that keeps the mirrors.

An entry whose `indexer` is `external` has no mirror on any replica, and the warm-up
clones none for it
([an entry indexed by another Loom instance](code-index-operations.md#an-entry-indexed-by-another-loom-instance)).

## Stopping a replica

Stop it gracefully (`docker stop`, SIGTERM). It first closes admission permanently,
stops its producers, and waits for actual request, worker and registered descendant
completion. It retires only after buffered, carried and server-side writes settle.
A canceled task that keeps executing or an exhausted shutdown budget leaves the
participant nonretired. A stopped or expired instance heartbeat is diagnostic.

A trusted process on the same host and pid namespace can prove the exact old PID
exited or was reused, then retire it after all cross-replica queries settle:

```bash
loom participant retire --participant <participant_id>
```

The command verifies retained boot, PID namespace and process-start identity; it
refuses remote or unknown identity evidence and live/uncountable queries. A
changed container namespace or Kubernetes API object is insufficient. An operator
assertion does not override these checks. Run it from a process in the stopped
process's recorded PID namespace, such as the container that still runs. Once
`docker kill` stopped that container, or `docker compose up -d --force-recreate` or
`docker run` removed or replaced it, run it as root from the host's initial PID
namespace before the host reboots, which proves that no process of the old container
is left. A recreated container usually gets the old container's PID namespace number;
the command tells them apart because the new namespace's first process started after
the recorded process:

```bash
cat > retire-from-host.yaml <<'EOF'
services:
  loom:
    pid: host
    user: "0"
    cap_add: [SYS_PTRACE]
    security_opt: [apparmor=unconfined]
EOF
docker compose -f compose.yaml -f retire-from-host.yaml run --rm --no-deps \
  --entrypoint loom loom participant retire --participant <participant_id>
```

`docker compose run` has no `--pid` or `--security-opt` flag, so the override sets them
for this one-off container only; the running `loom` service is not changed. Pass the same
`-f` files the stack starts with, then `retire-from-host.yaml` last.

A data-plane `loom` command run on the host, outside the containers, is a participant too,
and a server in a container cannot prove it stopped. When one is killed before its shutdown
finishes, a later such command on that host retires its row once its own work has returned:
it spends up to 7 s retiring the rows it proves gone and leaves the rest to the commands
after it. Run as root, it also retires the rows of killed Compose containers, with the same
check as the override above. `loom participant retire` on that host retires one at once.

After a reboot the command cannot verify the process and its row still blocks provider
reconfiguration; see
[where a stopped participant can be retired](../architecture/provider-reconfiguration.md#where-a-stopped-participant-can-be-retired).
For an inaccessible host holding unknown legacy identities, positively terminate
or fence the exact runtime before the documented
[quiescent lifecycle recovery](../architecture/cells.md#participant-lifecycle-baseline).

A stopped Loom replica is not a stopped ClickHouse replica. When a ClickHouse replica stops,
`LoomReplicaDown` fires after 2 minutes, and its runbook covers the loss of the live replica
before the stopped one returns ([LoomReplicaDown](alerts.md#loomreplicadown)). While a
ClickHouse replica is down or restarting, searches read no document vector index graph: each
is cold until the replica answers and an index build pass has loaded the graph on it, and
searches read each namespace's fallback meanwhile: its coded copy, through its clusters
once they are verified, or the exact scan where its fallback says `exact`
([warm-up and fallback](../features/document-vector-search.md#warm-up-and-fallback)).

The class run's `failover` leg measures what a deployment shape keeps through these stops:
a Loom server, a source worker, a ClickHouse replica and then a whole zone stopped while
reads and writes run, revocations and grants raced against a zone loss on the asynchronous
shapes, read receipts required with a replica stopped, or on three zones its whole zone
(served on a shared or three-zone shape, refused on two replicas), and restrictive changes
on two replicas with a three-node Keeper. It runs once per memory authority, and its row
is `legs.failover.leg` of the class report
([class run legs](../benchmarks/running.md#class-run-failover-labelled-and-governance-legs)).
