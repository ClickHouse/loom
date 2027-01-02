# Read Slack channels into a namespace

A `slack` source reads named public channels of one Slack workspace into a shared
namespace, so the people and agents who read the namespace can search and cite them. It
reads through the bot token of an internal app that you create in your own workspace for
your own Loom. This guide creates the app, invites it, tells each channel's members, and
adds the source on the dashboard, the server CLI, HTTP and the SDKs.

## What is read

| Read                                                                                                                                            | Never read                                                                              |
| ----------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| Public channels of your workspace that you name and invite the app to                                                                           | Direct messages and group messages                                                      |
| Private channels the app is in, when the operator allows it and the source is on a restricted namespace ([private channels](#private-channels)) | Private channels, for any other source                                                  |
| Public channels the app is in whose names a follow item matches, each once its notice is confirmed                                              | A channel you did not name, even when the app is in it, unless a follow item matches it |
| Public channels a propose item offered, each once an admin confirms it and a person adds the app                                                | A channel the app is not in: Loom never joins one                                       |
| Threads started in each channel from the time you add it, and those started up to `backfill_days` before                                        | File contents                                                                           |
| Names and email addresses of members, when the app has `users:read` and `users:read.email`                                                      | A channel shared with another organisation                                              |

A thread started before a channel's window is never read, even when people reply to it
later. The window can be widened or narrowed later
([change how far back a source reads](#change-how-far-back-a-source-reads)).

## 1. Create an internal app

Create the app in your workspace from this manifest (**Create New App → From an app
manifest**), then install it in the workspace:

```yaml
display_information:
  name: Loom
  description: Reads the public channels it is invited to, so Loom can cite their decisions.
features:
  bot_user:
    display_name: Loom
    always_online: false
oauth_config:
  scopes:
    bot:
      - channels:history
      - channels:read
      - users:read # optional: names instead of member ids
      - users:read.email # optional: match people exactly, participant review, erasure by email
      - reactions:read # optional: the opt-out reaction
settings:
  org_deploy_enabled: false
  socket_mode_enabled: false
  token_rotation_enabled: false
```

- The app is internal: you create it for your own organisation's Loom. Loom does not
  support a distributed app, which Slack limits to one history request a minute.
  Publishing an app for a hosted product is outside this guide and needs its own legal
  review.
- Install it in one workspace. Loom refuses an app installed for a whole Enterprise org.
- Leave token rotation off. Loom refuses a rotating token (`xoxe.`), since it stores one
  token and cannot refresh it.
- Copy the **Bot User OAuth Token** (`xoxb-…`). Loom refuses a user token (`xoxp-…`).

Loom checks the token's scopes on every probe and every sync turn. It accepts a token
that holds `channels:history` and `channels:read`, and any of `users:read`,
`users:read.email` and `reactions:read`; a token holding any other scope is refused,
so a stored token can never read a private channel or a direct message, or write.

## 2. Invite the app to each channel

In each channel, send:

```text
/invite @Loom
```

Loom reads a channel only while the app is in it. A check names every channel the app is
not in.

## 3. Tell the channels

Before a channel is read, its members are told. Loom writes the notice; nobody fills in a
template. The person adding a channel posts it in every channel, then confirms that they
did (`members_notified`). Loom records who confirmed and when, with the SHA-256 of the
notice, not its text.

For a source of the namespace titled Engineering, read back 30 days and mining decisions,
the notice reads:

```text
Loom now reads the public messages of this channel, including threads started in the
30 days before today, so that people and agents with access to Engineering in Loom can
search and cite them. A language model reads them to find decisions. Loom keeps the
messages, and removes any message deleted here unless it is older than every message
Slack still shows. To have a thread excluded or your words removed, reply to the person
who posted this. If you use Loom, you can also choose Ask to remove… on the thread.
```

The notice follows the source's options:

- With `backfill_days` 0, the first sentence reads "Loom now reads the public messages
  of this channel posted from now on, so that …".
- Decision mining follows the switch the add stores: as sent (`mine_decisions`, or the
  CLI's `--mining` and `--no-mining`), else the deployment's default for the `chat`
  origin, off unless `knowledge_mine_decisions_default_origins` lists it
  ([a new source's mining default](../features/knowledge.md#a-new-sources-mining-default)).
  With mining off, the sentence about the language model is left out.
- Without a retention period, Loom keeps the messages, as above. With one, the sentence
  reads "Loom keeps a thread for 90 days after its last message, and removes any message
  deleted here unless it is older than every message Slack still shows." That exception
  is the one in [Copies Slack no longer returns](#copies-slack-no-longer-returns).
- With a retention period shorter than `backfill_days`, the first sentence still names
  `backfill_days`, though reading stops at the retention's cut-off: a retention changed
  later asks for no new notice, so Loom never reads further back than the notice says.
- With an opt-out reaction, the notice adds "To exclude a thread from Loom, add the
  :no_entry_sign: reaction to its first message."

A contact typed in the dashboard's form ("Contact for removal requests") is added to the
end of the text and not stored. Post the notice in every channel before you confirm.
Switching decision mining on or off, changing the retention or setting the opt-out
reaction changes the notice: the dialog that saved the change shows the new text once,
under "The notice changed. Post the new text in …", with **Copy notice**; the update's
answer, `list` and Source details give it too. Post it again in each channel. Loom
records nothing about posting a changed notice, except when decision mining is turned
on: see [Turning mining on](#turning-mining-on).

Where the notice is shown:

- The dashboard shows it above the confirmation box after **Check**, in Add a source and
  Edit items, and in Source details, with **Copy notice**.
- The server CLI prints it after `add --dry-run`, and when `add` or `update` lacks
  `--members-notified`.
- The API answers it as `notice` on a dry run, `add`, `update` and `list`, and in
  `detail.notice` of the `members_not_notified` refusal.

## 4. Add the source

Adding a source needs `admin` on the namespace. The credential is the bot token, bare or
as `{"bot_token": "xoxb-…"}`.

**On the dashboard**, open the namespace's **Sources**, choose **Add a source**, then the
kind **Slack channels**. Paste the channel links or ids, one per line, and the bot
token, and choose **Check**. Once the check passes, post the notice it shows in each
channel, tick the box, and choose **Add**. With **Default for this kind of source**, Add
sends the mining switch the checked notice was written for, so the source mines only if
the notice said so.

**With the server CLI**, a dry run checks every channel and prints the notice and the
command that adds the source. `--mining` mines its decisions, as the notice above says;
without it the source takes the deployment's default:

```bash
loom knowledge source add --namespace eng --name eng-slack --kind slack \
  --link https://acme.slack.com/archives/C0123ABCD --credential-file app-token.txt --mining \
  --dry-run
```

Post the notice, then run the printed command, which ends in `--members-notified`. Run
without `--mining` or `--no-mining`, the printed command carries the one the dry run's
default took, which the notice names, and the source card says the default chose it.

**Over HTTP**, send `knowledge.source.add` with `dry_run: true` first, then with
`members_notified: true`:

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/knowledge.source.add" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "eng", "name": "eng-slack", "kind": "slack",
       "links": ["https://acme.slack.com/archives/C0123ABCD"],
       "credential": "xoxb-…", "backfill_days": 30, "mine_decisions": true,
       "members_notified": true}'
```

**With the Python SDK**:

```python
added = await agent.client.knowledge.source_add(
    {
        "namespace": "eng",
        "name": "eng-slack",
        "kind": "slack",
        "links": ["https://acme.slack.com/archives/C0123ABCD"],
        "credential": token,
        "backfill_days": 30,
        "mine_decisions": True,
        "members_notified": True,
    }
)
```

**With the TypeScript SDK**, `loom.knowledge.sourceAdd({...})` takes the same body. An
older server that does not know `members_notified` names it in `ignored_args`; both SDKs
then raise `NotAppliedError`, and the CLI and the dashboard say it was not applied.
Retry once every Loom process runs the new build: until then `add` answers 503
`OVERLOADED`.

`backfill_days` is how many days before each channel is added its threads are also read,
0 to 3,650, 30 by default. It applies to channels added later and to Read again too, and
`knowledge.source.update` changes it. A window above 365 days waits until every Loom
process runs the build that knows the wider bound: until then the call answers 503
`OVERLOADED`. A source holds 1 to 50 channels.

An agent on MCP can neither add a source nor confirm that members were told. MCP serves
no `knowledge.source.add`, since its input carries the bot token, and refuses
`members_notified: true` on `knowledge.source.update` with `OP_NOT_ON_MCP`.

## Add or remove a channel

Adding a channel to a source asks for the notice the same way. On the dashboard, **Edit
items** takes the new links, checks them, shows the notice, and saves once the box is
ticked. With the server CLI:

```bash
loom knowledge source update --namespace eng --name eng-slack \
  --link https://acme.slack.com/archives/C0456EFGH
```

prints the notice and the command to run once it is posted, ending in
`--members-notified`. Removing a channel needs no notice: give its link with
`--remove-link`.

## Follow channels by name

A follow item reads the public channels the app is in whose names its patterns match,
so a channel created later and joined by the app is followed without an edit. `include`
and `exclude` each hold up to 20 patterns of 1 to 100 characters, lower case letters,
digits, `-`, `_`, `*` (any run of characters) and `?` (one character); a channel is
followed when an `include` pattern matches its name, or there is none, and no `exclude`
pattern does. A source holds one follow item beside its channels, and the follow item
counts as one of its 50 items.

On the dashboard, **Add a source** and a source's **Edit items** have a **Follow
channels** switch with an **Include** and an **Exclude** list, one pattern a line. A
pattern the server would refuse is named before anything is sent, and so is a 50th
channel beside the follow item on **Add a source**; a source that follows channels needs
no channel link. Turning the switch off in **Edit items** removes the follow item. With
the CLI:

```bash
loom knowledge source add --namespace eng --name eng-slack --kind slack \
  --item-json '{"type": "follow", "include": ["eng-*"], "exclude": ["eng-social"]}' \
  --credential-file app-token.txt
```

An add or an update of the follow item alone needs no `--members-notified`: nothing of a
followed channel is read before its notice is confirmed. Each sync lists the channels
the app is in, and a newly matched channel waits for its notice. `loom knowledge source
list` counts the waiting channels, and `loom knowledge source inspect` names them, the
first 100, with the command to run once the notice is posted in each:

```bash
loom knowledge source update --namespace eng --name eng-slack \
  --confirm-channel C0456EFGH --confirm-channel C0789IJKL \
  --notice-sha256 <hex> --members-notified
```

The confirmation is stored with the SHA-256 of the notice it was given for, and the next
sync reads each confirmed channel from the time of its confirmation, with its
`backfill_days`. When the notice changed since you posted it (a new retention, opt-out
reaction or window), `--notice-sha256` refuses the run and prints the new notice, and a
confirmation given for the old notice starts nothing. A channel already read goes on
being read after the notice changes, as a channel you named does. A channel another
admin confirmed first, or that left the follow item, refuses the run and the command for
the others is printed. A channel not to be read is settled by removing the app from it,
which drops it from the waiting list after two syncs with nothing read, or by an
`exclude` pattern.

On the dashboard, the source's details list the waiting channels to an admin of the
namespace under **Channels waiting for their notice**, the longest waiting first and 50
to a page, each with a checkbox and the time it began to wait; **Select all** chooses the
channels of every page. **Confirm…** shows the notice with **Copy notice**, asks you to
tick that the chosen channels' members were told, and confirms them in batches of 100,
one after another, each sent with the notice's SHA-256. A notice that changed in between
stops the run before the next batch and shows the new text to post; a channel another
admin confirmed first leaves the selection. A reader below admin sees only how many
channels wait, and the source's row on the Sources list reads **N waiting**.

The namespace's work list names each waiting channel to an admin: `namespace.worklist`
kind `channel_pending_notice`
([the worklist](../features/namespaces-and-sharing.md#channels-waiting-for-their-notice-in-the-worklist)),
counted on the Review queue badge and listed on its Other tab, and on the command line:

```bash
loom worklist --namespace eng --kind channel_pending_notice
```

A channel that waits longer than `knowledge_source_pending_notice_incident_days` puts its
source in the org's [`ops.incidents`](../operations/monitoring.md#opsincidents) `sources`
(`notice_waiting`), and the alert
[`LoomSlackFollowBehind`](../operations/alerts.md#loomslackfollowbehind) fires on the
gauge's `notice_overdue` check.

A followed channel the app left, or that turned private or was deleted, stops after two
syncs without it; one an `exclude` pattern now matches stops at once. Its copies are
retired, and read again if the app rejoins while the confirmed notice still reads the
same; one that was private waits for its notice again. A waiting channel an `exclude`
pattern now matches leaves the waiting list, its count and the work list at once,
nothing of it read, and can no longer be confirmed; `ops.incidents` and the alert follow
at the next sync that lists every channel the app is in, or at the next confirmation. A
waiting channel that is archived or shared with another organisation leaves the waiting
list at the next sync, nothing of it read. Past `knowledge_source_follow_max_channels`
(500 by default) channels a follow item reads or waits on, the rest are named on
`inspect` and not read; the channels already read keep their places first, then the
waiting ones, so lowering the limit leaves out a waiting channel before a read one. A
read channel left out this way that turns private or is shared with another organisation
has its copies removed as a read channel's are. A channel another Slack source of the
namespace, added earlier for the same workspace, already reads is left to it. A sync
that cannot list every channel the app is in follows no new channel and stops none; it
goes on reading the confirmed channels it listed, and a channel it read that turned
private or was deleted has its copies removed all the same. Over MCP a confirmation is
refused, as it sends `members_notified`.

## Propose channels by name

A propose item offers the public channels of the workspace whose names its patterns
match, the app in them or not, and joins and reads none of them. An admin confirms each
offer the way a waiting channel is confirmed, then a person adds the app to the channel,
and only then is it read. Loom never joins a channel: the app's token holds no scope
that could, so a channel is read only where a person put the app. `include` and
`exclude` take the follow item's patterns, and `include` names at least one, since a
rule that names no channel would offer them all. A source holds one propose item beside
its channels and its follow item, and a source of private channels takes none.

On the dashboard, **Add a source** and a source's **Edit items** have a **Propose
channels by name** switch with a **Names to propose** and a **Names never to propose**
list, one pattern a line; the form is not checked or saved until **Names to propose**
holds a pattern, and turning the switch off in **Edit items** removes the item. With the
CLI:

```bash
loom knowledge source add --namespace eng --name eng-slack --kind slack \
  --item-json '{"type": "propose", "include": ["eng-*"], "exclude": ["eng-social"]}' \
  --credential-file app-token.txt
```

An add or an update of the propose item alone needs no `--members-notified`. At most
once an hour, and at a sync you ask for, a sync lists the workspace's public channels
that are neither archived nor shared with another organisation (`conversations.list`,
which the `channels:read` scope already allows), and each one the patterns match that no
channel item, follow item or older Slack source of the namespace reads or offers becomes
an offer (`proposed`). The offers and the follow item's channels share
`knowledge_source_follow_max_channels`: the follow item's read channels take their
places first, then the channels read from offers, then the follow item's waiting ones;
offers past the limit are counted, not made. A listing that fails or runs past 20 pages
offers and drops nothing; the source's details and `inspect` (`read: failed`) show it
until a listing is tried again.

`loom knowledge source list` counts the offers and the confirmed ones that wait for the
app or for a place under the follow limit, and `loom knowledge source inspect` names
them beside the channels waiting for their notice, with one command that confirms both:

```bash
loom knowledge source update --namespace eng --name eng-slack \
  --confirm-channel C0456EFGH --notice-sha256 <hex> --members-notified
```

A confirmed offer waits for the app (`awaiting_member`), and the source's details and
`inspect` print the step left: `add the app to the channel: /invite @<app>`, or, when
the app is already in the channel, the next sync, or, once a sync found no free place, a
place under `knowledge_source_follow_max_channels`. The first sync after a person adds
the app reads the channel from the confirmation, with its `backfill_days`, while the
confirmation still names the notice as it reads now and a place is free. When the notice
changes before the channel is read, it waits for its notice again at once, the app in it
or not, and is confirmed again the same way. On the dashboard the offers are listed
under **Channels waiting for their notice** with the waiting channels, each with a
checkbox and the time it was offered, and **Confirm…** confirms both kinds together; a
confirmed one shows its step left and no checkbox. Offers go to an admin of the
namespace alone: a reader below admin is shown neither the channels nor their count. The
work list names each offer to an admin as kind `channel_proposed`:

```bash
loom worklist --namespace eng --kind channel_proposed
```

A channel not to be read is settled by an `exclude` pattern, which drops its offer from
the answers and the work list at once, nothing joined or read. An offer whose channel is
archived, shared or deleted leaves at the next listing, and one another item or an older
source takes leaves at the next sync, nothing of it read; a read channel an older source
takes, or that a pattern no longer matches, stops at the next sync, its copies retired,
and one the app left stops after two syncs without it. A confirmed offer the app is in
waits until the follow limit leaves it a place: a confirmation takes no place a channel
already read or waiting holds. A lower limit leaves the follow item's waiting channels
out first, then the channels read from offers (`follow_capped`, their copies kept),
before any channel the follow item reads; a later sync reads a channel read from an
offer again once a place is free, ahead of the follow item's waiting ones. Removing the
propose item drops its offers. The `knowledge.source.update` audit row names the
confirmed offers its answer names by id in `proposed_channels`, beside
`confirmed_channels`.

## Change how far back a source reads

A wider window changes the notice, so it asks for the notice the same way, in every
channel the source reads. On the dashboard, **Edit items** holds the window ("Read threads
started up to N days before each channel was added"): a wider one is checked, shows the
notice and saves once the box is ticked; a narrower one saves at once. With the server
CLI:

```bash
loom knowledge source update --namespace eng --name eng-slack --backfill-days 400
```

prints the notice and the command to run once it is posted, ending in
`--members-notified`. Over HTTP, send `backfill_days` to `knowledge.source.update`; a wider
one without `members_notified: true` is answered `BAD_CONFIG` `members_not_notified`, with
`detail.notice` and each channel to post it in (`detail.channels`; on a request narrowed to
an audience, the ids the call sent). The answer carries the stored `backfill_days` and
`read_floor_days`.

Each channel keeps the time reading started (`read_from`), so its window moves by the
difference. A wider window is read over the next daily reads, down to the new floor; under
a retention shorter than both windows every floor stays at the retention's cut-off, and
nothing more is read. A narrower one reads no new thread below its floor and removes none
that Loom holds: those are still followed, so the daily read lists down to the oldest of
them ([sizing](#sizing)).

### How far back each channel reads

A channel reads back to its read floor: `backfill_days` before its `read_from`, or the
retention's cut-off when that is later. `knowledge.source.list` and
`knowledge.source.inspect` answer, for a caller shown the source's items:

| Field                          | What it says                                                                                         |
| ------------------------------ | ---------------------------------------------------------------------------------------------------- |
| `read_floor_days`              | The window, or the retention when shorter, which counts back from today.                             |
| `channels[].read_floor`        | The UTC day the channel reads back to.                                                               |
| `channels[].oldest_seen`       | The oldest UTC day Slack returned for the channel in its last completed daily read; `""` before one. |
| `channels[].beyond_api_window` | Copies older than what Slack still returns that Loom keeps, as that read counted them.               |

A read counts every message, so a source with a shared connection answers `oldest_seen`
`""` and `beyond_api_window` 0 to a caller whose labels may hide a document of the
namespace, in list, inspect and an update's answer.

The dashboard's source details show the same per channel: "Reading back to", "Oldest
seen", and "N copies kept that Slack no longer returns". The server CLI's
`loom knowledge source inspect` prints `read_floor_days` with the source's settings, and
each channel's read floor, oldest seen day and kept copies after its `read_from`.

### Copies Slack no longer returns

Slack can stop returning a channel's older messages, for example under the workspace's
plan or message retention settings. A stored copy Slack no longer lists is removed only
while Slack still returns an older message of its channel: Loom asks Slack for the newest
message older than the copy, once per channel and turn for every older copy. When Slack
returns none, the copy stays until an exclusion rule, retention, a privacy removal (the
channel turned private, shared or deleted) or a re-import removes it, and the reply
re-reads skip it. A channel-day whose first messages Slack no longer returns is kept as
stored in the same way, not written again with only its later messages. The exception
is a message at or after the oldest one Slack still shows that was deleted in Slack,
carries the opt-out reaction or is dropped by a rule: the day is then written again with
only what Slack still shows, so that message leaves, and the earlier messages leave with
it.

So under Slack message retention every copy older than Slack's cut-off stays in Loom,
though Slack deleted it, and a deleted thread older than every message Slack still
returns stays too, since Loom cannot tell that deletion from the end of Slack's history.
The notice tells the members so. To have Loom remove such copies about when Slack does,
set the source's retention to Slack's retention period (Loom counts it from a thread's
last message); to remove one copy, exclude it with a rule.

## Turning mining on

Each channel the source reads records whether the notice its members were told named
decision mining. A channel added, read again or confirmed while the source mines was told
so; one confirmed while mining was off was not. Turning a source's mining on
(`mine_decisions: true`) changes nothing for the first kind. A channel of the second kind
keeps being read, and none of its documents is mined, until an admin posts the new
notice, which says a language model reads the channel, and confirms it.

On the dashboard, the switch under **Decision mining** in the source's details' **Content**
saves at once, then shows the new notice with "Post this notice in each listed channel,
then confirm them; until then they sync without being mined." and a link, "N channels
wait for the mining notice", that opens the source's **Channels waiting for their
notice** at its **Waiting for the mining notice** group. Choose the channels there and
confirm them with the notice, as for a followed channel. Until they are confirmed, the
**Decision mining** block counts them, "Waiting for the mining notice: N channels", a
link to the same group for the place's administrator. With the server CLI:

```bash
loom knowledge source update --namespace eng --name eng-slack --mining
```

prints the notice, the waiting channels and the command that confirms them once the
notice is posted (`--confirm-channel` for each, pinned to the notice by `--notice-sha256`,
and `--members-notified`); `inspect` prints "Waiting for the mining notice: N channels"
among its decision mining lines, then the waiting channels and the same command. Over
HTTP, the update's answer lists each such channel with status `mining_pending_notice` and
`pending_since` (when mining was turned on, or when its reading started if later), with
the notice in `notice` and the step left in `hint`, and `list` and `inspect` count them in
`mining.pending_notice` with the notice's SHA-256. Confirm them with `confirm_channels`
and `members_notified: true`, as for a followed channel (`expected_notice_sha256` pins
the notice). A confirmed channel is mined from then on: its documents that waited are
mined when the decision mining worker next checks them, and its history is not read again.

A waiting channel is listed in the namespace's worklist under `channel_pending_notice`,
with state `mining_pending_notice`, to its admins. It opens no incident: it is read. A
channel of the second kind that Loom does not read now (past the follow limit, archived,
or the app removed from it) keeps its copies unmined until it is read again: it is then
listed, or mined after a **Read again**, which confirms the new notice.
`loom decisions extract` refuses a copy of a channel whose members were not told, a dry
run too. To leave such a channel unmined, turn the source's mining off; turning it on
again leaves each channel as it was. Mining is turned on only once every Loom process runs
a build that holds these channels back; until then the update is refused, retryable, with
reason `rollout_incomplete`.

## Retention, exclusion rules and the opt-out reaction

A Slack source takes a retention period and exclusion rules, at add or later, as any
shared source does: on the dashboard in the Add form or in **Privacy and retention…** on
the source's row, and with the SDK CLI's `loom sources retention` and `loom sources rules`.
Each is checked on what Slack lists, before a thread is read, except a length rule, which
is checked once the thread is read, before it is stored.

- **Retention** counts from a thread's last message. A thread whose last message is older
  is not read, and a stored one is removed; a channel-day is kept or removed whole. A
  thread Loom keeps loses its messages older than the retention: a read of the thread
  leaves them out, and the next pass of the retention worker removes them from the stored
  thread, from every earlier version, its chunks and its vectors too. A thread on legal
  hold keeps them until the hold ends. A retention preview counts these threads apart
  from the documents it deletes (`would_delete.shortened`, "N threads lose older
  messages"), and the held ones apart again (`would_delete.shortened_on_hold`). A change
  that shortens threads, held ones included, is confirmed with the source's name and
  waits an hour before it applies, as one that deletes documents does, so Cancel on the
  source's row stops it. The daily read of a channel starts no earlier than the retention
  allows. A thread Loom removed for retention that gets a new reply is read again within
  about a week, for 120 days after its removal; a thread Loom never held is not read, even
  when people reply to it later.
- **Exclusion rules**: a thread (its link from **Copy link**), a person (an email, which
  needs the `users:read.email` scope, a name, which needs `users:read`, or a Slack member
  ID, which needs neither), or words in the first 200 characters of a thread's first
  message. The dashboard's **Match by** says which of the three a typed person is, preset
  from what was typed. Saving a rule by email or name on a token without its scope is
  refused with `RULE_UNCHECKABLE`, naming the scope. A rule leaves the matching messages
  out of a channel-day, and removes the day once every message matches; a message the
  stored day holds leaves it once the rule is an hour old and can no longer be cancelled.
  A rule's preview counts the stored days it would remove whole (`matches`) and those it
  would only shorten (`partial`).
- **Author, channel and length rules**: who started a thread (a Slack member ID, or any
  bot, app, integration or webhook), a channel by its ID (from the channel's details, so a
  rename keeps the rule), or threads shorter than a number of characters. A person rule
  keeps out every thread the person wrote in; an author rule only the threads they
  started. In a channel-day an author rule leaves out that writer's messages, and a
  channel or length rule judges the day whole.

  ```bash
  loom sources rules add --namespace eng --name eng-slack --non-human --dry-run
  loom sources rules add --namespace eng --name eng-slack --author U0123ABCD --dry-run
  loom sources rules add --namespace eng --name eng-slack --container C0123ABCD --dry-run
  loom sources rules add --namespace eng --name eng-slack --min-length 200 --dry-run
  ```

- **Threads no person wrote in**: a namespace admin can have the source leave out each
  thread in which only bots, apps, integrations or webhooks wrote, keeping those of named
  channels and authors and of channels whose names start with a kept prefix, and copy it
  once a person replies
  ([threads no person wrote in](../features/provenance.md#threads-no-person-wrote-in)).
- Legal holds and speaker erasure apply to Slack documents as to any other: a removal of
  a held thread waits for the hold's end, and speaker erasure finds a person by Slack
  member ID or email.

### The opt-out reaction

A thread whose first message carries the opt-out reaction, from anyone, is not read, and
is removed with its decisions if Loom holds it, its messages inside the retention
included; an unthreaded message that carries it is left out of its day. The token needs
`reactions:read`; setting a reaction on a token without it is refused with `BAD_CONFIG`,
`reason` `scope_missing`.

Setting a new reaction is confirmed with the source's name: Loom cannot count the threads
that carry it before it reads Slack, so the confirmation names how many documents the
source holds. Loom removes the matching threads the next time it reads each channel,
within a day. A removal of a held thread waits for the hold's end, and is cancelled if the
reaction is cleared meanwhile; it still happens if the source was removed. Clearing the
reaction stops the removals, and removed threads come back at their channel's next read.
Source details lists the reaction as the last row of **Excluded**, "Threads with the
:no_entry_sign: reaction", with **Open the setting** for namespace admins.

On the dashboard, the reaction is the last field of **Privacy and retention… → Exclusion
rules**. Elsewhere, it is a command of the Python SDK (`pip install clickhouse-loom`, which runs
it as `python -m loom sources optout-reaction`, signed in with `python -m loom login`; the
server package's `loom` runs it as below):

```bash
loom sources optout-reaction --namespace eng --name eng-slack --reaction no_entry_sign \
  --confirm eng-slack
loom sources optout-reaction --namespace eng --name eng-slack --clear
```

Without `--confirm`, the command asks for the name at a terminal and prints the command to
run anywhere else. Over HTTP, send `optout_reaction` (with `confirm`, the source's name)
to `knowledge.source.update`; without `confirm` a new reaction is answered
`CONFIRM_REQUIRED` with the source's `documents`. The answer's `optout_reaction` is the
reaction the call stored (`""` when it cleared one), null when the call left it as it was.
Adding channels and Read again stay the server CLI's `loom knowledge source update`. An
agent on MCP cannot set a reaction: MCP refuses `optout_reaction` with `OP_NOT_ON_MCP`.

## Private channels

A `slack` source reads the private channels the app is in, instead of public channels,
when three things hold:

1. The operator sets `LOOM_KNOWLEDGE_SLACK_PRIVATE_CHANNELS_ENABLED=true`. Off, every
   private-channel option is refused with `private_channels_disabled`, and a private
   source's sync turns stop, a requested sync's included.
2. The namespace is restricted. A person with a direct admin grant there restricts it with
   `loom namespace set <namespace> classification=restricted --apply`, which cannot be
   undone ([restrict a namespace](tokens-and-grants.md#restrict-a-namespace)). Otherwise
   the add is refused with `namespace_not_restricted`. A repository's or a tracker's
   namespace is refused even when restricted (`restrict_repository`,
   `restrict_tracker`): its own settings can make it standard again. If a source's
   namespace is no longer restricted, its sync turns stop.
3. The namespace reads either the public or the private channels of one workspace: an add
   next to a source of the same workspace with the other audience is refused with
   `workspace_audience_mixed`.

The app also needs `groups:history`, `groups:read`, `users:read` and `users:read.email`,
beside `channels:history` and `channels:read`:

```yaml
oauth_config:
  scopes:
    bot:
      - channels:history
      - channels:read
      - groups:history
      - groups:read
      - users:read
      - users:read.email
      - reactions:read # optional: the opt-out reaction
```

A public source's token that holds `groups:read` or `groups:history` is still refused.
A private channel's id starts with `C` or `G`; give it as an item (`--item channel:G…`)
or an id on the dashboard. Invite the app first: a private channel the app is not in is
refused with `not_in_channel`.

Who can find the copies is set when the source is added, and an update never changes it:

| Access      | Who finds the copies                                                                                                            |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `members`   | Each copy only by the channel's current human members, matched by their confirmed email. Needs sign-in and mirrored sources.    |
| `namespace` | Every reader of the namespace, including people who are not members of the channel. A person states that they are the audience. |

Member access keeps the copies in the namespace's mirror, so the operator also sets
`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED=true` once every Loom client and hook declares
session protection ([mirrored sources](../architecture/document-sources.md#the-session-rule)).
Member access serves once mirror readiness is green as well, which `loom doctor` prints
([mirror readiness](../architecture/document-sources.md#mirror-readiness)). Off, or while
readiness is not green, a members add is refused with `mirrored_sources_off`
(`members_need_auth` without sign-in), and `knowledge.source.list` answers
`slack_private_channel_members: false`, so the dashboard offers namespace access alone.
A source added before keeps its turns.

```bash
loom knowledge source add --namespace research --name research-chat --kind slack \
  --item channel:G0123ABCD --credential-file app-token.txt \
  --private-channels members --dry-run
loom knowledge source add --namespace research --name research-chat --kind slack \
  --item channel:G0123ABCD --credential-file app-token.txt \
  --private-channels namespace --audience-attested --dry-run
```

Over HTTP the same choices are `kind_options.private_channels: {"access": "members"}` and,
for namespace access, `kind_options.audience_attested: true`, which only a person sends:
MCP refuses it. On the dashboard, **Private channels** appears in the Slack form only
where the deployment allows them and the namespace is restricted; on a standard
namespace it shows the command that restricts it.

The notice names who finds the copies, and nothing of a channel is read before it is
confirmed, as for a public channel.

- **Members access.** The copies live in the namespace's mirror. Each sync pass reads the
  reading channels' members again, before their history, and writes each copy's access
  list from them: bots, app users, deactivated people and an unconfirmed email are left
  out, and a member who leaves loses the copies at the next pass that reads the channel.
  The member reads use at most a quarter of the source's time in a pass; a source with
  more channels than that reads goes on from where it stopped in the next pass, and a
  pass reads the history of the channels whose members it read. Who a member is (their
  email, and whether they are a person) is read at most
  `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS` before it is used, one member at a time or,
  for many members, from the workspace's member list. A member not read yet is left out
  of the list until a later pass reads them, so a large channel's first passes may admit
  only part of its members. Mining is off for these copies. In a pass, a channel's
  copies are:
  - **Kept** with their lists when the pass's member reads did not reach the channel,
    when Slack failed its check, or when Slack's channel listing failed or missed a
    followed channel with no lookup settling it, for as long as the channel holds the
    listing back (below). None of its history is read until a pass reads its members.
  - **Admitting nobody** when the source does not read the channel (stopped, past the
    follow limit, no longer an item, or left by the app), when its members read failed,
    or when it has more members than `LOOM_KNOWLEDGE_SOURCE_ACL_MAX_ENTRIES`
    (`members_over_limit`, and none of its history is read). In either of the last two
    the channel shows `failing` among the source's channels, with the code `unread` or
    `members_over_limit` (below). The source's other channels stay readable.
  - **Holding the listing back** when the channel's check, Slack's channel listing or
    its members read failed, until half of `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS` passed since its
    members were last read; then its copies admit nobody and the listing goes on without
    it. A channel whose members no pass read, or whose last read found it past the
    member limit, never holds it back.

  The source's listing is recorded once every channel's members were read and every
  copy's list written, with none of its writes still waiting to be published. Once the
  source's last listing is older than `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`, its
  copies admit nobody. Decisions are mined only when the source mines them: each is
  stored in the namespace's mirror and read only by the channel's current members. Its
  switch is the add's, or one a namespace admin sends alone later, and a channel waits
  for a notice that names mining as below ([Turning mining on](#turning-mining-on)).

- **Namespace access.** The copies live in the namespace and every reader of it finds
  them. Decisions are mined only when the source mines them.
- A channel that turns public, is shared with another organisation or is a group message
  is stopped and its copies are removed.
- Slack answers a private channel the app is not in as one that does not exist, so a
  deleted channel and one the app was removed from look the same, and both are taken as
  the app removed: the channel is stopped and nothing is removed; with members access its
  copies admit nobody. A followed one stops after two syncs, its copies retired, and is
  read again if the app rejoins. To remove a deleted channel's copies, remove the channel
  from the source.
- On `knowledge.source.list` and `inspect`, a member of a private channel sees that channel
  and its item in full, with the copies they may read in `documents`. A namespace admin sees
  each other channel's id, name, status, follow state, waiting and confirmation times and
  access list state, without a document count, so they can confirm a waiting channel, and
  the items with each channel's id alone. Anyone else sees neither the channel nor its id,
  and the follow item's counts without its patterns or the names of the channels past the
  follow limit or read by an older source. With namespace access every reader of the
  namespace sees the channels it reads, and only an admin sees a followed channel it does
  not read: one waiting for its notice, past the follow limit before it was read, read by an
  older source, or stopped ([channels per
  viewer](../features/knowledge.md#channels-per-viewer)). With sign-in off every caller is
  that admin, as for confirming a waiting channel.
- The work list names a private source's waiting channels to the namespace's admins, as
  for a public source.
- The incident for a private channel waiting for its notice names the source and how long
  it has waited, never the channel. A confirmation clears it at the next sync pass, so the
  incident can outlast a confirmation by one pass.

## Refusals

| Answer                                           | Why                                                                                                                                                                |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `BAD_CONFIG`, `reason` `members_not_notified`    | `members_notified` is missing on an add, an added or read-again channel, or a wider `backfill_days`: post `detail.notice` in each channel, then send it as `true`. |
| `BAD_CONFIG`, `reason` `scope_missing`           | An opt-out reaction on a token without `reactions:read`.                                                                                                           |
| `CONFIRM_REQUIRED`                               | A new opt-out reaction without `confirm`: send the source's name; `detail.documents` is how many documents the source holds.                                       |
| `RULE_UNCHECKABLE`                               | A rule by email or name on a token without `users:read.email` or `users:read` (`detail.missing_scope`).                                                            |
| `BACKEND_UNAVAILABLE`                            | The namespace's title could not be read, so the notice could not be built and the confirmed call wrote nothing: retry.                                             |
| `CREDENTIAL_REFUSED`, `reason` `scope_refused`   | The token holds a scope Loom does not allow (`detail.scope`).                                                                                                      |
| `CREDENTIAL_REFUSED`, `reason` `scope_missing`   | The token lacks `channels:history` or `channels:read` (`detail.scope`).                                                                                            |
| `CREDENTIAL_REFUSED`, `reason` `scopes_unknown`  | Slack did not say which scopes the token holds.                                                                                                                    |
| `CREDENTIAL_REFUSED`, `reason` `org_install`     | The app is installed for a whole Enterprise org.                                                                                                                   |
| `CREDENTIAL_REFUSED`, `reason` `rotating_token`  | Token rotation is on for the app.                                                                                                                                  |
| `CREDENTIAL_REFUSED`, `reason` `not_a_bot_token` | The credential is not an `xoxb-` token.                                                                                                                            |
| `CREDENTIAL_REFUSED`, `reason` `other_workspace` | The token belongs to another workspace than the source's.                                                                                                          |
| `SOURCE_UNREACHABLE`, `detail.channels`          | Each channel that cannot be read: `not_in_channel` (invite `@<detail.bot_name>`), `channel_private`, `channel_external`, `channel_not_found` or `archived`.        |
| `SOURCE_UNREACHABLE`, `reason` `rate_limited`    | Slack limited the requests, or the source's upstream budget refused one for longer than the check waits: retry after `detail.retry_after_s`.                       |
| 503 `OVERLOADED`                                 | Not every Loom process runs the build that knows Slack sources yet, or, for a `backfill_days` above 365, the build that knows the wider bound.                     |

## Sync

The sync worker runs only where `LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED=true`. Each turn
checks the token's scopes, then each channel, then reads it: a thread with replies
becomes one document, and a day's other messages one channel-day document, each with a
link to every message in Slack. New messages and threads appear at the next sync; a
reply to a thread started more than two days ago appears at the channel's next daily
read, within about a day. Decisions are mined from a document once it has been quiet for
six hours by default (`knowledge_mining_quiet_period_seconds`).

A message, thread or day of the last two days that is deleted or edited in Slack leaves
Loom, or is rewritten, at the next sync; an older one at the channel's next daily read.
Edits of replies are read again within about 20 hours for threads with a message in the
last 7 days, and within 7 days for older threads. The dashboard's source details, and
`loom knowledge source list` on standard error, say up to when Slack's deletions and
edits are reflected; the Sources row warns once that time is more than 26 hours old.
`knowledge.source.list` and `knowledge.source.inspect` answer the same times in the
source's `sync` block, each '' until it is first known:

| Field                                | Every change made in Slack before it is reflected                        |
| ------------------------------------ | ------------------------------------------------------------------------ |
| `slack_changes_reflected_at`         | deletions and edits a channel's history shows, in every readable channel |
| `slack_reply_edits_reflected_at`     | reply edits in threads with a message in the last 7 days                 |
| `slack_old_reply_edits_reflected_at` | reply edits in older threads                                             |

A channel a turn cannot read holds only itself. The turn reads the other channels and
ends `ok`, and the failing channel keeps its place, so the next turn reads it from where
it stopped. The turn fails only when no channel could be read, or when the app was
removed from a channel ([when a channel changes](#when-a-channel-changes)). Each
channel's health and the time every change in it before is in Loom show in the
source's details and in `sync.containers`; once a channel falls past the source's
freshness bound, the source reads `behind` and its Sources row names that channel
([a source's containers](../architecture/document-sources.md#a-sources-containers)).

When Slack asks Loom to wait, or the source's
[upstream budget](../architecture/upstream-budgets.md) refuses a request for longer than
the turn may wait, the turn ends `rate_limited` and the source's `sync.paused_until` shows
when that method's next request goes out. The pause holds back only that method: until
then a turn still sends the other methods' requests, and ends `rate_limited` again at the
paused method's first, which it does not send.

## When a channel changes

| What happened in Slack                          | What Loom does                                                                                       |
| ----------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| The channel became private                      | Stops reading it and removes the threads it read from it; read it again once it is public.           |
| The channel is shared with another organisation | Stops reading it and removes the threads it read from it; read it again once it is no longer shared. |
| The app was removed from the channel            | Stops reading it and removes nothing; invite the app back, then read it again.                       |
| The channel was deleted                         | Removes the threads it read from it; remove the channel from the source.                             |
| The channel was archived                        | Keeps its threads and reads nothing new.                                                             |
| The channel was renamed                         | Reads on, and names the channel anew in the titles of the documents it writes from then on.          |

On a source of private channels, a deleted channel is handled as one the app was removed
from ([private channels](#private-channels)).

Removal runs up to 500 documents a turn, and a document under a legal hold waits for the
hold's end.

### Read a channel again

Reading a channel again starts it from now, with the threads of the source's
`backfill_days`, and tells its members first, as adding a channel does. On the dashboard,
open the source's details (or **Read a channel again…** in the row's menu), press **Read
again…** on the channel, **Check**, post the notice, tick the box and press **Read
again**. With the server CLI:

```bash
loom knowledge source update --namespace eng --name eng-slack --read-again C0123ABCD
```

prints the notice and the command to run once it is posted, ending in
`--members-notified`. Over HTTP, send `read_again: ["C0123ABCD"]` with
`members_notified: true` to `knowledge.source.update`. A channel still private, shared,
deleted, archived or without the app is refused with `SOURCE_UNREACHABLE`, naming it.
After Read again, Loom still follows deletions in Slack of the threads it kept from
before.

## When the token is revoked

A turn whose token Slack refuses with `token_revoked`, `account_inactive` or
`team_access_not_granted` starts a clock, `sync.revoked_since`, and every later turn
refused with one of those words keeps it running. Slack answers these words for a token
whose app was removed from the workspace, whose bot user or workspace was deleted, or
that the workspace no longer lets in. After a day of such turns the source's status is
`credential_revoked`, its Sources row reads **Credential revoked**, and `ops.incidents`
lists it among the org's failing sources.

Once the clock has run `LOOM_KNOWLEDGE_SOURCE_REVOKED_PURGE_DAYS` (10 days by default, at
most 14), Loom deletes the source's live copies for good, as a privacy removal with the
cause `credential_revoked`: they leave every read at once, and `knowledge.restore`
answers `purged`. A document under a legal hold waits for the hold's end. A copy the
source had already retired, such as a document of a channel you removed from the source,
is not live: it stays restorable until its restore window ends, and its versions are
deleted 90 days after it was retired. When no live copy is left, Loom writes one
`knowledge.source.copies_purged` row to the audit log, naming the source, the cause and
how many documents were removed and deferred: the receipt. A signed-in reader of the
audit log reads it without the counts, since they count copies that reader may not read;
with auth off the counts are there. `sync.revoked_purge_at` says when the deletion is
due, and `loom knowledge source list` prints it on standard error with the command that
stops it:

```bash
loom knowledge source rotate --namespace eng --name eng-slack --credential-file app-token.txt
```

A rotation before then clears the clock and deletes nothing, and so does a turn whose
token passes or is refused with any other word, such as `invalid_auth`, which Slack also
answers for a call from outside the workspace's allowed IP ranges. A turn that gets no
answer about the token, a rate limit or a Slack outage, keeps the clock. Once the
deletion has begun, a rotation stops it and lets Loom read the source again, and
`knowledge.restore` cannot bring back what it deleted.

## Import older history

A source reads each channel back to its read floor. Older history, such as what Slack no
longer returns, comes from the workspace's export: `loom knowledge source import-archive`
uploads it, previews what it would write and, once you confirm, writes it at the
addresses live sync writes. Only a namespace admin imports, and only the public channels
the source reads live: the export's direct messages, group messages and private channels
are never read.

A workspace owner or admin exports the workspace from its settings (**Import/Export
Data → Export**) and downloads the ZIP file. Then preview the import:

```bash
loom knowledge source import-archive --namespace eng --name eng-slack slack-export.zip --dry-run
```

Before it uploads anything, the command checks that the source is a Slack source with no
import job under way (it names that job and the commands that follow and stop it), that
you are a namespace admin, that every Loom server runs a version that imports archives,
that the org does not already run its limit of import jobs
(`knowledge_source_archive_jobs_max_per_org`, 2 by default: run the command again once one
ends), and that the file is within the server's limits: `knowledge_source_archive_max_bytes`
(20 GiB by default) and 1,024 parts of 32 MiB. Over the size limit, export a shorter date
range, or ask an operator to raise `knowledge_source_archive_max_bytes`; over 1,024 parts,
which no setting raises, export a shorter date range. It then uploads the file in
32 MiB parts, one at a time, sending a part again when the server gives no answer or is
busy. `--channel` (a channel's ID or its name in the export, repeatable), `--since` and
`--until` narrow the import.

The source's sync turns read the export for the preview, and the command follows it,
printing how many day files it has checked. A Loom process reads one export at a time, in
about 1 GiB of memory at most. The preview then prints:

- the channels found and importable, the messages read and their threads, the documents
  the import would write and those live sync already holds;
- the messages skipped, by reason, in the dashboard's words with each reason's code: for
  example `live_window` (live sync reads from the channel's read floor on), `exists_live`
  and `already_imported` (an address that holds a copy is skipped, so importing the same
  export twice writes nothing), the source's exclusion list, rules, opt-out reaction and
  retention, `secret_refused`, `source_full` (the source's document bound) and
  `org_full` (the org's documents limit), each with what raises its limit: the setting
  `knowledge_source_max_documents` for the source, and for the org its own limit
  (`/v1/admin/tenant_quota.set`) or, for an org without one, the setting
  `org_default_max_documents`, which is no limit by default;
- the day files never read, by reason: direct and group conversations, and every day file
  of a channel the import does not read;
- each channel the source does not read live, and what to do: add it to the source,
  confirm its notice, or follow it again, then import again.

A preview takes its confirm for 24 hours, and a newer dry run of the source replaces it.
Without `--dry-run`, the command asks for the source's name at a terminal; `--confirm
eng-slack` confirms without asking. After `--dry-run`, or once you leave the command with
Ctrl-C (the job goes on), the command it prints picks the job up: `--job` waits for the
preview if it still runs, prints its counts and asks for the name.

```bash
loom knowledge source import-archive --namespace eng --name eng-slack \
  --job ai_0123456789abcdef01234567
```

The source's sync turns then write the documents, as the `imported` source class, and
`--wait` follows the import to its end. Library → Sources shows the job in the source's
**Jobs** section with the same counts, and `loom knowledge source inspect` lists up to
five of the source's jobs: the open one, a preview waiting for its confirm and those that
changed last. `--cancel <job>` stops a job, and what it wrote stays.
`--undo <job>` counts the documents the job wrote that nothing has rewritten since, asks for
the source's name and removes them, restorably, at most 2,000 documents per sync turn of
the source; a document live sync rewrote stays, and so does one a legal hold covers.
Importing the archive again brings removed documents back. The **Jobs** section offers
**Cancel** and **Undo** too, and its Undo asks for the source's name.

An imported thread follows the source's retention, exclusion rules, opt-out reaction and
keep-out entries as live history does, and leaves when its channel turns private, is
shared with another organisation or is deleted. Live sync does not check an imported thread
against Slack again, so a single message deleted in Slack afterwards stays as the export
held it: exclude the thread to take it out.

An author rule keeps an app's own posts out of the import as it keeps them out of live
sync. Add it with the app's member ID before the dry run
([author rules](#retention-exclusion-rules-and-the-opt-out-reaction)): it leaves out the
threads the app started and the app's messages in a channel-day. The rule reads the
writer's ID, which the export keeps even where it leaves out message metadata.

## Sizing

A Slack turn's calls take at most a quarter of a sync pass's 450-second start window.
Each workers pod runs up to `knowledge_source_sync_concurrency` sync turns at once (4 by
default), Slack sources and every other kind alike, and the upstream budget paces each
token's requests across them ([upstream budgets](../architecture/upstream-budgets.md)).
At the default settings a pass's start window holds about 5 typical Slack turns (a source
of 20 channels and about 500 messages a day) one after another. A pod runs 4 turns at
once, so it turns about 20 of those sources a pass. Past that, each source turns less
often than once a pass, its follow times fall behind, and the alert
`LoomSlackFollowBehind` fires:

- raise `knowledge_source_sync_concurrency`, or add a workers pod: under the Postgres
  authority every workers pod runs sync turns;
- split the sources over more Slack apps when one token's turns end `rate_limited`: each
  app has its own token and its own Slack limits;
- raise `knowledge_source_sync_max_pass_seconds`: each 600 seconds more holds about 5
  more Slack turns one after another, about 20 more sources a pass on a pod at the
  default concurrency;
- lower `knowledge_source_sync_full_interval_seconds`, so each channel's daily read
  starts sooner;
- set a retention period: a channel's daily read lists no day before its cut-off,
  where a narrower `backfill_days` still lists down to the oldest copy Loom holds.

A channel's daily read lists every message down to its read floor, `backfill_days` before
the channel was added or the retention's cut-off when later, and further down to the
oldest copy Loom holds of the channel, never past that cut-off. So a long window, or an
old, busy source without retention, needs more turns for it as it ages, and narrowing a
window does not shorten its reads while the older copies stay: a narrower window removes
none of them. A history call returns at most 999 messages: a channel with 25 messages a
day and a 3,650-day window without retention lists about 91,000 messages every day, some
90 calls where a channel added today with a 30-day window takes one. A daily read that
does not finish within `knowledge_source_sync_full_interval_seconds` goes on in later
turns, so the next one starts late, `slack_changes_reflected_at` falls behind, and the
Sources row warns once it is more than 26 hours old. Set a retention period to bound such
a source's daily reads. Writes count against the turn's own
`knowledge_source_sync_documents_per_turn` (500 by default): a busy thread is rewritten
at most once an hour, and the first reading of a channel's earlier threads writes them
all, as does the reading a wider window starts, over as many turns as that takes. When a
source's turns stop at the document limit (`cut_reason` `documents`) and its follow
times fall behind, raise it.

## Acceptance pass

`scripts/gates/slack_acceptance.py` runs a `slack` source against a test workspace and
checks what a fake Slack cannot show: Slack's real scopes header, rate limits and
`Retry-After`, edits, deletions, reactions and channel changes made through Slack's Web
API. It runs by hand, from a checkout with its development environment, and is not part
of CI. Each item of its results names the unit tests that check the same behaviour
against a fake Slack.

It needs:

- A test workspace, and in it a public channel used for nothing else.
- The app of [step 1](#1-create-an-internal-app) with every optional scope, installed
  and invited to the channel. Its bot token goes in `SLACK_ACCEPT_BOT_TOKEN`, the
  channel's ID in `SLACK_ACCEPT_CHANNEL`.
- A test member in the channel whose profile has an email address, and their user token
  (`xoxp-`) from a second internal app with the user scopes `chat:write`,
  `reactions:write` and `channels:write`, in `SLACK_ACCEPT_WRITER_TOKEN`. The pass posts,
  edits, deletes and reacts as that member, and creates, renames and archives one channel
  a run. Before it adds a channel to the source, the member posts there the notice Loom
  answers, and the pass then attests that it was posted (`members_notified`), as the
  person adding a source does.
- Optionally, in `SLACK_ACCEPT_WIDE_TOKEN`, the bot token of a third app that also holds
  `chat:write`, which Loom must refuse; and `SLACK_ACCEPT_BACKFILL_DAYS`, the source's
  window, 3 by default.
- A ClickHouse that is empty or that only this pass has used, in `LOOM_CH_HOST`,
  `LOOM_CH_PORT`, `LOOM_CH_USER` and `LOOM_CH_PASSWORD`: the sync worker reads every
  source it holds. Under the Postgres authority, also `LOOM_STORAGE_AUTHORITY` and
  `LOOM_PG_DSN`, and `LOOM_PG_DURABILITY=local` for a Postgres with no synchronous
  standby.

```bash
export SLACK_ACCEPT_BOT_TOKEN=xoxb-… SLACK_ACCEPT_WRITER_TOKEN=xoxp-… SLACK_ACCEPT_CHANNEL=C0123ABCD
export LOOM_CH_HOST=localhost LOOM_CH_PORT=18123 LOOM_CH_USER=loom LOOM_CH_PASSWORD=…
python scripts/gates/slack_acceptance.py --work /tmp/slack-accept-1 --out slack-accept.json
```

The script starts this checkout's server on a free loopback port with sign-in off, the
sync worker on with a 60-second interval, and no language model. The server applies the
migrations as it starts, gets none of the caller's other `LOOM_*` variables, and writes
its logs to the `--work` directory, which must not exist yet. The items run in this order:

| Item                       | What the pass does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| -------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `scopes`                   | Reads the bot token's `x-oauth-scopes`, checks them against the allowed list and dry-runs the add; with `SLACK_ACCEPT_WIDE_TOKEN`, the add must be refused `scope_refused`, naming the scope.                                                                                                                                                                                                                                                                                                                              |
| `pacing`                   | Sends `conversations.info` (Tier 3) and `users.info` (Tier 4) through Loom's Slack client and the upstream budget for over a minute each: neither may go more than 5% faster than its tier, and Slack must answer none of them with a rate limit.                                                                                                                                                                                                                                                                          |
| `backfill_restart`         | Adds the source with `knowledge_source_sync_documents_per_turn` at 3 over six threads the pass keeps in the channel, older than the last two days every sync lists, so that the channel's first daily read alone writes them. Once a recorded turn wrote some of them, it restarts the server without that cap: the daily read must go on where it stopped and end dated by its start before the restart, with each thread written once. The first run posts those threads; the item is skipped until they are old enough. |
| `participant_email`        | A thread the pass posts must name the test member with the email `users.info` answers: the email a [participant's review](../features/memory/history-and-provenance.md#reviewing-a-decision-decisionreview) matches.                                                                                                                                                                                                                                                                                                       |
| `edits_deletions`          | Edits and deletes thread starters, replies and channel-day messages: the copies must change at the next sync, a reply edit must be held once `slack_reply_edits_reflected_at` passes it, and a full sync must move `slack_changes_reflected_at` past them.                                                                                                                                                                                                                                                                 |
| `old_reply_edits`          | Edits the reply of a thread more than eight days old and waits for `slack_old_reply_edits_reflected_at`. The first run posts that thread and keeps it; the item is skipped until it is old enough.                                                                                                                                                                                                                                                                                                                         |
| `optout_reaction`          | Sets the opt-out reaction, reacts on one thread before it is read and on another after it is read, takes the second reaction off, then clears the setting: the first thread must stay out until then, and the second must leave and come back, as [the opt-out reaction](#the-opt-out-reaction) says.                                                                                                                                                                                                                      |
| `channel_renamed_archived` | Creates a channel, adds it, renames it and archives it, checking each change as [when a channel changes](#when-a-channel-changes) says.                                                                                                                                                                                                                                                                                                                                                                                    |
| `retry_after`              | Sends `conversations.history` until Slack answers 429, and keeps it limited while a sync turn runs: the turn must end `rate_limited` with `sync.paused_until` near the `Retry-After`, and the turn after the pause must end `ok`.                                                                                                                                                                                                                                                                                          |
| `channel_made_private`     | Manual: Slack's Web API makes a public channel private only through its admin methods, on an Enterprise org.                                                                                                                                                                                                                                                                                                                                                                                                               |
| `participant_confirms`     | Manual: confirming a mined decision needs a person signed in and a language model.                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `org_install`              | Manual: an app installed for a whole org needs an Enterprise org.                                                                                                                                                                                                                                                                                                                                                                                                                                                          |

The results file holds, for each item, its status (`pass`, `fail`, `skipped` with the
reason, or `manual` with a person's steps), when it started, how many seconds it took,
what it saw and the unit tests that cover it; the script exits 1 when an item failed. An
item is skipped, not failed, when Slack refuses a request of the pass's own, such as a
workspace that does not let members create channels, or answers it with something other
than a Slack answer, such as an error page. A reply round re-reads about one thread with
a message in the last 7 days a sync turn on a small channel, so `edits_deletions` waits
up to an hour for it. At the end the pass removes the source, archives the channel it
created if `channel_renamed_archived` did not, and deletes what it posted in the test
channel, except the threads it keeps for later runs: the older thread and the six
threads of `backfill_restart`. The source's window is
`SLACK_ACCEPT_BACKFILL_DAYS`, widened to reach the kept threads the run uses. A run whose
kept threads are more than 30 days old posts a new set beside them, which later runs use
once it is old enough, so the window stays a few weeks long.
