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

The trunk is chosen by who configured it, never by name order
(`_repository_trunk` in `server/code/domain/index/repos.py`):

1. An operator entry configured with `"trunk": true`.
2. Else, when the repository has operator entries, the operator's entry on `master` or
   `main`. A repository with operator entries takes its trunk only from them: with none
   marked and none on `master` or `main`, it has no trunk, whatever the page added.
3. Else, for a repository added from the Repositories page, the registry's entry added
   with `trunk`.
4. Else the registry's entry on `master` or `main` registered first.

A writer may add any repository's `main` from the page and is the admin of what they add,
so a registry row is never the trunk of a repository the operator configured, and never
displaces a registry trunk registered before it: `code.repo.add` and
`code.repo.add_branch` refuse `trunk` (`TRUNK_EXISTS`) where the repository has a trunk or
an operator entry. Where a step finds two candidates (two
entries marked `trunk`, two operator entries on `master` and `main`, or two registry
entries on those branches registered in the same second) the repository has no trunk: its
branches keep their own readers, and `code.repos` names `several_trunks`. A repository
with no candidate has no trunk either, and none of its branches takes any readers but its
own. An entry on `master` or `main` that is not the trunk is no branch of it.

A branch registered before its registry trunk takes none of that trunk's readers, and
`code.repos` names `newer_trunk`: its value was set while the repository had no trunk, or
another one, so a writer who adds `main` to a repository registered on another branch
reads none of the branches already there. A registry row's `created_at` gives the order;
an operator's trunk counts for every branch.

`repos.entry_index()` holds each entry with the trunk whose readers it may take, and each
trunk's branches. It is built again only when what the entries derive from changes: a
registry read that replaces the snapshot, or the operator's configuration, compared by its
JSON and its scalar entry. A lookup builds that scalar entry from the settings, compares
and reads a dictionary, with no JSON parse and no `stat` of a clone directory.

This trunk is not always the entry whose namespace holds the repository's documents. That
one is `repo_host`'s, the first of the remote's entries in the Repositories page's order:
the entry on `master` or `main` first by namespace, else the newest release branch, else
the first by name ([repositories with several branches](repository-branches.md)).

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
`from_upgrade` (the branch will inherit once every live process runs migration 339), or
`off`. An `off` branch names its reason in `inheritance_blocked_by`:

| Reason           | Meaning                                                                                       |
| ---------------- | --------------------------------------------------------------------------------------------- |
| `several_trunks` | more than one entry could be the repository's trunk, so it has none                           |
| `newer_trunk`    | the trunk was added from the page after the branch                                            |
| `classification` | the branch and its trunk are classified differently                                           |
| `unknown`        | a join rule or the org's classification snapshot could not be read                            |
| `join_policy`    | the branch's join rule is stricter than the trunk's                                           |
| `undecided`      | the registry row is not decided yet; it reads as no until it is                               |
| `field`          | `inherits_trunk_access` is false, or the branch is a restricted operator entry that sets none |

The first reason that applies is named, in the table's order. A reason a maintainer cannot
lift by setting the value comes before `field`. A trunk, and an entry whose repository has
no trunk entry, carry empty fields.

## The stored value

`loom.code_repos.inherits_trunk_access` holds 0 (no), 1 (yes) or 2 (undecided), in
ClickHouse and in the Postgres head. A row written before the column existed, or by a
build that does not know it, reads 2.

