# Chat app

This guide runs the chat app on its first chat platform: creating the platform app,
giving the chat app its credentials, installing it on Kubernetes, serving its consent
callback, choosing whom it answers, where and how much, checking what it posts, reading
its readiness and alerts, and answering an erasure request. The chat app answers direct
messages and mentions with Loom's assistant, acting for the person who asked. How it
works is in the [chat app architecture](../architecture/chat-app.md); every
configuration key is in its [README](../../chat_app/README.md).

## Loom

The chat app asks as its own subject, a bot (`loom.client_id` with `loom.key_file`) or a
token file, acting for each person by their verified email. Two steps on the Loom side
make each answer read only what that person may read:

1. List the chat app's subject in `LOOM_TRUSTED_CALLERS`
   ([configuration](../reference/configuration.md)). Loom honours
   `X-Loom-On-Behalf-Of` only from a subject listed there.
2. Register the chat app's bot with the `acting_for: strict` flag:
   `loom bot create --acting-for strict`, or `acting_for: strict` on
   `/v1/admin/bots.create` ([bot flags](../guides/tokens-and-grants.md#bot-flags)). A
   bot registered without it takes the flag through a replace (`--replace`), which
   ends its earlier tokens.

Without the flag, acting for a person is attribution: the ledger names the person, but
the answer reads what the bot reads, for everyone who can message the app. `/v1/whoami`
sent with the app's token and `X-Loom-On-Behalf-Of` reports `acting_for_mode: strict`
once both steps are done. Either way, Loom's ledger row of an answer names the person as
the subject and the chat app as the party that asked.

Without step 1 Loom ignores the acting-for header, and the app fails its
`not_trusted_caller` [readiness](#readiness) check, with or without
`identity.required_grant`: each person reads that the assistant is unavailable, the turn
settles with the reason `not_trusted_caller`, and the app logs a `not_ready_refusal`
error line naming the check.

Every answer request declares session protection (`X-Loom-Session-Protection`), which
Loom needs before an answer may cite an item read under a person's own token or one an
[audience admission](../architecture/security.md#per-item-content-under-an-audience-bound-to-a-bot)
admits. At start the app makes the capsule that records each answer Loom marks as
reading such items, in `loom.session_protection_dir`: an absolute directory that only the
app's user may read and no other application uses, `/run/chat-app/session-protection/v1`
by default. Replicas may share it. The chart mounts a 1 MiB memory-backed volume of its own at
`/run/chat-app/session-protection`, apart from the status volume the probes read. When
the capsule cannot be made there, answers go out undeclared and never cite such an item,
the app logs one `session_protection_unavailable` error, and readiness warns
`session_protection_unavailable` with the directory. An answer whose item the capsule
cannot record is withheld: the asker reads the unavailable sentence, the turn settles
with the reason `session_protection_unavailable`, the app logs the same error, and the
answers after it get a fresh capsule, or go out undeclared with the same warning when
none can be made. The readiness checks, the commands, the Home and feedback declare
nothing.

Loom marks every answer whose namespaces hold a source read per item, and each mark
appends two bytes to the capsule's state, as do a stopped answer and a response the SDK
could not read. Once that state passes 64 KiB the app makes a fresh capsule and removes
the old one after the last answer holding it, and its last one when it stops. Each
process holds a lock on its capsule, and at start the app removes the capsules whose
lock no running process holds, those earlier starts left, so the directory holds a few
capsules of at most about 64 KiB each. A capsule it cannot remove is logged as a
`session_protection_not_removed` warning with the error class. Should the directory fill all the same, the answer whose mark failed is
withheld, and with no room for a fresh capsule the answers after it go out undeclared,
with the readiness warning, until the app restarts.

## The platform app

1. Create the app from its manifest,
   `chat_app/loom_chat_app/adapters/slack/manifest.yaml`, in the platform's app
   settings ("from a manifest"). The manifest asks for exactly the scopes the adapter
   uses: `app_mentions:read`, `assistant:write`, `channels:history`, `channels:read`,
   `chat:write`, `files:write` (an answer's chart images), `groups:history`,
   `groups:read`, `im:history`, `im:read`, `mpim:read`, `reactions:write`, `users:read`
   and `users:read.email`. It subscribes to direct messages (`message.im`), mentions of
   the app (`app_mention`), a person stopping the app's session
   (`agent_session_stopped`), opening the app's Home tab (`app_home_opened`) and starting
   a conversation in the agent view (`assistant_thread_started`). It turns on the Home
   tab, the agent view, interactivity for the Stop button, the answer's buttons and the
   feedback dialog, and socket mode, so the chat app opens an outbound connection, and
   the clicks come over it: the app takes no inbound traffic from the platform. An
   installed app gets a scope the manifest adds only once it is installed again.
2. Install the app to the workspace and copy its bot token.
3. Create an app-level token with the `connections:write` scope, which opens the event
   connection.

Edit the manifest only together with the adapter: the chat app's tests fail when the
manifest asks for a scope the code does not use, or lacks one it does.

When an upgrade changes the manifest, install the app again from the new manifest
before you deploy the new build. A build whose scopes the installed app lacks refuses
every question it cannot check: without `im:read`, every direct message reads "I
couldn't check this conversation; please try again.", and each failed lookup logs a
`conversation_lookup_failed` warning whose `error` is `missing_scope`. Without another
scope, such as `channels:history` or `groups:history`, readiness fails
`missing_scope:<scope>` and every question, a mention in a channel included, gets the
unavailable note. The earlier build runs on the wider install unchanged, since it only
acknowledges the events it does not handle. While replicas of the previous build still
run, a Stop that reaches one of them, or that targets a turn one of them runs, is
ignored, and the answer posts. A build that posts chart images needs `files:write`:
install the app again from its manifest before you deploy it.

## Credentials

Each token is a file of its own, which the config names; the config itself holds no
secret. Both files must exist when the config loads, and a missing one refuses the
config with `missing_key` at `platform.credential_files.<name>`. The chat app reads them
once at start, so a rotated platform token takes a restart.

```yaml
platform:
  adapter: slack
  credential_files:
    bot_token: /run/secrets/chat-bot-token
    app_token: /run/secrets/chat-app-token
ui:
  help_pointer: "#help"
```

`ui.help_pointer` says where a person gets help: a channel, a link or a team, on one
line of at most 200 characters, with no end mark of its own. A note the person cannot
act on alone, such as the one for a person the platform has no verified email for, ends
with "For help: `<pointer>`.". Empty, the default, leaves the sentence out.

## Install on Kubernetes

The [chart](../../chat_app/chart/README.md) in `chat_app/chart` runs the image
`chat_app/Dockerfile` builds, as an `@sha256:` reference.

1. Register the app's bot with `viewer` on each namespace answers read, the home
   namespace first, acting for a person strictly:

   ```bash
   loom bot create --name chat-app --org acme --namespace-role handbook=viewer \
     --namespace-role policies=viewer --generate-key chat-app.pem --acting-for strict
   ```

2. Add its subject, `sa:chat-app`, to `LOOM_TRUSTED_CALLERS` on the Loom server.
3. Create the platform app from its manifest ([the platform app](#the-platform-app)).
4. Create the Secrets the values name, then install the chart:

   ```bash
   kubectl -n chat create secret generic chat-app-loom-key --from-file=key.pem=chat-app.pem
   kubectl -n chat create secret generic chat-app-platform \
     --from-file=bot-token=bot-token.txt --from-file=app-token=app-token.txt
   helm install loom-chat-app chat_app/chart -n chat -f values.yaml
   ```

   `values.yaml` sets the image, `config` (the app's config file), the Secrets' names
   and the egress: the resolvers, HTTPS to the platform's API, to its file upload host,
   where chart images go, and to Loom, and in Postgres mode the database. `config`
   names the bot and the namespaces it was registered on, the home namespace first:

   ```yaml
   config:
     loom:
       url: https://loom.example.com
       org: acme
       namespace: handbook
       namespaces: [policies]
       client_id: chat-app
     platform:
       adapter: slack
     identity:
       email_domains: [example.com]
   ```

   `chat_app/chart/examples/` holds one values file per store mode, and one with
   [consented delegation](#consented-delegation).

5. As a platform admin, open the dashboard's Users → Bots: the bot shows each namespace
   of its ceiling at `viewer` and acts for a person strictly. The Pod turns ready once
   every [readiness](#readiness) check passes.

## Consented delegation

A person can let the app's bot read as them. They approve the bot on Loom's consent page,
which sends their browser to the bot's redirect URI with a code and the state the app
signed for the link. With `delegation.enabled` the app serves that URI: the callback
checks the state, redeems the code with the bot's key and keeps the person's refresh
grant in the store, where every replica finds it and a restart keeps it. A grant reads
nothing on its own: each exchange also proves the bot's key.

1. Register the bot with `--delegation consented` and the callback's address as a
   redirect URI ([bots that read as a person](sso.md#bots-that-read-as-a-person)). For a
   bot already registered, `loom bot create --replace` takes the full flag set, so keep
   every flag of its registration, `--acting-for strict` included.
2. Create the key that signs each consent link's state, 32 bytes or more:

   ```bash
   openssl rand -base64 48 > state-key
   kubectl -n chat create secret generic chat-app-state-key --from-file=state-key=state-key
   ```

3. Turn delegation on in the values. The bot signs in with its key (`secrets.loomKey`):

   ```yaml
   config:
     delegation:
       return_url: https://chat.example.com/delegation/callback
   secrets:
     loomKey: { name: chat-app-loom-key, key: key.pem }
     stateKey: { name: chat-app-state-key, key: state-key }
   delegation:
     enabled: true
     ingressFrom:
       - namespaceSelector:
           matchLabels: { kubernetes.io/metadata.name: ingress }
     ingress:
       enabled: true
       className: nginx
       host: chat.example.com
       tls: [{ hosts: [chat.example.com], secretName: chat-app-tls }]
   ```

4. Confirm that the readiness report no longer warns `delegation_unregistered`
   ([readiness](#readiness)): each pass reads the bot's registration from Loom.

The chart then sets `delegation.enabled` and `delegation.state_key_file` in the config,
opens the container's `callback` port (`delegation.callback.port`, 8080 by default),
puts a Service (`delegation.service`) in front of it and, with
`delegation.ingress.enabled`, an Ingress that routes the callback's path alone. Its
NetworkPolicy admits TCP to that port from the `delegation.ingressFrom` peers and to no
other. `chat_app/chart/examples/delegation-values.yaml` holds a whole values file.

`delegation.return_url` is one of the bot's redirect URIs exactly as registered: https,
at most 512 characters, with no fragment, no user name and no white space. Loom compares
the two as text. Its path is `delegation.callback.path` (`/delegation/callback` by
default), and the config refuses any other with `invalid_value` at
`delegation.callback.path`. The config is refused with `delegation_needs_key` under
`loom.token_file`, and with `delegation_return_url_required` or
`delegation_state_key_required` when either key is missing. The sources command is the
way to a fresh consent link (see [Commands and Home](#commands-and-home)), so a config
that turns delegation on with `ui.commands.sources: ""` is refused with
`delegation_needs_sources_command` at `ui.commands.sources`. The state key is read at
use, so a rotated key ends the links signed with the old one; `serve` reads it once
before it binds the callback, and refuses one it cannot read (`unreadable`) or one
under 32 bytes (`invalid_value`) at `delegation.state_key_file`.

The callback answers `GET` on its path alone, and 404 to any other method or path. Each
answer is a static page of one sentence, never cached or sent on as a referrer:

| The person reads                                                                                           | When                                                                                                             |
| ---------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| "Done. The app can now read as you in your direct messages with it. You can close this tab and ask again." | Loom redeemed the code, and the grant is stored                                                                  |
| "This link has expired. Send "_word_" to the app in a direct message for a new link."                      | the state is not one the app signed within the hour, no link is pending for the person, or Loom refused the code |
| "Permission was not given. The app still cannot read as you."                                              | the person denied the bot, or the address carries no code                                                        |
| "Loom is not reachable; try the link again in a minute."                                                   | Loom's token endpoint did not answer                                                                             |
| "The app could not finish this; try the link again in a minute."                                           | the store or the state key could not be read                                                                     |

Each answer logs `delegation_callback` with its outcome, `granted`, `expired`,
`not_given`, `unreachable` or `unavailable`, and for the last two the error class. No log
line holds the address's query, the code, the state or the grant. The daily sweep deletes
a PKCE verifier no consent link has used for a day: each link lives an hour at most.

### Direct messages that read as the asker

In a person's direct conversation with the app, while the last readiness pass found
delegation ready, the app first asks for a token that reads as the asker: the SDK
exchanges their stored grant, or with none a person assertion, which an org admin's
group consent answers, each with a proof of the bot's key. With a token, the answer
reads under it with no acting-for header, so it reads what the person reads. Each
replica keeps a person's token while it has 30 seconds left, so most questions make no
exchange. A token Loom refuses with 401 before the answer starts is exchanged once more
and the question sent again; a second refusal ends the turn as any refusal does: the
asker reads Loom's next step, such as "The delegation ended; the person grants it
again.", or the unavailable sentence when Loom sends none. Within one attempt, a question sent under the person's token is never sent
again acting for them. A later attempt of the turn, after a cut stream, asks for the
token again and reads acting for them when none comes, which reads less; the turn key
replays no answer.

Without a token the answer reads acting for the asker, and after it the asker gets
Loom's consent link: "To include documents you can open but this app cannot, let it read as
you here: _link_. The link works for a short time; send "_word_" here for a new one. The app
reads as you only in this conversation, and you can revoke this in Loom under Settings →
Connected accounts → Bots that read as you." _word_ is `ui.commands.sources`, the
command that shows a fresh link at any time; the expired callback page names it too.
A consent that ends soon gets "Your permission for the app to read as you ends soon.
Renew it: _link_". Each line is a normal message in the asker's direct
conversation with the app, never an ephemeral one, and goes to a person at most once
per `delegation.prompt_interval_days` (7 by default), whichever replica answers. Within
the interval the app makes no `delegation.consent_link` call, which Loom records; a link
Loom signs into its refusal of the exchange is not sent either. A post the
platform refuses for now, such as at a rate limit, does not count, and the next answer
sends the line; any other refusal counts. Either logs a `private_line_failed` warning
with the platform's error code. A link that is not https with a host and no user name is
not sent (`private_line_link_refused`). An exchange that fails, or takes over 5 seconds,
reads acting for the asker and logs a `delegation_unavailable` warning with the error
class alone. A question in a channel never reads as one person and gets no line,
whatever that person consented to.

With delegation on, `loom.chat_app.delegation{outcome}` counts each attempt at a
person's direct-message question, so a retried turn once per attempt, by how it read:
`delegated`, `consent_needed`, `unavailable`, or `not_ready` while readiness finds
delegation not ready. With delegation off it counts nothing.
`loom.chat_app.private_lines{kind}` counts the `consent`, `renewal` and `connect` lines
sent.

### Sources the asker could connect

An observed source reads each item through the connected accounts of the people who
present to it, so an answer under a person's token reads its items only once they
present. After a direct-message answer that read under the asker's token, the app lists
the observed sources the asker could present to (`knowledge.source.list` with
`presentable: true`, under that token and declaring session protection) and sends one
line for each source on a collection the answer read that they have not presented to:
"You can let Loom read _source_ as you, so answers here include what you can open there:
_link_". A person who presented and waits for the source to list them gets none. The
link is the dashboard's Settings → Connected accounts page for the source's kind, under
`ui.dashboard_url`; without it, or with an address that is not https, the line says
"Open Settings → Connected accounts in Loom." instead. Each line is a normal message in
the asker's direct conversation and goes at most once per source per
`delegation.prompt_interval_days`. At most two go after one answer, in name order; the
rest wait, unclaimed, for a later answer, as they do after a line the platform refused.
An asker without consent gets none, since presenting changes nothing the app reads for
them, and a channel's answer gets none. A line names the source only, never what it
holds. The listing goes once, with no retry, and waits at most 5 seconds, since the
asker already has the answer. A listing that fails or answers late logs a
`presentable_unavailable` warning with the error class and sends nothing, and a Loom that
does not list by presenter sends none.

## Whom it answers

```yaml
identity:
  email_domains: [example.com, .corp.example.com]
  required_grant: true
  unmapped: refuse
  automations: [B0123456789]
```

The app asks Loom acting for a person only when the platform confirmed their email and
its domain is one of `identity.email_domains` (an entry that starts with a dot also
takes its subdomains). Under `unmapped: refuse`, the default, the list is required: a
config without it is refused with `email_domains_empty`. Before anything reaches Loom
the app refuses, telling the asker privately:

| The asker reads                                                          | When                                                                   |
| ------------------------------------------------------------------------ | ---------------------------------------------------------------------- |
| "I can't tell who you are, so I can't answer."                           | no confirmed email in the domains, under `unmapped: refuse`            |
| "Your account can't use this app."                                       | the platform deactivated them, or Loom refuses to act for them         |
| "I can't answer guests of this workspace."                               | they are a guest of the workspace                                      |
| "You don't have access to any source I answer from yet; ask for access." | Loom says they hold no grant of their own (`required_grant`)           |
| "I answer in direct messages."                                           | a direct conversation of several people                                |
| "I don't answer in conversations shared with other organisations."       | a conversation shared with, or pending to, another organisation        |
| "I couldn't check this conversation; please try again."                  | a lookup of the conversation or its members failed, or it has too many |

The sentences a person cannot act on alone end with "For help: `<pointer>`.".

- `required_grant: true`, the default, answers a person only once Loom confirms they
  hold a grant of their own on a namespace of the app's token, so a person who reaches
  the sources only through everyone's access is told to ask for access. Turn it off to
  answer anyone Loom acts for.
- `unmapped: service` answers a person the app cannot map as the app itself, naming
  their platform id to Loom in `X-Loom-Unmapped-Person`. `chat-app serve` refuses to
  start under it, with `unmapped_service_refused`, while Loom records each read with its
  person (`audit_reads_required` other than `off`) or while a namespace the app answers
  from is open neither to everyone nor to the public: those answers would reach people
  no grant admits. The reason `not_trusted_caller` says Loom reported no namespace at
  all: list the app's subject in `LOOM_TRUSTED_CALLERS`, or upgrade Loom.
- `automations` lists the platform bot ids whose posts are answered, as the app itself.
  Every other bot's post is ignored.

## Where it answers

A mention in a channel is answered under the channel's audience: the answer cites only
what everyone the audience names may read, as well as the asker.

```yaml
identity:
  owner_contact: U0123456789
audience:
  workspace: everyone
  private: asker
  map:
    C0123456789: group:eng
```

- `audience.workspace` is the audience of a public channel: `everyone`, the default,
  is every member of the org. `public` is the audience of readers outside the org and
  leaves out every internal source, so readiness warns `audience_workspace_public`.
- `audience.map` lists private channels answered under a group, by conversation id.
  Before it answers there, the app checks that every member of the channel, by
  verified email, is in the group; register the bot with each group it checks:
  `loom bot create ... --audience-groups group:eng`. A channel with a member outside
  the group, or whose check fails, falls to `audience.private`, and counts
  `loom.chat_app.audience_map_fallback`. A public channel in the map is answered under
  `audience.workspace`, and the owner is told to remove the entry.
- `audience.private` is every other private channel's: `asker`, the default, sends the
  answer to the asker alone in a direct message, with a line only they see in the
  channel, "I sent you the answer in a direct message.". A channel with a guest is
  always answered that way.
- A group `audience.workspace` or `audience.private` names should hold every full member
  of the workspace. One replica counts the members outside it every
  `audience.group_check_s` (an hour by default); while anyone is outside, before the
  first count, or once the last count is two periods old with no count running, or one
  failed since, a private channel answers the asker alone and a public one reads under
  `everyone`. `audience.public_while_incomplete: keep` reads a public channel under the
  group even then, which widens what its answers may cite to the group's reach. A count
  makes one membership check every 3 seconds after its first 20, 9 to 18 for each
  person outside, so a large workspace takes minutes to count and leaves the turns most
  of the bot's checks.
- `identity.owner_contact`, the platform user id of the app's owner, is required once an
  audience names a group. The owner gets a direct message, once per cause, for a public
  channel in the map, for a group with members outside it, for a group whose latest
  count failed, with the reason (`group_not_registered` names a bot not registered for
  it, `count_overdue` a group with no count succeeding for two periods and none
  running), and for Loom refusing answers as misconfigured.

The app reads a conversation's members on a mention in a public channel, a mapped one,
or any private one when `audience.private` names an audience, and reads at most 20,000
of them: a question in a larger conversation gets "I couldn't check this conversation;
please try again." and logs `members_lookup_failed` with `too_many_members`, or
`membership_check_failed` in a mapped private channel. A person's guest, deactivated and
email flags come from the workspace's directory, which each replica reads every
`audience.group_check_s` and serves for up to two periods. It reads a directory of at
most 200,000 people: past that the read logs `directory_read_failed` with
`too_many_people` and is tried again a period later, no group is ever counted, and the
groups' answers narrow as for a group with someone outside; a read that lists no one
logs it with `no_people` and is tried again a minute later. The `slack` adapter reads
1,000 people a call, and the platform allows that call about 20 times a minute for the
app in a workspace, shared by every replica: 200,000 people take one replica's read 10
minutes, so keep `audience.group_check_s` above that times the replicas. While no directory
serves (past that bound, before a replica's first read lands, or after two periods of
failed reads), a question looks up at most 32 members one by one, once it waited up to
30 seconds for a read in flight: a question in a larger conversation whose members are
read gets "I couldn't check this conversation; please try again." and logs
`members_lookup_failed`, or `membership_check_failed` in a mapped private channel, with
`directory_unread`, since each lookup spends the platform
budget every asker's own check needs. A listed automation asking where the answer would
go to the asker alone gets no answer: a bot cannot be sent a direct message, and the
turn settles `skipped` with the reason `automation_restricted`.

The app refuses at load an audience that names a person, `user:<person>`
(`audience_names_person`), since every member of the conversation reads the answer,
`audience.map` entries that are not groups (`audience_map_not_group`), a conversation
listed twice (`audience_map_duplicate`) and `@me` in `loom.namespaces`
(`personal_namespace`). When Loom leaves out sources the asker may read because
the audience may not, the asker alone reads "Some sources you can read were left out
because not everyone here can read them. Ask me in a direct message to include them.".

## How much it answers

```yaml
limits:
  inflight_per_replica: 8
  queue_wait_s: 30
  per_person:
    questions: 6
    window_s: 60
ui:
  marks:
    limited: hourglass
```

- `inflight_per_replica` answers run at once on each replica. A question beyond them
  waits in the store for any replica with a free slot, up to `queue_wait_s` seconds;
  past that the asker reads "I'm busy right now; try again in a minute.", and the
  question is not answered later. A Loom that answers `OVERLOADED` sends the question
  back to wait for as long as Loom asks, within the same wait.
- `per_person` lets one person ask `questions` questions in `window_s` seconds. The
  first question past it reads "You can ask 6 questions every 60 seconds. Ask this one
  again in a moment." and gets the `ui.marks.limited` reaction; a later one in the
  window only the reaction. Neither is answered later.
- A question over 20,000 characters reads "Your message is over 20,000 characters; send
  the relevant part."
- A question that is only the app's mention reads "Write your question in the same
  message as the mention." and Loom is not asked.

## Follow-ups in a thread

```yaml
threads:
  history_messages: 50
  dm_message_cap: 50
ui:
  late_reply_after_s: 60
  edit_window_s: 240
```

- A reply in a thread sends the thread's newest `history_messages` messages before it,
  each labelled with who said it; 50, the most Loom takes, is also the most the config
  accepts (`history_messages_over_cap` at load). The app reads the thread from the
  platform for each question and keeps none of it.
- In a direct conversation, the question after `dm_message_cap` (1 to 500) messages of
  people in one thread reads "This chat is long; start a new chat to ask more." and
  Loom is not asked; `loom.chat_app.dm_cap` counts them.
- A question sent while the asker's earlier one in the thread is answered reads "I'll
  answer this after the current question." and is answered after it.
- An answer posted more than `late_reply_after_s` seconds (10 to 3,600) after its
  question starts with how many messages were posted since, such as "3 messages were
  posted since you asked." For a question asked by an edit, both count from the edit.
- In a direct conversation every message asks, so an edit asks nothing more: an edit
  that adds the app's mention within `edit_window_s` seconds (10 to 3,600) of sending
  the message asks it only when the message itself never reached the app, and then
  once. In a channel an edit asks nothing: the app subscribes to mentions there, and the
  platform sends none for an edit.
- An answer that goes to the asker's direct conversation starts with their question and
  a link to it, and a reply under it there is a follow-up of that question.

## What the asker sees while it answers

```yaml
ui:
  stop_button: true
  marks:
    start: eyes
    done: white_check_mark
    failed: x
```

Once a question passes its checks it gets the `ui.marks.start` reaction, the platform
shows the app working in the question's thread where it can, and a progress message in
the thread names what the answer is doing, with a Stop button under `ui.stop_button`.
When the answer goes to the asker alone, the reaction is all the conversation shows, and
the progress message is in the asker's direct conversation with the app. When the turn
ends, the progress message is deleted, the platform's working status cleared and the
reaction replaced by `ui.marks.done` (answered or stopped) or `ui.marks.failed`. Since
one reaction replaces another, the app refuses a config in which `ui.marks.start`,
`done` and `failed` do not name three different reactions (`marks_not_distinct`).

Each of these keys has its default, so the config may leave them out. A replica refuses
a config naming a key its build does not know (`unknown_key`): set `ui.stop_button` or
`ui.marks.start`, `done` or `failed` only once no replica of the previous build runs, as
one restarting mid-rollout would refuse the config, and take them out of the config
before rolling back to that build.

Only the asker's Stop stops an answer: within 2 seconds the app posts "Stopped." and the
answer is not posted. Anyone else's click gets "Only the person who asked can stop this
answer.", which only they see. `loom.chat_app.stops{source,result}` counts the Stops,
and `loom.chat_app.first_signal{surface}` the seconds from the app taking a question to
its reaction.

### A mark that stays

A reaction, progress message or working status the platform refused to clear is tried
again by a sweep on every replica, with a growing wait, for about two hours;
`loom.chat_app.unsettled_marks{result}` counts each try. `abandoned` counts a turn whose
signal the app gave up on: the platform kept refusing the call, so remove the reaction
or the message by hand. A rise in `retry` with the `settle_failed` log lines' `error`
names why, such as a missing scope after an upgrade (install the app again from the
current manifest). `loom.chat_app.progress_updates_dropped` counts the progress updates
the platform refused or asked the app to wait for; the answer itself never waits on
them.

## What an answer shows

```yaml
ui:
  docs_base_url: https://docs.example.com/loom
  dashboard_url: https://loom.example.com
  show_statements: false
  owner_line: true
  cost_footer: false
  help_pointer: "#help"
```

An answer's Markdown shows in the platform's own blocks, its tables as tables where the
platform has them, in at most four messages. A longer answer leaves out the end of its
text, says how many characters it left out and, with `ui.dashboard_url`, links to the
answer's run in the dashboard; `loom.chat_app.renderer_omissions{kind="answer_cut"}`
counts these. `kind="block_cut"` counts the messages whose text a platform block cut
after the answer was split to fit, which drops text with no note: a value above zero is
a bug in the splitter, worth reporting. A link in the answer stays a link only to the
host of a source Loom verified, `ui.docs_base_url` or `ui.dashboard_url`; any other
shows its address as code.

Each source the answer cites and Loom verified gets a number in the text and a line
under `Sources`:

- `ui.docs_base_url`, such as `https://docs.example.com/loom`: a page of Loom's
  documentation links to its page there. Empty, the default, shows it with no link.
- `ui.dashboard_url`, such as `https://loom.example.com`: a document with no link of its
  own links to its page in the dashboard's library. Empty, the default, shows "(no
  link)".
- `ui.show_statements`: a statement the answer ran shows as written, with a comment line
  per document set it read. Off, the default, it shows as the sentence of what it
  counted, such as `Counted documents mentioning "freeze" [2]`.
- `ui.owner_line`: an answer that found nothing names who maintains what it drew on, the
  steward of its first cited document or else of the home namespace, read with
  `stewardship.get` acting for the asker. On by default; a read that fails or takes over
  2 seconds shows "No one was notified." and logs `owner_line`.
- `ui.cost_footer`: each answer ends with how long it took and what it cost. Off by
  default.
- `ui.help_pointer`: an answer that found nothing ends with "For help: `<pointer>`.".

Both URLs must be http or https with no user name, query, fragment or white space, or
the config is refused with `invalid_value`; a trailing `/` is dropped. A replica of the
previous build refuses a config naming `ui.docs_base_url`, `ui.dashboard_url`,
`ui.show_statements`, `ui.owner_line` or `ui.cost_footer` (`unknown_key`): set them only
once no replica of that build runs, and take them out of the config before rolling back
to it.

### Charts, feedback and Delete

```yaml
charts:
  enabled: true
feedback:
  enabled: true
```

- `charts.enabled`: each chart Loom drew for an answer posts right after it as an image,
  drawn by the app from the chart's own values, with alt text that names the chart.
  Off, each chart posts as a table of its first 20 rows. A chart the app cannot check,
  draw within 5 seconds or upload posts its rows too, and a chart Loom left out adds a
  line to the answer saying why. The app draws at most 8 series in one chart, one
  colour each; a chart over more, which Loom allows while
  `LOOM_ASSISTANT_CHART_MAX_SERIES` is above 8, posts as rows in chat and draws in the
  dashboard. On by default.
- `feedback.enabled`: an answer offers thumbs up and down. A vote is recorded in Loom
  as the voter's label of the answer's run (`correct`; a thumbs-down records `unsure`
  and opens a dialog offering `wrong` or `partly_correct` and a note), so it shows on
  the run in the dashboard. Only a person the app maps to Loom may vote. On by default.

Every answer carries Delete, which only the asker or a workspace admin may use: it
deletes the answer's messages and its charts for everyone in the conversation. Once the
turn's row passed `store.retention_days`, only an admin may, and only the clicked message
goes.

A vote that a Loom without labels cannot take is kept in the app's store instead: one
value per run and voter, under the voter's platform member id, never a note, deleted
after `store.retention_days` or by [`chat-app forget`](#erasure-requests).
`loom.chat_app.answer_feedback{value}` counts the votes,
`loom.chat_app.deletions{result}` the clicks on Delete, and
`loom.chat_app.chart_fallbacks{reason}` the charts posted as rows: a rise in `upload`
says the platform refuses or fails the app's uploads, or the egress does not reach its
file upload host, which the log line `chart_upload_failed` then names as `unreachable`.
A missing `files:write` shows instead as readiness failing with
`missing_scope:files:write`, and no question is answered.

## Commands and Home

```yaml
ui:
  commands:
    help: help
    sources: sources
    status: status
  suggested_prompts:
    - title: Deploys
      message: When are deploys frozen?
```

A direct message that holds one command word alone, in any case, gets the app's own
reply, with no model call. Like a question it passes every check first and counts
against `limits.per_person`, and a replica that is not ready answers it with the
unavailable note. A message with more text, or the word in a channel mention, is a
question, and a direct conversation of several people refuses the word as it refuses a
question. `loom.chat_app.answers{outcome="command"}` counts the commands, by command as
the reason.

- `help` replies with the welcome text, the command words that are on, and
  `ui.help_pointer`.
- `sources` lists the sources the asker can search, read with `knowledge.catalog` acting
  for them: the first 20, each with the first sentence of its description, and how many
  more, with the address in `ui.dashboard_url` when it is set. Under them it lists the
  public channels the asker is in that wait for an admin's confirmation before Loom
  reads them, with how many days each has waited, or no age when Loom did not record
  when the wait began; a channel whose membership the platform does not answer is left
  out until it does. A person Loom does not let read the home namespace has no source
  to list. A second message then lists, under "Sources you can connect", the observed
  sources the person could present their own account to, each with the dashboard's
  Connected accounts page, then whether the app may read as them: until when their
  consent lasts, or a fresh consent link, or why it cannot read as them in this
  deployment, or that their permission could not be checked. With their consent the
  list reads under their token, and each source shows "connected", once they presented,
  or "not connected". Without it the list reads acting for them, which lists the sources
  on collections both the app and they read and tells no presenter state, so each source
  shows its name and kind alone. A list Loom did not answer says so, and a Loom that
  does not list by presenter leaves the message out. Each person's list is kept for 10
  minutes, as their sources are.
- `status` says "Answering normally.", "Answers are slow right now." while a question
  has waited for a slot over half of `limits.queue_wait_s` or Loom refused a request of
  the replica for want of room in the last 5 minutes, or "Answers are unavailable right
  now.", then the namespaces the asker's sources are in. A follow-up waiting for the
  asker's earlier answer in its thread is not waiting for a slot.

A person Loom refuses to act for, revoked or deprovisioned, reads "Your account can't
use this app." in reply to `sources` or `status`, as in reply to a question.

Each word is one word of at most 32 characters, and `""` turns its command off; a word
with a space is refused with `command_word_space`, and two commands with one word with
`command_word_duplicate`.

Opening the app's Home shows the welcome text and the person's sources as `sources`
lists them; a person the app does not answer reads why instead, as a question of theirs
would, and a replica that is not ready, or a catalogue Loom did not answer, says so. A
bot gets no Home. `loom.chat_app.home_views{result}` counts the views: `published`,
`refused`, `unavailable`, or `failed` when Loom or the platform did not answer. A Home
whose person Loom could not confirm logs a `grant_check_failed` warning with the reason,
since it is not tried again as a question is, and an error line when Loom refused the
app's own setup, as a question does. A person starting a conversation with the app in the
agent view gets `ui.suggested_prompts`, at most four, each a title of at most 40
characters and a message of at most 300, and the welcome text, once per conversation.
The prompts and the welcome ask Loom nothing.

The welcome text is `ui.home_markdown_file`, read once at start: Markdown, UTF-8, at
most 3,000 characters, its links kept. Without it the app says "Ask me about your
organisation's sources. I answer with dated citations." The help command posts the text
in one message with one line more, so it holds one block fewer than a message of the
platform takes, 49 paragraphs, headings, lists, quotes and the like on the first
platform, each within the platform's characters a block and all of them, with that
line, within its characters a message (3,000 and 12,000 there), and at most one table, of
at most 20 rows and 20 columns there. A file that cannot be read is refused with
`home_markdown_unreadable`, a longer one, or one that does not fit one message, with
`home_markdown_too_long`.

With the chart, the values' `homeMarkdown` holds the text: the chart mounts it beside
the config file, sets `ui.home_markdown_file` to it, and refuses a `config` that sets
the key. A new text rolls the Pods.

```yaml
homeMarkdown: |
  Ask me about the **handbook** and the runbooks. I answer with dated citations.
```

A replica of the previous build refuses a config naming `ui.commands`,
`ui.suggested_prompts` or `ui.home_markdown_file` (`unknown_key`), and so the config the
chart writes for `homeMarkdown`: set them only once no replica of that build runs, and
take them out before rolling back to it.

A replica keeps each person's sources for 10 minutes and never shows them to anyone
else, so a source a person gains or loses, or a channel an admin confirms, shows within
10 minutes. `chat-app forget` runs as a process of its own and cannot clear what a
serving replica keeps: those views end within the same 10 minutes.

The app needs `assistant:write` for the agent view: install the app again from the
current manifest before the build rolls out ([the platform app](#the-platform-app)). A
build whose install lacks it fails readiness with `missing_scope:assistant:write`.

## Checking what it posts

`chat-app preview` prints the payload the adapter posts for an entry of the message
inventory, with the entry's example or the values given, and needs no credential and no
network call:

```bash
chat-app preview answer --adapter slack --var 'answer=Deploys freeze on Fridays [doc:calendar.md].'
chat-app --config /etc/loom-chat-app/config.yaml preview unmapped
```

Without `--adapter` it uses the config's adapter. An unknown adapter, entry or var exits 1.
The answer prints as `{"parts": [...]}`, one payload per message, its marker numbered
against the example's one cited document.

## Readiness

Every `readiness.check_interval_s` (60 seconds by default) each replica runs the checks
below, each within 5 seconds; a check that errors or runs out of time fails. While any
check fails, or the last pass is over two intervals old, the replica is not ready: every
question it picks gets "The assistant is unavailable right now; try again in a minute."
with its request id, settles with the first failing check as its reason, and logs a
`not_ready_refusal` error line naming the checks. Events are still stored and
acknowledged, but their questions are refused the same way and not answered later: the
asker asks again once the replica is ready. A change logs `readiness_changed` with the
failing checks, each followed after a colon by what it points at where there is one (the
namespace, the field or the reason, as in `namespace_unreachable:policies`). The status
file (`readiness.status_file`) holds the check names for the probes, and
`loom_chat_app_not_ready{check}` reads 1 for each.

| Check                          | Fails when                                                                                                    | Fix                                                                                      |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| `platform_disconnected`        | at a pass, the platform's event connection has been down for over 10 seconds                                  | the app-level token; the egress to the platform                                          |
| `loom_not_ready`               | Loom's `/v1/health/ready` does not answer 200                                                                 | Loom itself; the egress to Loom                                                          |
| `store_unreachable`            | the store does not answer a query                                                                             | the database, its DSN file and the egress to it; in embedded mode, the claim             |
| `token_invalid`                | Loom refuses the app's token                                                                                  | the key or the token file; a disabled or replaced bot                                    |
| `token_not_viewer`             | the token holds a role other than `viewer`                                                                    | register the bot with `viewer` on each namespace                                         |
| `namespace_unreachable`        | the token does not reach `loom.namespace` or a namespace of `loom.namespaces`                                 | add the namespace the log line names to the bot, or remove it from the config            |
| `not_trusted_caller`           | Loom ignores the app's acting-for header                                                                      | add `sa:<client_id>` to `LOOM_TRUSTED_CALLERS`                                           |
| `acting_for_not_strict`        | Loom acts for a person by attribution, and a namespace answers read is not open to everyone                   | replace the bot with `--acting-for strict`                                               |
| `required_grant_unsatisfiable` | under `identity.required_grant`, no person or group holds a grant on a namespace answers read                 | grant people on a namespace, or turn `required_grant` off                                |
| `ceiling_not_answer_set`       | under `identity.required_grant`, the token reaches a namespace answers do not read                            | remove the namespace the log line names from the bot, or add it to `loom.namespaces`     |
| `token_expiring`               | the token in hand ends within `readiness.token_min_left_s` (900 seconds by default)                           | the process renewing the token file; with a key, the bot's key and Loom's token endpoint |
| `missing_scope:<scope>`        | the platform app was not granted a scope the adapter uses                                                     | install the app again from the current manifest                                          |
| `contract_too_old`             | Loom does not serve a field the app sends or reads, which the log line names                                  | upgrade Loom; during its rolling upgrade the check may come and go                       |
| `embedded_store_taken`         | another process holds the embedded store's file                                                               | stop the other replica: the embedded store serves one                                    |
| `unmapped_service_refused`     | under `identity.unmapped: service`, Loom's answers say the app cannot serve it safely; the log line names why | as for the same refusal at start ([whom it answers](#whom-it-answers))                   |
| `readiness_stale`              | no pass completed within two intervals                                                                        | the replica's `readiness_error` log lines                                                |
| `<check>:unread`               | Loom or the platform failed the check's read, or gave no answer in 5 s; the status file names the check       | what stopped the read, often the cause of `loom_not_ready` at the same pass              |

With a bot key the app renews its token 60 seconds before `token_min_left_s`, so
`token_expiring` fails only while renewal keeps failing. The SDK renews a token halfway
through its life at the latest and a bot's token lives an hour, so with a key
`token_min_left_s` is at most 1740; a higher one is refused at load. A bot whose
`max_access_token_s` is under twice `token_min_left_s` plus 60 seconds (1920 at the
defaults) has its token renewed later than that, and `token_expiring` fails for part of
each token's life: raise the bot's maximum. With `loom.token_file`, the app also logs a
`token_expires_in_days` warning once a day while the token ends within
`readiness.token_warn_days` (14 by default): the process that renews the file may have
stopped. The checks read Loom acting for `identity.canary_subject`, by default
`canary@chat-app.invalid`, a subject no person holds; a canary in one of
`identity.email_domains` is refused with `canary_is_person`.

A pass also carries warnings, which leave the replica ready:
`audience_workspace_public`, `audience_map_public` with the public channel's id, and
`audience_group_incomplete` with the group and how many full members are outside it
(`50+` past 50), or `unchecked` when its latest count failed, such as for a bot not
registered for the group, or none succeeded for two periods and none runs. A failed
count's reason is in its `group_check_failed` log line and the owner's alert; the last
count is used until it is two periods old.
`loom_chat_app_readiness_warnings{warning}` reads 1 for each, and
`loom_chat_app_audience_group_outside_members{group}` the count the answers use: 1 while
the group is unchecked, as they then count it.

Under `delegation.enabled`, `delegation_unregistered` says why direct messages cannot
read as their askers, each of whom then reads acting for them: `server_too_old`, a Loom
that does not report the bot's registration; `unread`, the registration could not be
read; `disabled`, the deployment cannot issue consent links, as
`LOOM_AUTH_DELEGATION_ENABLED` is off or no public address names the consent page
(`LOOM_OAUTH_ISSUER` or `LOOM_PUBLIC_BASE_URL`, or the org's own host);
`not_registered`, the bot is not registered with `--delegation consented`; or
`return_url_not_registered`, no redirect URI of the bot is `delegation.return_url` as
written ([consented delegation](#consented-delegation)).
`session_protection_unavailable`, with the directory, says the capsule could not be made
in `loom.session_protection_dir`, so answers never cite an item read under a person's own
token or admitted for an audience ([Loom](#loom)): name a directory the app's user owns
or may create, which no other user may read.

## Alerts

With `alerts.prometheusRule.enabled` and `telemetry.otlpEndpoint` set, the chart ships two
rules for the Prometheus Operator, each with a runbook:
[`LoomChatAppDeadLetters`](alerts.md#loomchatappdeadletters), any turn left dead, and
[`LoomChatAppNotReady`](alerts.md#loomchatappnotready), a failing readiness check for 5
minutes or a release that exports nothing. The app exports its metrics over OTLP/HTTP,
and Prometheus's OTLP receiver stores them under the job
`loom/<telemetry.service_name>`, which the chart sets to the release's full name.

Alert too on `loom.chat_app.misconfigured_turns{reason}`. It counts each turn Loom refused
as misconfigured, such as a token Loom will not let act for a person, or a person Loom
cannot resolve. The asker's note says the team has been told; this counter is how the
team is told. With `identity.owner_contact` set, the owner also gets a direct message
the first time each reason comes since an answer was posted. Alert too on any
`grant_check_failed` error line: Loom refused the app's own setup, and every mapped
person is refused. Its reason names why:
`not_trusted_caller` (Loom does not list the app's subject as a trusted caller),
`whoami_refused` (Loom refuses the acting-for header from the app's token, such as a
strict caller's delegated token), `not_authenticated` (Loom refuses the app's token),
`contract_too_old` (Loom sends no `holds_own_grant`), or the code of a failure asking
again cannot change, such as `auth_invalid` when Loom refuses the app's token or the
bot's key.

`loom.chat_app.refusals{reason}` counts the turns refused for their conversation, their
person, their question or a limit; a rise in `queue_wait` or `per_person` says the limits
are too tight for the traffic, and `loom.chat_app.queued` with `loom.chat_app.in_flight`
show how full the slots are. `loom.chat_app.audience_mismatch` counts answers not posted because Loom
did not read them for the audience the app sent, as from a Loom too old to read one:
upgrade Loom. `loom.chat_app.audience_map_fallback` counts answers in a mapped channel
made under another rule.
`loom.chat_app.requeued{reason}` counts the questions Loom had no room for.
`loom.chat_app.answers{outcome,reason}` counts every settled turn, and
`loom.chat_app.dead_turns` the turns waiting for `chat-app replay`.

## Erasure requests

`chat-app forget --person ID` deletes a person's turns, feedback rows, delegation rows
(grants and PKCE verifiers) and the record of the private lines the app sent them, by
their platform member id. To find the member id from an email, open the person's profile
in the platform's client and copy the member id, or call the platform's look-up-by-email
method with an admin's token. Then run:

```bash
chat-app --config /etc/loom-chat-app/config.yaml forget --person U0123456789
```

It prints what it deleted, such as `forgot 3 turns, 0 feedback rows, 1 grant row and
0 prompt rows`. A serving replica's copy of the person's sources is in its memory, which
`forget` does not reach; it ends within 10 minutes
([Commands and Home](#commands-and-home)). The chat app keeps no question or answer. A
delegation row names the person by email, and is stored under the member id that asked,
which `forget` deletes it by, so its own rows are all there is to delete. Erasing what
Loom holds for the person is a separate request to Loom.
