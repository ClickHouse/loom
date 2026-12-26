# ontology-ci — plan and apply a Loom vocabulary file from GitHub

`loom-ontology.yml` is a GitHub Actions workflow for a repository that keeps a Loom
namespace's team vocabulary as a `loom-ontology/1` file
([ontology files](../../docs/features/ontology-files.md)). On a pull request that changes
the file, it comments what merging would apply and fails the check while a term is refused
or a conflict is unresolved. On a push to the default branch it applies the file, one run
at a time, and Loom records the commit, which the next run compares against.

The jobs run `python -m loom ontology applied` and `python -m loom ontology apply` from the
`clickhouse-loom` package, and `render.py` here (standard library only) writes the comment,
the job summary and the flags the resolution lines ask for.
`namespace.plan_ontology` and `namespace.apply_ontology`, the ops behind them, are
experimental. `tests/unit/test_ontology_ci.py` runs each job's steps against a local git
origin, a stub gh and a stub Loom server.

## Setup

1. Copy `loom-ontology.yml` to `.github/workflows/loom-ontology.yml` and set its `push:`
   branch to your default branch.
2. In the workflow's `env:`, set:
   - `LOOM_REF`, the 40-character commit of the Loom release you run, and `LOOM_VERSION`,
     that release's version (the release page lists both). `render.py` comes from
     `LOOM_REF`, the CLI from `pip install clickhouse-loom==LOOM_VERSION`. The jobs refuse a
     branch, a tag or a version range, which can move under a green run.
   - `ONTOLOGY_PATH`, the file (default `ontology.yaml`), and `LOOM_NAMESPACE`, the
     namespace whose vocabulary it is. Export the namespace's vocabulary to start the file:
     `loom ontology export --namespace billing -o ontology.yaml`.
   - `ONTOLOGY_PRUNE: "true"` to retire the terms the file drops (off by default).
3. Add the repository variables `LOOM_BASE_URL`, the server, and `LOOM_SCOPE_KEY`, a name
   for the namespace such as `acme/billing`: it names the apply's concurrency group, so
   applies to the namespace from this repository run one at a time.
4. Add a repository secret `LOOM_VIEWER_TOKEN`, a viewer token of the namespace:

   ```bash
   loom mint-token --subject loom-ontology-plan --org <org> --namespaces <ns> --roles viewer
   ```

5. In **Settings → Environments**, create the environment `loom-ontology`. Under
   **Deployment branches and tags** choose **Selected branches and tags** and add the
   default branch alone. Add the environment secret `LOOM_ADMIN_TOKEN`, an admin token of
   the namespace:

   ```bash
   loom mint-token --subject loom-ontology-apply --org <org> --namespaces <ns> --roles admin
   ```

   **Required reviewers** on the environment make every apply wait for a person's
   approval.

6. To block merges on the plan, add the `plan` check to the default branch's protection
   rule.

A Loom server the GitHub-hosted runners cannot reach needs a self-hosted runner with
Python 3.11 or later, git and gh.

## How the tokens are kept apart

- `LOOM_VIEWER_TOKEN` is a repository secret, so anyone who can push a branch can read it,
  by editing the workflow in their pull request. It can only read and plan the namespace:
  `namespace.plan_ontology` takes a viewer, `namespace.apply_ontology` an admin. Only the
  `plan` step holds it.
- `LOOM_ADMIN_TOKEN` is a secret of the `loom-ontology` environment alone. GitHub gives an
  environment's secrets only to a job that names the environment, and only when the job
  runs on a branch the environment's deployment rule admits: the default branch. A job a
  pull request adds, or one on another branch, never gets it. In the template only `apply`
  names the environment, its `if:` admits a push or a dispatch on the default branch, and
  its first step exits 1 on any other ref.
- Pull requests from forks get no secrets, so they get no plan: the job writes "Pull
  requests from forks get no secrets, so no plan." to its summary and passes. The push
  after the merge plans and applies.

## The org's vocabulary

With `LOOM_SCOPE: org`, the workflow applies the org's vocabulary, which every namespace of
the org inherits, and `LOOM_NAMESPACE` is unused. Planning it reads the org's terms, which
takes an org admin token (`--roles org_admin`), and no repository secret may hold one. So
pull requests get no plan: the job writes "Org vocabulary: no plan on pull requests (it
needs an org admin token); the push job plans and applies in the loom-ontology
environment." to its summary. `LOOM_ADMIN_TOKEN` in the environment is then an org admin
token, and the push job plans and applies with it. The job passes `--scope org`, so
`LOOM_VERSION` must name a release whose `loom ontology apply --help` lists it.