- `code.repo.add_branch` stores the call's `inherits_trunk_access`, true unless the call
  says otherwise. False closes the new branch to the trunk's readers from creation. True
  stores 2, decided by the rule below against the trunk, in five cases
  (`_branch_inheritance`): on a repository with no trunk yet, or whose trunk was removed
  since this process listed it; for a branch added from another entry on `master` or
  `main` than the trunk, which is no branch of it and keeps its own readers whatever
  value it stores; for a branch added from one registered before its trunk
  (`newer_trunk`); for a branch added from another branch whose own value is not 1 (0, 2,
  or an operator entry that sets none); and for a branch registered set apart from its
  trunk, classified otherwise or under a stricter join rule. The trunk's
  readers then read the branch only where the rule opens it, never on a restricted
  repository. A branch stored 1 takes the trunk's readers whenever it is classified as
  the trunk is under a join rule no stricter, so 1 is stored only where the trunk's
  readers already read the entry the branch is added from. The add compares the access it
  registers with the trunk's access as it stands by the trunk's two rows (`_standing`),
  read in order at the add. The access it registers is the entry's by its two rows, read
  under the entry's account claim, and restricted where the classification snapshot says
  so. A name taken back restricted registers the restriction it held, and a true decided
  for another access than that is stored 2 too. The add holds the account claim of the
  entry it is added from, not the trunk's, unless that entry is the trunk: a change of
  the trunk's access that lands after the add read the trunk's rows is not in the
  comparison. A narrowing writes the trunk's branches before the trunk and is refused
  where a branch it did not list is registered, so sent again it narrows the new branch.
  A widening that lands in between leaves the new branch stored 1 under the access it was
  registered with; where that access is then narrower than its trunk's, it is set apart,
  and takes the trunk's readers once its own access is changed to the trunk's, as the
  entry it was added from does.
- `code.repo.add` stores 2.
- An operator entry takes its `inherits_trunk_access` key. An entry without the key takes
  the rule below at each read. A maintainer's access row whose value is decided wins over
  the key and survives restarts.

The code-repos refresher (`server/code/app/index/inheritance_decide.py`) decides each
undecided registry branch once. A restricted branch, and a branch whose join rule is
stricter than its trunk's, get 0. Every other branch gets 1. It decides between its
registry reads, never before the process serves, and one replica decides at a time, under
a cluster lease. A pass decides at most 32 branches and leaves the rest for the next one,
so the refresher's other steps never wait on every branch of an upgrade.

Each decision holds the branch's account claim, which every whole-row writer holds, and
its trunk's, which every change of the trunk's classification or join rule holds. It
reads the registry row again under them and writes only a row still undecided, so a value
a maintainer wrote meanwhile is kept, and no restriction of the trunk lands beside a 1; a
branch whose claim or whose trunk's claim another writer holds is left for the next pass.
The value is decided on the registry row and directory row of the branch and of its
trunk, as read under those claims, not on the snapshot: a branch restricted, or given a
stricter join rule, since the snapshot was read gets 0. Each is restricted where either
of its rows says so, as an access change reads it, so a trunk that an opening stopped
part way left restricted by its registry row alone gives the branch 0. An operator trunk
with no registry row stands as its entry classifies it. A branch is left undecided while
its trunk is no repository: one added from the page whose registry row is gone or
inactive, or an operator entry whose namespace holds a page row. A branch is left
undecided, with no lease taken for it, while its repository has no trunk, when its trunk
was registered after it, and while either join rule is not in the org's snapshot: a
directory row not registered yet, or not of kind `code`, would otherwise close the branch
for good.

The decision is written to its end within its claims (`to_its_end_within_claims`), as
the rows of an access change are. A write cut off at the end of the claims' time, or by
a stop that does not wait for it, can still land, so both claims are left to expire and
no restriction of the trunk reads the branch undecided beside it. A stop of the
refresher waits for a write in flight until it ends or the claims' time does. A decision
cut off at its write is left for a later pass, which reads the row.

A write that outlasts the bound of its change is not cut: it runs to its end within the
claims. The decision then answers as a change cut off at a write, whose outcome the pass
does not learn. Where the write landed, the value is in force and the journal records it
as it records any decision, but the pass counts no decision and writes no audit event
for it. The next pass reads the row decided and writes nothing.

