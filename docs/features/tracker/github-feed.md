# Maintain a GitHub tracker record

`loom tracker-feed` copies repository issues, pull requests, issue comments and inline
review comments into a team's dedicated ClickHouse database. Loom reads the resulting
views through a [read-only tracker source](record-contract.md). The team owns the copied
content, backups and erasure. The job makes no model or embedding calls.

## Prepare the record

Use an empty database with a stable database UUID, separate from the Loom deployment
database. Give a dedicated writer permission to create tables and views and to read and
insert rows in that database. Keep its credentials separate from the tracker reader.

```sql
CREATE DATABASE team_feed;
CREATE USER feed_writer IDENTIFIED BY '…';
GRANT CREATE TABLE, CREATE VIEW, SELECT, INSERT ON team_feed.* TO feed_writer;
GRANT SELECT ON system.columns TO feed_writer;
GRANT SELECT ON system.databases TO feed_writer;
GRANT SELECT ON system.tables TO feed_writer;
CREATE USER feed_reader IDENTIFIED BY '…' SETTINGS readonly = 2;
GRANT SELECT ON system.columns TO feed_reader;
```

Supply the writer password as `LOOM_TRACKER_FEED_WRITER_PASSWORD` through the scheduler's
secret facility. Run the CLI with the same Loom deployment configuration used by the
serving process, including its ClickHouse connection and secret root.
Set `LOOM_TRACKER_ORG` to the organization being initialized. The CLI verifies direct
writer grants before use and refuses roles, grant options and authority outside this
database, apart from those three system metadata tables.

```bash
loom tracker-feed init --org acme --host record.example --database team_feed \
  --writer-user feed_writer
```

Initialization creates `github_issues`, `github_prs` and `edges` as definer views.
Grant the reader access only to those views:

```sql
GRANT SELECT ON team_feed.github_issues TO feed_reader;
GRANT SELECT ON team_feed.github_prs TO feed_reader;
GRANT SELECT ON team_feed.edges TO feed_reader;
```

