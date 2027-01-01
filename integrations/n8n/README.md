# Loom nodes for n8n

Loom Chat Memory keeps an n8n AI Agent's conversation history in your Loom deployment.
The Loom action node remembers facts, recalls memories and searches knowledge documents;
it can also connect to an AI Agent as a tool. Data stays in your Loom deployment on
ClickHouse or Postgres. These nodes add no database or cache.

> **This is not an officially supported ClickHouse product.** [Details](https://github.com/ClickHouse/loom/blob/main/README.md#support)

This package targets self-hosted n8n. It bundles Loom's SDK and its framework libraries;
it is not verified for n8n Cloud. The node callbacks and the framework memory interface
are tested with `n8n-workflow` 2.47.2, `@langchain/classic` 1.0.27 and
`@langchain/core` 1.4.0. A full n8n application is not part of the automated tests.

## Install

Needs Node.js 24 and a self-hosted n8n deployment using `n8n-workflow` 2.47.
Install `@clickhouse/n8n-nodes-loom` from n8n's Community Nodes settings after the
package is published, then restart n8n.

To build and install from this repository:

```sh
cd integrations/n8n
corepack pnpm install --frozen-lockfile
corepack pnpm check
corepack pnpm pack --out loom-nodes.tgz
```

Install the tarball into your n8n community nodes directory with `npm install
/path/to/loom-nodes.tgz`, then restart n8n. See
[n8n's manual installation guide](https://docs.n8n.io/integrations/community-nodes/installation/manual-install/).

## Configure

Create a Loom API credential with your Loom server URL and a writer token for the
namespace. The URL must be reachable from the n8n worker. Use HTTPS outside a private
development network. n8n keeps the credential; the node sends the token only to that
server. The credential's connection test checks the authenticated `/v1/me` route.

Set Organization, Namespace and Agent Name on each node. User ID filters that user's
memories. Leaving it empty writes shared memories and Recall searches every user
allowed by the token in this namespace. Token grants enforce access. Give mutually
untrusted users separate namespaces and restricted tokens.
Surrounding whitespace is removed from User ID before reads, writes and history lookup.

- **Loom Chat Memory:** connect its Memory output to an AI Agent's Memory input. Set
  Session ID to a conversation identifier, such as `{{ $json.sessionId }}` from a Chat
  Trigger. Workflow ID, user and session identify the history, so another workflow or
  user with the same session ID has its own history. Context Window Length controls how
  many previous interactions the agent sees; older messages stay stored until cleared.
  The history's reads send Per-Item Content: Own Only (the default), None or All
  Readable. A turn drawn from documents read through their own access lists comes back
  when the token may read each of them: under All Readable, and under Own Only when the
  history's token saved it. Under either, a turn Loom kept for the token's person comes
  back under any user the history names; under None no such turn comes back. Clearing
  reaches the turns the history reads back, so under None such a turn stays, and under
  Own Only one another token saved. A saved turn Loom kept where the history does not
  read it back, in another namespace or, under None, anywhere, is written to the
  execution's memory log and the n8n log. Once an answer to the history, or to a Loom
  node that names the same Session ID and User ID, carries `mirrored` (it served content
  read through a document's own access list), the history neither reads nor saves any
  more turns of that conversation: it loads an empty history, and writes why to the same
  logs. The read whose answer carried the mark returns what it read. Clearing still
  reaches the conversation's turns. It keeps the protected conversations in the
  workflow's static data, which n8n stores across the executions of an active workflow
  but not of a manual run. It records a protected conversation's use (a refused read or
  turn, or such an answer) at most once a day and forgets the conversation 30 days after
  the use it last recorded, so the static data holds only the conversations in use. n8n
  saves an active workflow's static data whole when an execution that changed it ends,
  so of two executions that overlap, the one that ends last decides what is kept: a
  conversation the other protected in the meantime saves its turns again until an answer
  marks it once more.
- **Loom:** select Remember, Recall or Search Knowledge. Remember takes a memory key and
  text value; the searches take a query and result limit. Session ID names the
  conversation a Loom Chat Memory of the same workflow keeps (`{{ $json.sessionId }}` by
  default): an answer that carries `mirrored` stops that memory reading and saving its
  turns. Connect it as an agent tool or use it as an action in a workflow. A Loom refusal
  fails the node unless n8n's continue-on-fail option is selected, in which case it
  returns an error item.

Conversation messages are episodic memories, kept verbatim rather than extracted into
facts. Independent processes can resume one history; simultaneous writers have no
transaction across a whole turn. The memory adapter's `clear()` removes only that
workflow/user/session's messages. It does not remove memories written by Remember.

## Check

```sh
corepack pnpm check
LOOM_BASE_URL=http://localhost:7790 corepack pnpm test
```

The first command builds, lints and runs fake-server tests. The local-server test skips
unless `LOOM_BASE_URL` is set; point it only at a private development Loom. It writes,
resumes and clears a conversation, including a long message and a second user's empty
history. No model provider is called.

## Publishing

The repository's `n8n-publish.yml` workflow checks pull requests and publishes on an
`n8n-vX.Y.Z` tag matching this package's stable version, independently of a Loom release.
For version `0.1.0`, push `n8n-v0.1.0` on the reviewed commit after its CI checks pass.
On a final Loom release, `release.yml` calls this workflow after the installer and
signature checks pass. It skips versions already on npm. Candidates do not publish.

npm requires the package to exist before configuring trusted publishing.

The package requires [npm provenance](https://docs.npmjs.com/generating-provenance-statements/#provenance-limitations)
from its first version. Before tagging, an npm organization administrator must arrange
a first upload from a GitHub-hosted Actions runner in this repository with
`id-token: write` and permission to create the package on npm. On the checked tag,
download the `n8n-package` artifact from the tag's run and run
`npm publish ./package.tgz --provenance --access public` on the runner.
A local dry run skips provenance generation. Once the upload succeeds, re-run the
failed job to confirm the version. That check skips publication and cannot validate
a new trusted publisher.

For subsequent versions, use GitHub OIDC. Within 48 hours before a workflow first
publishes a new version, an npm organization administrator registers that workflow
for `@clickhouse/n8n-nodes-loom`, repository `ClickHouse/loom`, environment
`npm-n8n`, with direct `npm publish` allowed. Register `release.yml` for a Loom
release and `n8n-publish.yml` for a standalone tag, each when it has a new version
to publish. An [unvalidated registration expires after 48 hours](https://docs.npmjs.com/trusted-publishers/#trusted-publisher-configuration-expiry).

Verify the published version and provenance before submitting it for a
community listing. Publication does not establish n8n Cloud verification.

Source and issues: [ClickHouse/loom](https://github.com/ClickHouse/loom).