Each decision goes through the governance journal (`governed_write`), as the writer
`process:code_inheritance`, where a journal store is configured. A 0 is a restrictive
record written before the change, and a 1 is a widening record written after it, only
when the write changed a row. In ClickHouse the write is an `INSERT … SELECT` of the
undecided row, which the decider reads back by its version. The write sets the value and
a new `version` and keeps every other column, `updated_at` among them: the registrar
orders that time against the directory row's to tell which row holds the newer access,
and a decision changes no access. Each decision whose write answered within the bound of
its change also writes the audit event `code.repo.inheritance_decided`, with the same
actor.

## The fleet gate

Readers apply inheritance only once every live process runs migration 339, which adds
the column: `machines.fleet_at` with `INHERITANCE_MIGRATION`
(`server/code/app/index/inheritance_state.py`). A build without it reads no branch through
its trunk, so two processes would otherwise answer one read differently. The refresher asks
the fleet at each registry read, the first before the process serves, and the gate reads
the answer with no I/O. A fleet that cannot be read turns inheritance off, and so does a
process without the migration that joins after a rollback. The decider runs before the
gate opens too, but it decides at most 32 branches a pass and leaves a branch whose claim
or whose trunk's another writer holds, so a branch can still be undecided when the gate
opens. It then takes
its trunk's readers once it is decided 1, without having been listed as `from_upgrade`:
the [upgrade steps](../operations/upgrades.md#branches-take-their-trunks-readers) wait for
`code.repos` to list no branch `undecided` before the last old process stops.

## Admission

The gate decides a request in `authz._check_caller`. A viewer read of a branch that its
own grants and claims refuse is checked again on the trunk the directory names
(`directory().trunk_of`). A direct grant on the trunk, a claim that names it, a join, an
org-readable entry, and a delegated or acting-for read within its ceiling all admit the
branch as they admit the trunk. The branch's grant, read once, is not reused for the trunk:
the check reads the trunk's own.

- A write, an admin op and a collection are never decided on a trunk. Neither is the read
  check a repository member's write rests on (`member_writes.is_member`, with
  `allow_trunk_read=False`): a token that names only the trunk writes no team row on a
  branch.
- A refusal on the trunk raises the branch's own refusal. The caller's error names the
  branch and never the trunk, so a refusal says nothing about which repository a branch
  belongs to.
- A trunk that cannot be told, because the org's classification snapshot cannot be read,
  refuses as the branch did and marks the refusal unverified, the server's.
- `authz.restricted_verdict` answers a branch's restricted check on its trunk the same way.
- `resolve_my_namespaces` lists each inheriting branch where the gate admits it, after a
  trunk the caller reads in a scoped or delegated token's list, in name order in a flat
  one (`directory().inheriting_branches`, one read of the entries for every trunk).

## Changing the value

`code.repo.set_access` with `inherits_trunk_access` alone sets the value on one branch
(`server/code/app/repo_admin.py`). Sent with `classification` or `join_policy` it is
refused (`inherit_alone`), so one call never both widens a branch's own access and gives it
its trunk's readers.

- On an entry that is no branch of its repository's trunk (the trunk itself, another
  entry on `master` or `main`, a branch registered before its trunk, or an entry whose
  repository has no trunk), the call answers 422 `inherit_not_allowed` with `why: trunk`.
- Turning it off narrows who reads the branch: the branch's admin does it in one call,
  which reads nothing of the trunk and holds the branch's account claim alone.
- Turning it on is refused while the branch could not take the readers anyway, with `why`
  set to `classification` or `join_policy`, and answers 503 when either join rule cannot
  be read. The org's classification snapshot refuses first, before any claim. The write
  then holds the account claims of the trunk and the branch, reads both entries' rows
  under them and decides again (`_write_inheritance`). Every write that changes the
  trunk's access holds the trunk's claim, so none lands between that read and the write
  of the value.