## On a pull request

The job plans the pull request's merge commit, the file as merging would apply it, on every
event: opened, a push, reopened and any edit of the title or body. A pull request that
leaves the file unchanged since its merge base passes with "ontology.yaml is unchanged in
this pull request.", whatever main changed since.

The plan is one comment, edited at each run, and the job summary:

- The headline names the base: the file at the commit Loom last applied, "(base
  `3f2a1c9e4b7d`, applied 2 days ago by `ci-bot`)". With none recorded, every term is
  compared with Loom as it is ("no earlier applied version"); so is a recorded commit this
  repository's history lacks, after a rewritten branch.
- One row per term the merge changes, refuses or leaves to Loom (same terms are counted),
  with each field's base, Loom and file values and what applying it does. The comment holds
  at most 100 rows; the summary holds every row.
- A refused term or an unresolved conflict fails the check.

A term changed both in the file and in Loom since the base is a conflict. Resolve it with a
line in the pull request body, which the comment prints under the conflict:

```text
Loom-Ontology: take-file entity_type/customer
Loom-Ontology: keep-loom entity_type/customer
```

`take-file` writes the file's version, `keep-loom` keeps Loom's. Editing the body plans
again. The term is `KIND/NAME` as the comment prints it, or `NAME` alone, and a name with a
space is written in double quotes (`entity_type/"Sales Order"`). A `NAME` no term of the
plan has stops the run (the log says which), so write `KIND/NAME`. The last line for a term
wins; a line that starts `Loom-Ontology:` and is not one of these is ignored, with a
warning that names its number.

With no base, a change over a value Loom holds shows who set it, and a line that keeps it:
"To keep Loom's value of `deal`, add: `Loom-Ontology: keep-loom entity_type/deal`".

When a call to Loom fails (a refused token, too many requests, a server that does not
answer, applied versions it could not read), the comment reads "No plan: the call to Loom
failed (exit 1); the job log says why. Re-run the job." and the check fails.

## On a push

Each run of `apply` reads the commit Loom last applied and:

1. Does nothing when that commit is this one or comes after it: "Already applied: Loom
   holds 3f2a1c9e4b7d, which includes this commit." A re-run of an older job is one.
2. Takes the file at that commit as the base, and collects the resolution lines of every
   commit since it, oldest first: from the body of the pull request that merged the commit,
   else from its message. GitHub keeps one waiting run per concurrency group and cancels the
   older one, so the run that applies the newest commit carries the lines of the runs it
   replaced.
3. Applies the file with those resolutions and with
   `--source <repository>:<path> --commit <sha>`, and with `--prune` only when it has a
   base ("Prune skipped: no earlier applied version" otherwise), so a first run retires
   nothing and a prune retires only terms the base listed: a term an admin added in Loom
   stays.

A refused term or an unresolved conflict writes nothing and fails the job. Loom keeps the
earlier commit, so the next run plans this commit's changes again. The summary holds the
rows, and the job comments them once on the pull request that merged the commit, with two
commands that each resolve every conflict:

```bash
gh workflow run loom-ontology.yml -f take_file=$'entity_type/customer\nentity_type/deal'
gh workflow run loom-ontology.yml -f keep_loom=$'entity_type/customer\nentity_type/deal'
```

Move a term from one input to the other to choose per term; one run must resolve every
conflict. **Run workflow** in the Actions tab takes the same `take_file` and `keep_loom`
inputs, but its form takes one line per input, so it resolves one term per input. For more,
run the printed command, or push a follow-up commit whose message, or the body of the pull
request that merges it, holds one `Loom-Ontology:` line per term. A term in both inputs keeps
Loom's version. A refused term is fixed in the file and pushed again.

## Security

Every action is pinned to a full commit SHA, with its version in a comment. The workflow
grants no permission at the top; each job reads the repository and writes pull request
comments, nothing more. The jobs run for `pull_request`, never `pull_request_target`. Event
values, the pull request body and the dispatch inputs among them, reach the scripts only
through `env:`; the bodies and messages the apply job fetches go to files. `render.py`
alone reads them: it keeps only lines that match the resolution form, with no control
character, and writes the flags NUL-separated to a file that bash reads into an array, so no
name is split or evaluated. In the comment, each value from the file or Loom is a code span
cut at 80 characters and each sentence has its punctuation escaped, so no file text renders
as Markdown or HTML, and an `@` carries a word joiner, so no name in it notifies anyone. The
job edits only a comment `github-actions[bot]` wrote with its marker.
