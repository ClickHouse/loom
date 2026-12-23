# Chat app

This guide runs the chat app on its first chat platform: creating the platform app,
giving the chat app its credentials, choosing whom it answers and how much, checking
what it posts, and answering an erasure request. The chat app answers direct messages
with Loom's assistant, acting for the person who asked. How it works is in the
[chat app architecture](../architecture/chat-app.md); every configuration key is in its
[README](../../chat_app/README.md).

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

Without step 1 Loom ignores the acting-for header. Under `identity.required_grant` (the
default) the app then refuses every mapped person: each reads that the assistant is
unavailable, the turn settles with the reason `not_trusted_caller`, and the app logs a
`grant_check_failed` error line with that reason. With `required_grant: false` the app
asks Loom nothing before the answer, so every answer runs as the app itself, with the
app's reach and no person on the ledger: do step 1 before you turn it off.

## The platform app

1. Create the app from its manifest,
   `chat_app/loom_chat_app/adapters/slack/manifest.yaml`, in the platform's app
   settings ("from a manifest"). The manifest asks for exactly the scopes the adapter
   uses: `app_mentions:read`, `channels:read`, `chat:write`, `groups:read`,
   `im:history`, `im:read`, `mpim:read`, `reactions:write`, `users:read` and
   `users:read.email`. It subscribes to direct messages (`message.im`) and mentions of
   the app (`app_mention`), and turns on socket mode, so the chat app opens an outbound
   connection and takes no inbound traffic. An installed app gets a scope the manifest
   adds only once it is installed again.
2. Install the app to the workspace and copy its bot token.
3. Create an app-level token with the `connections:write` scope, which opens the event
   connection.

Edit the manifest only together with the adapter: the chat app's tests fail when the
manifest asks for a scope the code does not use, or lacks one it does.

When an upgrade changes the manifest, install the app again from the new manifest
before you deploy the new build. A build whose scopes the installed app lacks refuses
every question it cannot check: without `im:read`, every direct message reads "I
couldn't check this conversation; please try again.", and each failed lookup logs a
`conversation_lookup_failed` warning whose `error` is `missing_scope`. The earlier build
runs on the wider install unchanged, since it only acknowledges the events it does not
handle.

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

| The asker reads                                                          | When                                                            |
| ------------------------------------------------------------------------ | --------------------------------------------------------------- |
| "I can't tell who you are, so I can't answer."                           | no confirmed email in the domains, under `unmapped: refuse`     |
| "Your account can't use this app."                                       | the platform deactivated them, or Loom refuses to act for them  |
| "I can't answer guests of this workspace."                               | they are a guest of the workspace                               |
| "You don't have access to any source I answer from yet; ask for access." | Loom says they hold no grant of their own (`required_grant`)    |
| "I answer in direct messages."                                           | a direct conversation of several people                         |
| "I don't answer in conversations shared with other organisations."       | a conversation shared with, or pending to, another organisation |
| "I couldn't check this conversation; please try again."                  | the platform did not answer the conversation's lookup           |
| "Answers in this conversation aren't set up yet."                        | any conversation but a direct one with the app                  |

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

## Checking what it posts

`chat-app preview` prints the payload the adapter posts for an entry of the message
inventory, with the entry's example or the values given, and needs no credential and no
network call:

```bash
chat-app preview answer --adapter slack --var 'answer=Deploys freeze on Fridays [1].'
chat-app --config /etc/loom-chat-app/config.yaml preview unmapped
```

Without `--adapter` it uses the config's adapter. An unknown adapter, entry or var exits 1.

## Alerts

Alert on `loom.chat_app.misconfigured_turns{reason}`. It counts each turn Loom refused
as misconfigured, such as a token Loom will not let act for a person, or a person Loom
cannot resolve. The asker's note says the team has been told; this counter is how the
team is told. Alert too on any `grant_check_failed` error line: Loom refused the app's
own setup, and every mapped person is refused. Its reason names why:
`not_trusted_caller` (Loom does not list the app's subject as a trusted caller),
`whoami_refused` (Loom refuses the acting-for header from the app's token, such as a
strict caller's delegated token), `not_authenticated` (Loom refuses the app's token),
`contract_too_old` (Loom sends no `holds_own_grant`), or the code of a failure asking
again cannot change, such as `auth_invalid` when Loom refuses the app's token or the
bot's key.

`loom.chat_app.refusals{reason}` counts the turns refused for their conversation, their
person or a limit; a rise in `queue_wait` or `per_person` says the limits are too tight
for the traffic, and `loom.chat_app.queued` with `loom.chat_app.in_flight` show how full
the slots are. A question asked outside a direct conversation counts in neither
`refusals` nor `misconfigured_turns`: it shows only in
`loom.chat_app.answers{outcome=misconfigured,reason=no_audience}`.
`loom.chat_app.requeued{reason}` counts the questions Loom had no room for.
`loom.chat_app.answers{outcome,reason}` counts every settled turn, and
`loom.chat_app.dead_turns` the turns waiting for `chat-app replay`.

## Erasure requests

`chat-app forget --person ID` deletes a person's turns and feedback rows, by their
platform member id. To find the member id from an email, open the person's profile in
the platform's client and copy the member id, or call the platform's look-up-by-email
method with an admin's token. Then run:

```bash
chat-app --config /etc/loom-chat-app/config.yaml forget --person U0123456789
```

The chat app keeps no question, answer or email, so its own rows are all there is to
delete. Erasing what Loom holds for the person is a separate request to Loom.