- On a standard repository the branch's admin turns it on in one call.
- On a restricted repository only an org admin who holds a direct admin grant of their own
  on the branch turns it on. The restricted gate decides first, so a caller it refuses gets
  the answer a missing namespace gets. A first call with `dry_run: true` answers `preview`:
  the trunk, `direct_grant_holders` (the people and accounts with a direct grant on the
  trunk and none on the branch; groups and everyone grants are not counted) and
  `preview_sha256`. The hash covers the change and every live grant on the trunk
  (`widening.decision_hash`). The confirm sends it back, as 64 lowercase hex characters.
  The server computes it again under the two account claims and writes only when it
  matches, else it answers 409 `PRECONDITION_FAILED` with reason `preview_changed`. A
  call that sends no `preview_sha256` for a branch its rows hold restricted is answered
  the preview there, also where the snapshot held the branch standard, and nothing is
  written. A trunk or branch with more than 10,000 live grants is refused
  (`preview_too_large`), since the preview could not count them in one request.

Each write of the value reads the branch's two rows under the branch's account claim and
stores the registry row no wider than either holds: restricted where either row says so,
under the stricter of the two rows' join rules, and never `open` where restricted
(`_kept_join`). The call answers the access the branch stands with (`_standing`):
restricted where either row says so, under the directory row's join rule. The registry
row is the newer of the two rows after the write, and the registrar brings a directory
row to a registry row newer than it. Where the directory row alone restricts the branch,
or alone holds a stricter join rule, as a narrowing leaves one when it stops between the
two rows, the registry row written holds that restriction and that rule, and the
registrar leaves the directory row as it is. Where the registry row alone holds the
stricter join rule, it keeps it.

Each write goes through the governance journal, as the refresher's do: turning it off is a
restrictive record written before the change, and turning it on is a widening record
written after it. A write that also changes the registry row's classification or join
rule records that change of the row too, by the journal's rule for each field. The audit
row of each call names whether it turned inheritance off and the preview's count.

`code.repos` sets `may_turn_on_inheritance` on a restricted branch that is off only by its
value, for a caller who may turn it on, so the page can tell a switch a grant would unlock
from one the branch's own access blocks.

## A trunk's access change

Every `code.repo.set_access` call reads the registry before it resolves the namespace it
names, and answers 503 `GRANT_BUSY` where that read fails: the copy this process keeps
from an older read can name another trunk for the entry, or miss a branch.

`code.repo.set_access` on a trunk applies the trunk's new classification and join rule to
every branch that takes its readers, in the same call. The branches are the ones
`trunk_branches` (`server/identity/app/directory.py`) finds before the first write: a
branch the gate does not let inherit, by its value, classification or join rule, keeps its
own access. The call resolves each branch it lists to its entry at once, from the same
copy of the registry, and answers 503 `GRANT_BUSY` before any claim where one resolves to
no entry: passed over, that branch would be left as it is. `trunk_branches` splits the
branches by the org's classification snapshot, which each process keeps for 30 seconds,
so it can hold a classification or a join rule as it was before a change another process
made. A widening change writes the branches the snapshot says take the trunk's readers:
one it misses stays narrower than its trunk. A narrowing change tries every branch of the
trunk, whatever the snapshot or this process's copy of the registry holds for it, and
each write decides, by the branch's access as it stands under its claims, whether the
branch takes the trunk's readers. A restriction also reaches a branch whose value is yes
and that stands standard under a stricter join rule than the trunk's, as a tightening of
the trunk's rule leaves one when it stops before the trunk's write. That branch is
restricted and keeps its own join rule where that is stricter than the one the call
writes (`_reaches`): left standard, it would be set to take the readers of a restricted
trunk and read more widely than the trunk. A branch whose write would open it does not
take the trunk's readers as the call read them: it is left as it is, no `confirm` is
asked for it, and it is opened only by a call of its own. The answer names the changed
branches in `applied_to` and those left as they are in `left_unchanged`, each holding
only the branches `code.repos` lists to the caller, so it never names a restricted branch
the listing hides. The set does not wait for the fleet gate, since the trunk's readers
are what the branches would take. The trunk is the one `branch_trunk` names, grouped by
repository as the gate groups entries; `code.repos` lists it on each row as
`trunk_namespace` (`access_trunk`), which is how the card knows which row's controls
reach the others.

