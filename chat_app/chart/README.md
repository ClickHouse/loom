# Kubernetes chat app

The chart runs the chat app, apart from Loom: one Deployment, a NetworkPolicy, a
ServiceAccount with no RBAC grants or token mount, a ConfigMap holding the app's config
file and, by store mode, a PersistentVolumeClaim or a PodDisruptionBudget. It creates no
Secret: the values only name the Secrets you create. The app takes no inbound traffic but
its consent callback: only with `delegation.enabled` does the chart open that port, add a
Service in front of it and, with `delegation.ingress.enabled`, an Ingress that routes the
callback's path alone.

Use Helm 3.16.2 or later and Kubernetes 1.30 or later, with a CNI that enforces egress
NetworkPolicy. The image is an `@sha256:` reference built from
[`../Dockerfile`](../Dockerfile) at the same revision as the chart:

```bash
docker build -f chat_app/Dockerfile -t registry.example/loom/chat-app:1 .
```

The install steps, from registering the app's bot in Loom, are in
[chat app operations](../../docs/operations/chat-app.md#install-on-kubernetes).

## Store modes

- `store.mode: embedded`, the default, runs one replica on a SQLite file in a claim of
  `store.embedded.size`. An upgrade replaces the Pod (`Recreate`), and the app holds a
  lock on the file, so two replicas never share it; `replicas` above 1 is refused.
- `store.mode: postgres` runs two replicas, or `replicas`, on one database whose DSN is
  in `store.dsnSecret`. An upgrade replaces one Pod at a time and a budget keeps one
  serving through a node drain.

## Values

| Value                    | Default                                                          | Meaning                                                                                                                |
| ------------------------ | ---------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `image`                  | required                                                         | the image, an `@sha256:` reference                                                                                     |
| `store.mode`             | `embedded`                                                       | `embedded` or `postgres`                                                                                               |
| `store.dsnSecret`        | `{name: "", key: dsn}`                                           | postgres: the Secret and key holding the DSN                                                                           |
| `store.embedded`         | `{size: 1Gi, storageClassName: ""}`                              | embedded: the claim                                                                                                    |
| `replicas`               | `null`                                                           | `null` runs 2 with postgres and 1 embedded                                                                             |
| `config`                 | `{}`                                                             | the app's [config file](../README.md#configuration), less what the chart sets                                          |
| `homeMarkdown`           | `""`                                                             | the welcome text, Markdown of at most 3,000 characters, mounted as `ui.home_markdown_file`; empty keeps the default    |
| `secrets.loomKey`        | `{name: "", key: key.pem}`                                       | the bot's private key, used with `config.loom.client_id`                                                               |
| `secrets.loomToken`      | `{name: "", key: token}`                                         | or a token another process keeps renewed; exactly one of the two                                                       |
| `secrets.platform`       | `{name: "", keys: {bot_token: bot-token, app_token: app-token}}` | the platform's credentials, each by the Secret key holding it                                                          |
| `secrets.stateKey`       | `{name: "", key: state-key}`                                     | with `delegation.enabled`: the key that signs a consent link's state, 32 bytes or more                                 |
| `network.dns`            | `{nameservers: [], pods: []}`                                    | the resolvers' IPv4 addresses, and resolver Pods by namespace and nonempty `matchLabels`; at least one nameserver      |
| `network.httpsCidrs`     | `[]`                                                             | `[{cidr, port}]`: the platform's API and its file upload host, Loom and the collector                                  |
| `network.httpsPods`      | `[]`                                                             | `[{namespace, matchLabels, port}]`: in-cluster HTTPS peers such as Loom; at least one of the two lists                 |
| `network.store`          | `{cidrs: [], pods: [], port: 5432}`                              | postgres: the database, as CIDRs or as `[{namespace, matchLabels}]`, at least one                                      |
| `telemetry.otlpEndpoint` | `""`                                                             | an OTLP/HTTP collector's base URL; empty exports no metrics                                                            |
| `alerts.prometheusRule`  | `{enabled: false, labels: {}, runbookUrl: …}`                    | the app's alert rules as a Prometheus Operator PrometheusRule; needs `telemetry.otlpEndpoint`                          |
| `delegation.enabled`     | `false`                                                          | serve the consent callback on `config.delegation.callback.port` (8080); needs `secrets.loomKey` and `secrets.stateKey` |
| `delegation.ingressFrom` | `[]`                                                             | the NetworkPolicy peers that may reach the callback port, such as the ingress controller's Pods; required when enabled |
| `delegation.service`     | `{type: ClusterIP, port: 80}`                                    | the Service in front of the callback port                                                                              |
| `delegation.ingress`     | `{enabled: false, className: "", host: "", tls: []}`             | an Ingress that routes `config.delegation.callback.path` alone to the Service                                          |
| `resources`              | 100m and 256Mi requested, 1 CPU and 512Mi at most                | the container's resources                                                                                              |

The chart sets these config keys from the values and the mounts, and refuses a `config`
that sets one: `loom.key_file` or `loom.token_file`, `platform.credential_files`,
`store.dsn_file` or `store.embedded_file`, `readiness.status_file`,
`ui.home_markdown_file`, the mount of `homeMarkdown` when it is set,
`telemetry.service_name`, the release's full name, `telemetry.otlp_endpoint`, from
`telemetry.otlpEndpoint`, and, with `delegation.enabled`, `delegation.enabled` and
`delegation.state_key_file`, the mount of `secrets.stateKey`. With delegation off the
chart adds nothing to `config.delegation`, and without `homeMarkdown` nothing to
`config.ui`, so a build that lacks either feature loads the config too during a rolling
update. A new `homeMarkdown` rolls the Pods, since the app reads the file once at start.
The templates make these refusals, and those of one replica on the embedded store, at
least one nameserver and HTTPS egress, a store egress under postgres, one Loom
credential, an image digest, alerts with an endpoint, and delegation with the bot's key,
the state key and `delegation.ingressFrom`, so `--skip-schema-validation` skips none of
them. The bounds and patterns of the other values, such as `replicas` at most 64, are in
`values.schema.json` alone. Its bound on `homeMarkdown`, 3,001 characters, leaves room
for a block scalar's final newline: the app refuses at start a text over 3,000
characters, past the space around it, or one that does not fit one message.

## Probes

The app writes `/run/chat-app/ready.json` after each readiness pass, every
`readiness.check_interval_s` (60 s by default), and removes it at start, so a container
restarted in its Pod fails the probes until its own first pass. The probes read it with
the standard library alone, without loading the app:

- readiness: the last pass passed and is at most two intervals old;
- liveness: a pass ran within five intervals;
- startup: liveness, allowed 30 failures 30 seconds apart.

A replica that is not ready still takes and stores its events; each question it picks
gets the unavailable sentence. The failing checks are the `failures` in the file, the
`readiness_changed` log line and the `loom_chat_app_not_ready{check}` series
([readiness](../../docs/operations/chat-app.md#readiness)).

The app's session protection capsule, `loom.session_protection_dir`, is on a volume of
its own: a 1 MiB memory-backed `emptyDir` at `/run/chat-app/session-protection`, so its
state never fills the status volume the probes read
([Loom](../../docs/operations/chat-app.md#loom)).

## Examples

`examples/embedded-values.yaml`, `examples/postgres-values.yaml` and
`examples/delegation-values.yaml`, Postgres mode with the consent callback behind an
Ingress, are the render inputs of the chart check, with placeholder images and addresses:

```bash
python3 -IBu chat_app/tools/chart_check.py     # helm and kubeconform
python3 -IBu chat_app/tools/rules_promtool.py  # helm and promtool
```

`examples/config.yaml` is a config in the shape the chart renders, which the image smoke
loads with `chat-app check-config`.
