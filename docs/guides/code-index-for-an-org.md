---
title: Index repositories once for everyone in an org
description: An administrator lists the repositories to index and marks them readable by the org. Each member's coding-agent session in a checkout of one then reads its code index with no step of the member's own.
---

# Index repositories once for everyone in an org

An administrator of a shared Loom lists the repositories to index and marks them
readable by the org; each member's coding-agent session in a checkout of one then reads
its code index with no step of the member's own. This guide gives the administrator's
five steps, what a member's session does by itself, and what each of them sees when
something is missing.

Loom indexes the repositories an administrator names, one entry for each branch. No
setting takes an owner or a pattern and indexes every repository that matches it.

## The administrator's five steps

These steps use operator entries, the path on which a member needs no grant. Adding a
repository from the dashboard builds its index without a shell, but each member then
joins it once ([the other path](#adding-from-the-dashboard-instead)).

1. **List the repositories.** Put one object for each branch in `LOOM_CODE_REPOS_JSON`,
   with `org_readable` on each entry, or set `LOOM_CODE_ORG_READABLE=true` for all of
   them. `org` is the org the members' tokens carry: `LOOM_SELF_SIGNUP_ORG` where
   members sign up from the plugin. Set `LOOM_CODE_GITHUB_TOKEN`, or an entry's
   `github_token`, for a private remote.

   ```bash
   LOOM_CODE_REPOS_JSON='[
     {"org": "acme", "namespace": "code-widgets", "repo": "acme/widgets",
      "git_branch": "main", "org_readable": true},
     {"org": "acme", "namespace": "code-gadgets", "repo": "acme/gadgets",
      "git_branch": "main", "org_readable": true}
   ]'
   ```

   The other fields, a remote on another host and a private certificate authority are
   in the [runbook](../operations/code-index-operations.md#configure-the-entry).

2. **Restart the server and the workers**, then check that the value parsed: the gauge
   `loom.code.repos_config_errors` is 0, and `loom doctor` names a clone directory
   that is missing.

3. **Build each entry's first index.** A configured entry is not indexed until this
   runs, so a private repository can be restricted first
   ([the order for a private repository](../operations/code-index-operations.md#configure-the-entry)).

   ```bash
   docker exec loom-workers loom code backfill --namespace code-widgets --org acme --embed
   ```

4. **Leave the poller on.** The `code_ingest` worker (`LOOM_CODE_INGEST_ENABLED`, on by
   default) fetches every entry each `LOOM_CODE_INGEST_INTERVAL_SECONDS` (120) and
   indexes the files a push changed. A deployment that switches it off calls
   `code.refresh` from the repository's pipeline instead
   ([freshness](../features/code-index/freshness.md#trigger-only-deployments)).

5. **Check what is indexed, how fresh it is and what it cost.**

   | Question                    | Where                                                                                                                                                                                                    |
   | --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
   | Which entries are indexed   | `code.repos`, or the dashboard's Repositories page: `stage`, `git_head`, `counts`                                                                                                                        |
   | How fresh                   | `indexed_at`, `clone_fetched_at` and `fetch_overdue` on the same rows; `/v1/health` reports `code_repos_untriggered` when nothing indexes a configured entry after a push                                |
   | Whether search uses vectors | `embedding_coverage` and `searchable` on the same rows                                                                                                                                                   |
   | What it cost                | `cost.summary` with `group_by: ["namespace"]`: the `code_ingest` worker records what each commit it indexes spent under the entry's code namespace ([cost](../features/observability/cost-and-usage.md)) |

No setting caps what an index may spend. Its size bounds it: a file over
`LOOM_CODE_INGEST_MAX_FILE_BYTES` is not chunked, the paths an entry's `exclude` and
`embed_exclude` name are not embedded, and after the first index only the files a
commit changed are read again.

## What a member does

Nothing beyond [installing the plugin](../features/integrations/claude-code.md#install)
and opening a session in a checkout. The session then:

1. reads the checkout's git remotes and reduces each to its last two path segments,
   lower-cased (`owner/name`), without the scheme, the user, the port, a trailing slash
   or `.git`, so an SSH and an HTTPS remote of one repository are the same candidate;
2. asks `code.repos` for those candidates: `origin` first, then `upstream`, then the
   other remotes;
3. takes the first one whose index the member's token reads, the checkout's own branch
   when it is indexed and the base branch otherwise, and sends that code namespace with
   every code call of the session.

A fork on GitHub with no index of its own resolves to its parent's index. A member
needs no grant on an org-readable entry: any token of the org reads it, and writes
still need a grant ([who can read](../features/code-index/repositories.md#who-can-read)).

| A remote that does not match                                        | What to do                                                                               |
| ------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| a mirror under another owner or name                                | set the plugin's `code_repo` option, or `LOOM_CODE_REPO`, to the indexed `owner/name`    |
| a host whose SSH and HTTPS paths for one repository end differently | the same option, or a second remote in the checkout that ends as the entry's `repo` does |
| a fork on a host other than GitHub                                  | add the indexed repository as the checkout's `upstream` remote                           |

## What a member sees when a step is missing

The session's first lines say which case holds.

| The session says                                                         | Cause                                                                                              | Who acts                                                                                    |
| ------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| nothing about the code index, or the checkout's code namespace           | the index is read                                                                                  | nobody                                                                                      |
| `… is indexed here as <namespace>, but this account does not read it: …` | the entry is neither org-readable nor joined; the line names the step the entry's join policy asks | the member joins or asks on the Repositories page, or the administrator sets `org_readable` |
| `… is not an indexed repository.`                                        | no entry of the member's org matches a remote, or the entry is closed to the member                | the administrator lists the repository, or the member names it (table above)                |
| `the repository lookup did not answer within the hook's bound`           | the server was slow or unreachable                                                                 | nobody: the next session asks again                                                         |

An entry that is listed and has no first index yet is matched like any other and has
nothing to answer from until step 3 has run: `code.repos` shows it with an empty
`git_head`.

## Adding from the dashboard instead

**Repositories → Add repository** (`code.repo.add`) needs no shell: the `code_ingest`
worker clones the repository and builds the first index itself. It needs the
[repository-job sandbox](../operations/code-index-operations.md#repository-job-sandbox),
an org holds at most `LOOM_CODE_SELF_SERVICE_MAX_REPOS` (20) such entries, and
`LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY=true` leaves the add to platform admins
([adding repositories](../features/code-index/repositories.md#self-service-repositories)).

An entry added this way is never org-readable. With the join policy `open`, each member
joins it once on the Repositories page, and with `approval` a maintainer answers each
request. The member's session names that step in its first lines.

## Related

- [Adding repositories](../features/code-index/repositories.md) and
  [who can read](../features/code-index/repositories.md#who-can-read)
- [Code index operations runbook](../operations/code-index-operations.md)
- [The Claude Code plugin](../features/integrations/claude-code.md)
- [Tokens and grants](tokens-and-grants.md)