An entry's access as it stands is read from its two rows (`_standing`): its directory row
and its registry row. The call reads the trunk's two rows once before any claim, and each
write reads its own target's under its claims, in order. The entry is restricted where
either row says so. Its join rule is the directory row's. With no directory row it is the
one the registry row stores, which can be `closed`, and where that row stores none it is
approval for a restricted row and open for any other. This process's copy of the entry
comes from an older read of the registry, so it counts only for an operator entry with no
registry row, whose configuration then stands: its classification, and open for a public
entry, approval for any other. So an entry whose rows another process changed is decided
by what the rows hold, whatever this process's copy of it says. The `confirm` of a call
that opens a restricted trunk is asked for by those rows, before any claim.

The trunk's access, read before any claim, fills a classification or join rule the call
leaves out and decides the order. Each write checks it again under its claims
(`_hold_to`):

- The trunk's directory row and registry row must each store the classification and join
  rule it stored when the call read it (`_stored_access`), or, after the trunk's own
  write, the ones that write left in it. Otherwise the call answers 503 `GRANT_BUSY` and
  writes nothing more; sent again, it reads the new access. A trunk removed since the
  call read it answers `NOT_A_REPO`, which names the trunk.
- A branch must be one the call reaches, as the branch stands under its claims
  (`_reaches`): it takes the trunk's readers by the access the call read, or the call
  restricts the trunk and the branch holds the value yes and stands standard under a
  stricter join rule. Any other branch keeps its own access and is named in
  `left_unchanged`: one whose value is off, one classified otherwise than the trunk, and,
  for a call that does not restrict the trunk, one under a stricter join rule. The
  trunk's `confirm` never opens it. One removed since the call found it has no access
  left to write and is passed over.
- The trunk must have no branch the call did not find. The trunk's own write reads the
  registry again under the trunk's claims, in order (`_require_branches_listed`), and
  where it lists a branch of the trunk that the call did not find, the call answers 503
  `GRANT_BUSY` before it writes the trunk; so does a registry read that fails. Sent
  again, the call finds that branch. `code.repo.add_branch` registers a branch under the
  account claim of the entry it is added from, so a branch registered from the trunk, or
  from a branch a narrowing wrote before the trunk, with the access that entry held
  before the call's write, is in that read. A branch that `code.repo.add_branch` adds
  after that write, from the trunk or from a branch the call wrote, is no wider than the
  access written.
- A narrowing writes the trunk only while no branch the call reaches stands with another
  access than the one the call writes there. The trunk's write reads the two rows of
  every branch of the trunk again under the trunk's claims, in order
  (`_require_branches_narrowed`), and where one does, the call answers 503 `GRANT_BUSY`
  before it writes the trunk. Every write that opens a branch, changes its join rule or
  has it take its trunk's readers holds the trunk's account claim, with two exceptions
  that hold the branch's account claim alone. `namespace.register` writes a repository's
  directory row, its join rule included. The registrar
  (`ensure_registered` in `server/code/app/index/registry.py`), once in each process for
  each entry, brings a directory row to a registry row newer than it: it sets a standard
  row's join rule to open where that registry row says open, and widens an operator
  entry's restricted row where that registry row is standard. With no registry row it
  sets a standard row open where the operator's entry is public. So a write that landed
  since the call tried the branch is in that read, and none but those two lands between
  the read and the trunk's write. Sent again, the call narrows that branch.
