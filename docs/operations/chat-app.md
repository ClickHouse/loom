# Chat app

This guide runs the chat app on its first chat platform: creating the platform app,
giving the chat app its credentials, checking what it posts, and answering an erasure
request. The chat app answers direct messages with Loom's assistant, acting for the
person who asked. How it works is in the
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
the answer reads what the bot reads, for everyone who can message the app, a guest or
an external member with a verified email included. `/v1/whoami` sent with the app's
token and `X-Loom-On-Behalf-Of` reports `acting_for_mode: strict` once both steps are
done. Either way, Loom's ledger row of an answer names the person as the subject and the
chat app as the party that asked.

## The platform app

1. Create the app from its manifest,
   `chat_app/loom_chat_app/adapters/slack/manifest.yaml`, in the platform's app
   settings ("from a manifest"). The manifest asks for exactly the scopes the adapter
   uses, `chat:write`, `im:history`, `users:read` and `users:read.email`, subscribes to
   direct messages (`message.im`) and turns on socket mode, so the chat app opens an
   outbound connection and takes no inbound traffic.
2. Install the app to the workspace and copy its bot token.
3. Create an app-level token with the `connections:write` scope, which opens the event
   connection.

Edit the manifest only together with the adapter: the chat app's tests fail when the
manifest asks for a scope the code does not use, or lacks one it does.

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

A person is answered only when the platform has confirmed their email. Everyone else is
told privately that the app cannot tell who they are, and Loom is not asked.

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
team is told. `loom.chat_app.answers{outcome,reason}` counts every settled turn, and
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