[Register the tracker source](record-contract.md#adding-a-tracker-source) in views mode
using `feed_reader`. Include each repository in the source's namespace allowlist and
use restricted namespaces for private records. Set the deployment's `LOOM_TRACKER_ORG`
to the same organization. Source registration keeps its existing host, credential and
contract checks. HTTP and private addresses require the development private-host
setting; production connections use HTTPS.

## Configure and schedule a repository

The feed reads a repository with one of two credentials: an application key, from which
every run mints its own token, or a sealed read-only token. Copied repository identities
keep the spelling in the registered source's allowlist, so namespace filters match even
if API capitalization differs.

### With an application key

Create a GitHub App whose repository permissions are Metadata, Issues and Pull requests,
all read-only, and install it on the repository's owner. Mount its private key as a file
through the scheduler's secret facility, then configure one allowlisted repository and
schedule `sync` with the same three values:

```bash
loom tracker-feed configure --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer --max-pages 5 \
  --app-id 123456 --installation-id 7654321 --app-key-file /run/secrets/feed-app.pem
loom tracker-feed sync --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer \
  --app-id 123456 --installation-id 7654321 --app-key-file /run/secrets/feed-app.pem
```

`--app-id` is the application's id or client id and `--installation-id` the id of its
installation on the owner. Each value can come from its variable instead:
`LOOM_TRACKER_FEED_APP_ID`, `LOOM_TRACKER_FEED_INSTALLATION_ID` and
`LOOM_TRACKER_FEED_APP_KEY_FILE`. A flag wins over its variable.

At each run the job reads the key file, signs an assertion that lasts ten minutes and
asks for an [installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)
restricted to the configured repository. That token expires after one hour and a run
lasts at most 120 seconds, so nothing refreshes a token between runs. The key and the
token stay in the job's memory: neither is written to the record, to ClickHouse or to a
log. The record stores nothing about the application, and the repository's row holds no
sealed token.

- A token whose permissions include anything but read, or that states no permissions,
  is refused before any read. Remove the write permission from the application.
- A missing value among the three, or a key file that is missing, unreadable or empty,
  refuses the run before it connects to anything. Such a run hides nothing: the
  repository's rows stay visible until their visibility observation expires, as for
  any feed that stops.
- When GitHub refuses the token during a run, the run mints one more token and scans
  the interrupted stream again from its stored cursor. A second refusal fails the run.
- Given the three values, a run ignores a token sealed for the repository and says so in
  one line on standard error. Run `configure` with the three values to remove the
  sealed token. `configure` given a token as well, by `--read-only-token`, `--token-env`
  or a set token variable, seals none and names the variable it did not read in one
  line on standard error.
- A repository with no sealed token needs a record of schema version 3. Run the same
  `init` command again to upgrade an older record, after every scheduled feed job runs
  a build that reads version 3: an older job refuses the upgraded record.
- The three values apply to GitHub repositories. A [Linear team](linear-feed.md) given
  them is refused.

### With a sealed token

Create a read-only fine-grained token restricted to the repositories being copied. It
needs Metadata, Issues and Pull requests read permissions. `--read-only-token` is the
operator's permission attestation; the CLI cannot certify the absence of write grants
from a successful request or token prefix.

Supply that token as `LOOM_TRACKER_FEED_GITHUB_TOKEN` through the secret facility, then
configure one allowlisted repository:

```bash
loom tracker-feed configure --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer --read-only-token --max-pages 5
loom tracker-feed sync --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer
```

Configuration seals the token in the team's feed database. Sync needs the writer
password and deployment secret root; it does not need the token environment variable.
Use `--writer-password-env` or `--token-env` to select another credential variable.
During a root-secret rotation, successful metadata writes reseal credentials opened by
`LOOM_JWT_SECRET_PREVIOUS`. Complete a successful turn before retiring the previous root.

### Schedule

Schedule `sync` every five minutes or more frequently. Visibility observations expire
after 15 minutes, hiding the repository if checks stop succeeding. Each job has a
120-second limit and reads at most `--max-pages` pages per stream, with 100 items per
page and a budget of 2 to 100 pages. The final page's timestamp boundary is replayed;
the minimum leaves a preceding page from which to make progress.
A capacity error leaves the cursor unchanged; raise
the bounded page budget or shorten the repository's backlog before retrying. Counts
on standard output report processed rows, including replayed rows.

## Visibility and erasure

Every stream verifies the repository's immutable identity and current visibility.
Failed checks hide its views. Each item and comment keeps the observation's privacy
classification with its content. The views use the most restrictive classification
from the repository, item and stored comments, including when those tables reach a
replica at different times. This is a polling observation with a bounded expiry,
rather than an instant permission mirror. Normal tracker privacy and direct grant
checks still apply.

When a repository becomes public, configuration or sync resets its cursors and
scheduled turns replay all streams within the same page budget. An item becomes public
after its row and stored comments have been refreshed under public observations.
Deleted upstream rows require erasure of the retained copies; replay cannot refresh them.

Bodies include up to 32,768 item characters and the 64 most recently updated comments,
with up to 2,048 characters per comment. Review requests and test evidence remain
unknown when the source does not provide that evidence.
The views' `updated_at` tracks item and comment publication in the record, so a comment
imported after its item remains visible to incremental tracker reads.

Incremental lists do not report deletions. To erase copied content, stop every scheduled
writer, erase the affected raw rows, comments and repository configuration, cursors and
provider marker (`feed_providers`), and exclude the repository before restarting.
Dropping a Loom namespace removes Loom's derived data; it does not erase the team's
database or backups. Initialization binds a record to one deployment and organization.
Use a separate record for another deployment.

The same record can also hold Linear teams; see the [Linear feed](linear-feed.md).
See the [feed architecture](../../architecture/github-feed.md) for cursor boundaries,
concurrency and ownership.