- The registrar follows no registry row to undo a write of a narrowing. The call writes
  each directory row before its registry row. Where it stops between the two, the
  registry row is older than the directory row, which the registrar does not follow.
  Where both land, the registry row holds the narrowed access. A later change of the
  value writes the registry row no wider than either row holds, and the
  refresher's decision writes only the undecided row of a branch added from the page,
  which the call does not reach. One row is set back: where a tightening stops between
  the two rows of an operator's public entry that has no registry row yet, the entry's
  configuration still stands, and the registrar sets that branch's directory row open
  again.

The writes run one target at a time, in the order that never leaves a branch wider than
its trunk. Each holds the trunk's account claim, and a branch's write holds the branch's
own with it:

- A narrowing change writes the branches first and the trunk last. A call that stops part
  way leaves some branches narrower than the trunk, and the gate then reads them as not
  inheriting until the call is repeated. A restriction that runs after a tightening
  stopped part way restricts the branches the tightening closed, and each keeps its
  stricter rule: it stays narrower than the trunk, with its own readers, until a call on
  its own namespace loosens its rule or the tightening, sent again, gives the trunk that
  rule.
- A widening change writes the trunk first and the branches after it. Opening a restricted
  trunk with `confirm` equal to its namespace opens the inheriting branches with it. A
  call that stops after the trunk's write leaves each branch it had not reached narrower
  than the trunk, which the gate then reads as keeping its own readers. Sent again, the
  call names those branches in `left_unchanged` and leaves them: each is opened or
  loosened by a call on its own namespace, after which its value, still on, gives it the
  trunk's readers again.
- The classification decides which a change is: making the trunk restricted narrows even
  when the same call loosens its join rule. A change that keeps the classification widens
  only when it loosens the join rule.

After the last write the process reads the registry once and syncs each written
repository's maintainers.

Every change `code.repo.set_access` makes to a repository's classification, join rule
or value holds its trunk's account claim, except the one that stops a branch taking the
trunk's readers (`_access_claims`). A change of its audience grants holds the account
claim of the namespace it names alone (`_set_audience`):

| Write                                                        | Account claims                          |
| ------------------------------------------------------------ | --------------------------------------- |
| A trunk call's write of the trunk                            | the trunk's                             |
| A trunk call's write of a branch                             | the trunk's and the branch's            |
| A call on a branch that sets its classification or join rule | the trunk's and the branch's            |
| A call that has a branch take its trunk's readers            | the trunk's and the branch's            |
| A call that stops a branch taking them                       | the branch's                            |
| A call that sets a namespace's `audience_grants`             | the namespace's                         |
| `code.repo.add_branch`                                       | the source entry's and the new branch's |

The audience change needs no other claim. It decides by the classification of the
namespace it names, read under the claim that every write of that namespace's access
holds, and a restriction drops `public` from the namespace's list under the same claim.
A branch that takes its trunk's readers is served the trunk's list, so no audience
change is decided by another namespace's row.

No two writes that hold the trunk's claim run at once, and the second reads what the
first wrote:

- Of a widening's write of a branch and a narrowing's write of the trunk, the one that
  lands second refuses. The branch's write finds the trunk's rows changed. The trunk's
  write finds the branch with another access than the one it writes.
- A call on a branch reads the trunk's two rows under the trunk's claim to decide whether
  its change sets the branch apart. Where it lands before a narrowing's write of the
  trunk, that write reads the branch and refuses while the branch takes the trunk's
  readers with another access. Where it lands after, it is compared with the access the
  narrowing wrote, so a branch it opens under a restricted trunk is set apart.
- A call that has a branch take its trunk's readers decides by the trunk's rows under the
  trunk's claim. Where the value lands before a narrowing's write of the trunk, that
  write reads it and refuses. Where it lands after, the call is decided by the access the
  narrowing wrote.

A change takes its claims in one order, so no two changes wait on each other
(`server/auth/grant_claims.py`):

