# Branch inheritance

Loom indexes each branch of a repository in its own namespace
([repositories with several branches](repository-branches.md)). A branch is read by whoever
reads its repository's trunk unless the branch is classified differently, has a stricter
join rule, or is set not to. A reader of the trunk then needs no grant on each new branch,
and a branch that must stay narrower stays narrower.

## The trunk

One repository is one org and one repository key: the remote's host, owner and name
(`repo_key` in `server/code/domain/index/remote.py`), whatever mirror each entry fetches
into. A branch added from the Repositories page beside an operator's entry fetches into a
mirror of its own and is a branch of that entry's repository. A fork has another key, so it
is another repository.

The trunk is the repository's entry on `master` or `main`, or an operator entry configured
with `"trunk": true`. Of two, the first by namespace is the trunk. A repository with no such
entry has no trunk, and none of its branches takes any readers but its own.
`repos.entry_index()` (`server/code/domain/index/repos.py`) holds each entry with its
repository's trunk and each trunk's branches. It is built again only when the configured
entries change.

## When a branch takes its trunk's readers

A branch takes its trunk's readers when all three hold (`inheritance.blocked_by` in
`server/code/domain/inheritance.py`):

1. It is classified as its trunk is: both restricted, or both standard. An org-readable
   entry is standard. The classification is the entry's, or the directory row's when that
   one is restricted.
2. Its join rule is no stricter than the trunk's, in the order `open`, `approval`,
   `closed`. The rule is the directory row's effective one (`effective_join_policy`), read
   with the org's classification snapshot (`namespace_classification.code_join_policy`).
3. Its `inherits_trunk_access` holds.

`code.repos` states the outcome for each branch it lists. `inheritance` is `inherits`,
`from_upgrade` (the branch will inherit once every live process runs this release), or
`off`. An `off` branch names its reason in `inheritance_blocked_by`:

| Reason           | Meaning                                                            |
| ---------------- | ------------------------------------------------------------------ |
| `classification` | the branch and its trunk are classified differently                |
| `join_policy`    | the branch's join rule is stricter than the trunk's                |
| `unknown`        | a join rule or the org's classification snapshot could not be read |
| `undecided`      | the registry row is not decided yet; it reads as no until it is    |
| `field`          | `inherits_trunk_access` is false                                   |

The first reason that applies is named. A reason a maintainer cannot lift by setting the
value comes before `field`. A trunk, and an entry whose repository has no trunk, carry
empty fields.

## The stored value

`loom.code_repos.inherits_trunk_access` holds 0 (no), 1 (yes) or 2 (undecided), in
ClickHouse and in the Postgres head. A row written before the column existed, or by a
build that does not know it, reads 2.

- `code.repo.add_branch` stores the call's `inherits_trunk_access`, true unless the call
  says otherwise. False closes the new branch to the trunk's readers from creation.
- `code.repo.add` stores 2.
- An operator entry takes its `inherits_trunk_access` key. An entry without the key takes
  the rule below at each read. A maintainer's access row whose value is decided wins over
  the key and survives restarts.

The code-repos refresher (`server/code/app/index/inheritance_decide.py`) decides each
undecided registry branch once. A restricted branch, and a branch whose join rule is
stricter than its trunk's, get 0. Every other branch gets 1. One replica decides at a time,
under a cluster lease. Each decision reads the row again under the account claim every
whole-row writer holds and writes only a row still undecided, so a value a maintainer wrote
meanwhile is kept. A branch is left undecided while its repository has no trunk, and while
either join rule is not in the snapshot yet: a directory row a new branch has not
registered yet would otherwise close the branch for good.

Each decision goes through the governance journal (`governed_write`). A 0 is a restrictive
record written before the change, and a 1 is a widening record written after it. Each
decision also writes the audit event `code.repo.inheritance_decided`.

## The fleet gate

Readers apply inheritance only once every live process runs the release that adds the
column: `machines.fleet_at` with `INHERITANCE_MIGRATION`
(`server/code/app/index/inheritance_state.py`). An older process reads no branch through
its trunk, so two processes would otherwise answer one read differently. The refresher asks
the fleet at each registry read, and the gate reads the answer with no I/O. A fleet that
cannot be read turns inheritance off, and so does a process below the release that joins
after a rollback. The decider runs before the gate opens, so `code.repos` shows the decided
values during the rollout.

## Admission

The gate decides a request in `authz._check_caller`. A viewer read of a branch that its
own grants and claims refuse is checked again on the trunk the directory names
(`directory().trunk_of`). A direct grant on the trunk, a claim that names it, a join, an
org-readable entry, and a delegated or acting-for read within its ceiling all admit the
branch as they admit the trunk. The branch's grant, read once, is not reused for the trunk:
the check reads the trunk's own.

- A write, an admin op and a collection are never decided on a trunk.
- A refusal on the trunk raises the branch's own refusal. The caller's error names the
  branch and never the trunk, so a refusal says nothing about which repository a branch
  belongs to.
- A trunk that cannot be told, because the org's classification snapshot cannot be read,
  refuses as the branch did and marks the refusal unverified, the server's.
- `authz.restricted_verdict` answers a branch's restricted check on its trunk the same way.
- `resolve_my_namespaces` lists each inheriting branch after a trunk the caller reads,
  where the gate admits it (`directory().inheriting_branches`).

## Mixed versions and rollback

While builds N-1 and N serve side by side ([rolling upgrades](rolling-upgrades.md)), no
process applies inheritance. A build N-1 process copies an existing row whole when it
changes its access or removes it, so a value N decided survives. A row N-1 writes anew
reads 2 and is decided again.

A rollback below the release stops inheritance at the next registry read of each process
that still runs N. The column stays, and readers apply it again once every process runs N.

## Source entry points

| Path                                              | Holds                                                               |
| ------------------------------------------------- | ------------------------------------------------------------------- |
| `server/code/domain/inheritance.py`               | The three conditions, the decided value and the reasons.            |
| `server/code/domain/index/repos.py`               | `entry_index`, `is_trunk`, `trunk_entry` and the operator keys.     |
| `server/code/app/index/inheritance_decide.py`     | The refresher's decision of undecided rows.                         |
| `server/code/app/index/inheritance_state.py`      | The fleet gate.                                                     |
| `server/identity/app/directory.py`                | `trunk_of`, `inheriting_branches` and the state `code.repos` lists. |
| `server/identity/app/namespace_classification.py` | The code join rules kept with the classification snapshot.          |
| `server/auth/authz.py`, `server/auth/context.py`  | The trunk check and the listing of readable namespaces.             |