1. The claims only an add takes: the name of an entry added by path, then the
   repository's branch (`_branch_claimed`).
2. Its account claims, by name, within one wait (`accounts_change`).
3. The repository's admins claim, then the namespace's (`admins_change`).

A maintainer sync takes the two admins claims in the same order and no account claim. An
access change takes no grant claim, and its maintainer syncs run after its claims are
released.

A refusal names no branch. What the claims of a branch's write refuse, the trunk's among
them, keeps its kind, its retry hint and its marks, and carries one text that names the
trunk alone (`_for_the_trunk`), the same for a branch the listing hides and for one it
shows:

- 503 `GRANT_BUSY` where a claim of that write stays busy for the claim wait. The branch
  was not changed.
- 503 `BACKEND_UNAVAILABLE` with `operation: grant_change` where a claim cannot be taken
  or the branch's change does not finish in time, and with `outcome_unknown: true` where
  the change was cut off at a write, which may be in force.

One branch whose claims are busy refuses the whole call, and a narrowing takes the claims
of every branch of the trunk, those that keep their own readers included, since only a
branch's rows under its claims say whether it takes the trunk's readers. So a run of
changes to one branch, such as its admin's own access changes, holds back its trunk's
narrowing while that branch's claim stays busy. The trunk's claim is shared the same way:
the changes of one repository's access run one at a time, so a call on a branch waits for
the write a trunk call is making, and a trunk call for a branch's change. A call on a
branch that cannot take the trunk's claim within the wait answers 503 `GRANT_BUSY`, which
names the trunk's account; `code.repos` names the trunk on the branch's row. That is the
cost of the order: a narrowing that passed over a busy branch, or wrote the trunk while a
branch's change was deciding by it, would leave that branch wider than its trunk. Each
call is bounded (`server/auth/grant_claims.py`):

- A write waits up to 10 seconds (`WAIT_S`) for its account claims, the trunk's and a
  branch's within the same wait, by attempts 0.05 to 0.8 seconds apart. The waiters form
  no queue, so a later change can take a claim an earlier one is waiting for.
- The change then runs for up to 20 seconds (`CHANGE_S`), each statement for up to 10.
  The waits for the two admins claims a maintainer sync also takes, the repository's and
  the namespace's (`admins_change`), up to 10 seconds each, count in the 20. So do the
  reads a narrowing makes before it writes the trunk: the registry, and two rows of each
  branch of the trunk.
- The rows of an access change, and of a change of the value, are written to their end
  within the change's claims (`to_its_end_within_claims`), as an add's and a removal's
  are. A write still running when the 20 seconds run out is not cut there: the call
  waits for it and then answers 503 `BACKEND_UNAVAILABLE` with `outcome_unknown: true`,
  since its rows may hold the new access. A write still running 40 seconds after the
  change took its first claim (`TTL_S` less two statements' bounds) is cut off, and so
  is one whose process stops without waiting for it.
- A write cut off that way can still land, so its claims are left to expire, up to 60
  seconds (`TTL_S`) after the change took them, and no other change reads or writes
  beside it. An access change cut off at its write holds the trunk's account claim, and
  until then every other change of the repository's access, except stopping another
  branch from taking the trunk's readers, answers 503 `GRANT_BUSY`. A stop on the branch
  whose own write was cut off is busy too: that branch's claim is left to expire as
  well. The change holds the two admins claims as well, which a maintainer sync of the
  repository and a revoke of an admin grant on the namespace wait for. A branch add cut
  off at its write, added from the trunk, holds the trunk's claim the same way, and so
  does the refresher's decision of a branch cut off at its write.
- So each target takes up to about 30 seconds and a trunk with n branches up to about
  30 × (n + 1) seconds, before the registry read and the maintainer syncs. A write that
  runs on past its 20 seconds ends the call within 20 more. No write of the call starts
  later than 600 seconds after it was admitted (`server/core/write_deadline.py`): one
  that would answers 504 `REQUEST_DEADLINE`.

Only a call that succeeds writes an audit row. Its row stores every branch that call
changed in `applied_to` (`request_work.note_audit`), and each reader is named only those
`code.repos` lists to that reader: `audit.list` and `erasure.export` count the others in
`hidden_branches` (`caller_audit_subject`), and the audit tail of `namespace.snapshot`
names none. A call refused after some of its writes landed writes no audit row, so no
audit row records those writes as that call's: the branches a narrowing wrote before the
trunk, or the trunk and the branches a widening wrote after it. Sent again, a narrowing
finds those branches narrower than the trunk and leaves them, and its answer has them in
`left_unchanged`. A widening sent again finds the trunk as the refused call left it and
writes the same access to the trunk and to each branch that takes its readers by then,
which its audit row names; the branches the refused call had not reached are in
`left_unchanged`. The refused call's row in the request ledger (`loom.agent_events`)
holds its error class. Each write is recorded in the
[governance journal](governance-journal.md) where a journal store is configured: a
restrictive change before it lands, a widening one after.

A change on a branch that sets it apart from its trunk, classified differently or with a
stricter join rule, also turns its value off in the same write. It is compared with the
trunk's two rows, read under the trunk's account claim, which the change holds with the
branch's own. The answer says so in `inheritance_turned_off`, and the journal holds a
restrictive record. Opening such a branch later needs its own namespace in `confirm`.

## Mixed versions and rollback

While builds N-1 and N serve side by side ([rolling upgrades](rolling-upgrades.md), rule
632), no process applies inheritance. A build N-1 process copies an existing row whole when
it changes its access or removes it, so a value N decided survives. A row N-1 writes anew
reads 2 and is decided again. The mixed-version gate checks each of these
(`branch_inheritance_waits_for_the_fleet`).

A build N-1 process changes only the namespace a `code.repo.set_access` call names, so a
trunk change it serves leaves the branches as they were, and its answer has no
`applied_to`. It refuses a call that sends `inherits_trunk_access` without
`classification` and `join_policy`. Change a repository's access only once every process
runs this release ([upgrades](../operations/upgrades.md#branches-take-their-trunks-readers)).

A build N-1 process answers the audit row of a trunk's access change as stored: its
`audit.list`, `erasure.export` and `namespace.snapshot` audit tail name every branch in
`applied_to`, a branch `code.repos` hides from the reader included, such as a restricted,
closed branch the reader holds no grant on. So while both builds serve, and after a
rollback, a reader of the trunk can be told such a branch's name by an N-1 process and not
by an N one. The rows stay as stored, and N scopes them again once it serves.

A rollback to a build without migration 339 stops inheritance at the next registry read
of each process that still runs N. The column stays, and readers apply it again once
every process runs N.

## Source entry points

| Path                                              | Holds                                                              |
| ------------------------------------------------- | ------------------------------------------------------------------ |
| `server/code/domain/inheritance.py`               | The three conditions, the decided value and the reasons.           |
| `server/code/domain/index/repos.py`               | `entry_index`, `is_trunk`, `trunk_entry` and the operator keys.    |
| `server/code/app/index/inheritance_decide.py`     | The refresher's decision of undecided rows.                        |
| `server/code/app/index/inheritance_state.py`      | The fleet gate.                                                    |
| `server/code/app/repo_admin.py`                   | `code.repo.set_access`: the value, its preview, the trunk fan-out. |
| `server/code/domain/audit_names.py`               | A trunk change's audit row as each reader gets it.                 |
| `server/identity/app/directory.py`                | `trunk_of`, `inheriting_branches`, `trunk_branches`, listed state. |
| `server/identity/app/namespace_classification.py` | The code join rules kept with the classification snapshot.         |
| `server/auth/authz.py`, `server/auth/context.py`  | The trunk check and the listing of readable namespaces.            |
