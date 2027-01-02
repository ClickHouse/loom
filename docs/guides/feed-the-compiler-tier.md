---
title: Feed the compiler tier from your build host
description: Build a SCIP index where your repository already builds, in CI or on a build host, and send it to Loom's code index as a whole index or as a delta of the changed files.
---

# Feed the compiler tier from your build host

Loom runs SCIP indexers itself ([compiler tier](../operations/code-index-operations.md#compiler-tier)).
Where a repository builds only on your own machines, a job there builds the index and
sends it.

The line between the two sides is the **delta file**. Everything before it is yours: the
checkout, the build, the indexer, and the choice of a whole index or a window; Loom does not
run or support that side. From the delta file on it is Loom's: the format, the upload and the
apply.

## Before you start

- The repository is indexed ([add one](../features/code-index/repositories.md)). Below, its
  namespace is `code-api`.
- The server applies uploads: `LOOM_CODE_SCIP_APPLY_ENABLED=true` (off by default).
- The build host has a token with the writer role on the namespace in `LOOM_API_KEY`, the
  server's URL in `LOOM_BASE_URL`, and the SDK: `pip install 'clickhouse-loom[scip]'`.
- One sender per tier ([below](#one-sender-at-a-time)).

`--producer` names the indexer: `scip-clang`, `scip-go`, `scip-python` or `scip-typescript`.
Each has a tier of its own in the namespace (`clang`, `go`, `python`, `typescript`).

## Recipe 1: a whole index on every push

Enough whenever indexing the whole repository fits between two pushes. There is no window to
get wrong, and a run that failed is made good by the next one.

In the root of a checkout at the commit, build the index with one of

```bash
scip-clang --compdb-path=build/compile_commands.json --index-output-path=index.scip
scip-go --output index.scip              # one go.mod, at the root; else recipe 2 with --full
echo '[]' >env.json && scip-python index . --project-name api --environment env.json --output index.scip
scip-typescript index --output index.scip   # dependencies installed
```

and send it, still in that checkout:

```bash
commit=$(git rev-parse HEAD)
python -m loom scip-upload --index index.scip --namespace code-api \
  --producer scip-python --commit "$commit"
```

Stop at the first command that fails (`set -e`). An index that holds no file, which a failed
indexer can leave, is refused; one that holds only some files is not, so read the `delta: <n>
files` line of the first runs. An index of which no definition was converted is refused too:
scip-typescript's symbols are read through the checkout's `package.json` files, so an index built
elsewhere needs `--source-root <checkout>`, the checkout of the same commit. A checkout that lacks
only some of the packages is not noticed, and the files of those packages lose their rows.

It landed when the command exits 0 and its last line is `batch <id>: applied`. The tier then
names your commit:

```bash
python -m loom call code.index_status namespace=code-api |
  jq -r '.compiler_tiers[] | select(.producer == "python") | .commit'
```

The server keeps this answer for up to 30 seconds (`LOOM_CODE_STATUS_TTL_S`), so ask no sooner
than that after an upload.

An index does not say which files are gone, so a file deleted since the last upload keeps its
compiler rows. Before the index, send a delta that names the deleted files. `base` is the
commit the command above printed before this run, and the clone must hold it; on the first
run it printed none, and there is nothing to delete:

```bash
python - "$base" "$commit" >all.json <<'PY'
import json, subprocess, sys
base, commit = sys.argv[1:]
diff = ["git", "diff", "--name-only", "-z", "--no-renames", "--diff-filter=D", base, commit]
names = subprocess.run(diff, check=True, capture_output=True).stdout.split(b"\0")
deleted = []
for name in filter(None, names):
    try:
        deleted.append(name.decode())
    except UnicodeDecodeError:  # no index can name this file
        print(f"skipped {name!r}", file=sys.stderr)
print(json.dumps({"commit": commit, "base": base, "files": [], "deleted_files": deleted}))
PY
only() { jq -c --arg ext "$1" '.deleted_files |= map(select(test("\\.(" + $ext + ")\\z"; "i")))'; }
only 'py|pyi' <all.json >deleted.json
python -m loom scip-upload --delta deleted.json --namespace code-api --producer scip-python
```

`only` keeps the deletions of the producer's own language: the server applies a delta to the files
of its producer's tier and no others. The other languages:

- `scip-go`: `'go'`
- `scip-typescript`: `'[cm]?[jt]s|[jt]sx'`
- `scip-clang`: `'c|cc|cpp|cxx|c[+][+]|h|hh|hpp|hxx|h[+][+]|ipp|inl'`

## Recipe 2: a delta

For a repository too large to index on every push. Loom's own harness scripts index the
files a window of commits changed and write the delta file.

1. **Get the scripts** at the server's version, which `/v1/health` names:

   ```bash
   version=$(curl -fsS "$LOOM_BASE_URL/v1/health" | jq -r .version)
   git clone --depth 1 --branch "v$version" https://github.com/ClickHouse/loom loom-src
   harness=$PWD/loom-src/scripts/scip_harness
   ```

2. **Read the base**: the commit the tier holds, from the `code.index_status` call above.
3. **Check out the head** in a clone that also holds the base, with the build's dependencies
   installed, and run the language's script. `DELTA_OUT` (an absolute path) makes it write
   the file instead of uploading. Install `clickhouse-loom[scip]` in the environment
   `PYTHON` names for the converter and its language grammars. Use the checkout that
   produced the index so the converter can verify each call. Remove the last
   run's `delta.json` or `deltas` first: a run may write no file, and an old one sent again takes
   the tier back:

   | Tier         | Command                                                                                | Needs beside `git`                                                                                       |
   | ------------ | -------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
   | `clang`      | `DELTA_OUT=$PWD/delta.json $harness/run_delta.sh <checkout> <base> <head> -`           | clang, CMake, ninja, scip-clang 0.4.0                                                                    |
   | `python`     | `DELTA_OUT=$PWD/delta.json $harness/run_python_delta.sh <checkout> <base> <head>`      | Node, `@sourcegraph/scip-python@0.6.6`                                                                   |
   | `typescript` | `DELTA_OUT=$PWD/delta.json $harness/run_typescript_delta.sh <checkout> <base> <head>`  | Node 22 or 24, `@sourcegraph/scip-typescript@0.4.0`, the repository's package manager and `node_modules` |
   | `go`         | `DELTA_OUT_DIR=$PWD/deltas $harness/run_go_monorepo_delta.sh <checkout> <base> <head>` | Go, scip-go 0.2.7                                                                                        |

   The Java, Kotlin and Scala script, `run_jvm_delta.sh`, uploads by itself (the harness README).

   Go writes one file per module of the window, and the root module's is named `.json`, which
   `*.json` does not match in a shell.

   A Go module whose last tracked Go file or whose `go.mod` the window removed gets no file. When
   the window deletes Go files, also make recipe 1's `deleted.json` with `only 'go'`, and send it
   with `--producer scip-go`. It may repeat paths the module files name.

   `run_delta.sh` is written for ClickHouse's tree: its CMake options, and the directories
   `src`, `base` and `programs`, the only ones a full run converts and a changed header's
   includers are looked for in. For another layout, change your copy.

4. **Send** each file. The `clang` script names the window's deletions in every language, so its
   delta goes through recipe 1's `only` first; send it also when nothing is left in it.

   ```bash
   only 'c|cc|cpp|cxx|c[+][+]|h|hh|hpp|hxx|h[+][+]|ipp|inl' <delta.json >clang.json
   python -m loom scip-upload --delta clang.json --namespace code-api --producer scip-clang
   # python; typescript the same
   python -m loom scip-upload --delta delta.json --namespace code-api --producer scip-python
   find deltas -name '*.json' -print0 | sort -z | xargs -0 -I{} \
     python -m loom scip-upload --delta {} --namespace code-api --producer scip-go   # go
   ```

What a run can end with:

| Result                         | Do                                                                                                                                                       |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Exit 0 and no file             | Nothing to send: the window holds nothing for this tier. The next window starts at the same base. Go: first send the deletions, as in step 3.            |
| No base, or exit 3             | The tier is empty, or the clone lacks the base (rewritten history, a shallow clone). Run the script with `--full` in place of the base, or use recipe 1. |
| Go logs `skip <dir>: … failed` | It still exits 0. Fix that module and run again before you send anything: its files would keep their old rows while the tier names the new commit.       |
| An upload that does not exit 0 | Read its message, then send the same file again. Go: every file moves the tier to the head, so send all of them before you read the base again.          |

After a full delta the rows of deleted files stay, as in recipe 1.

## Write your own

The format is `ScipDelta` in
[`server/code/app/index/scip_delta.py`](https://github.com/ClickHouse/loom/blob/main/server/code/app/index/scip_delta.py):
one JSON object, in UTF-8. Take a delta of your language that
`scip_harness/scip_to_delta.py` wrote as the model for the names, since answers join the
compiler rows with the parser's by `qualified_name`. The fields that decide what the apply does:

| Field           | Meaning                                                                                                                                                             |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `commit`        | The full sha the window ends at. Once applied, the tier's commit.                                                                                                   |
| `base`          | The sha the window starts at. Where the tier holds another commit, a server that mirrors the repository marks the files changed between the two stale.              |
| `files`         | The changed files, each **whole**: `path`, `symbols`, `edges`. A stored row of the file that its entry does not repeat is removed. Files not named are not touched. |
| `deleted_files` | Repository-relative paths, of the producer's language only, whose rows are removed. A path the tier does not hold is no error.                                      |
| `skipped_files` | Files the converter failed on: their rows stay, marked stale. Needs `"delta_version": 2`.                                                                           |
| `features`      | C++ only. `full` says the delta speaks for every file, and with `ctor_calls` that every constructor call is known. Leave both out of a window.                      |

Three mistakes lose data, and the server cannot see the first two:

1. **A deleted file that is not named.** Loom goes on answering with its symbols and callers. A rename is a
   deletion and a new file (`git diff --no-renames`).
2. **A window sent as a full index**: an index of some files sent with `--index`, or `full` in a
   window's `features`. The tier names the new commit while the files left out keep old rows, and in
   C++ a constructor whose callers were left out reads as having none.
3. **A base that is not what the tier holds.** The commits between the two are in no window. A
   server that mirrors the repository marks the files they changed stale until a delta applies them;
   without a mirror their old rows can read as current. Read the base from `code.index_status`
   before every run, at least 30 seconds after the last upload.

## One sender at a time

Batches apply as they arrive and the last one names the tier's commit, so an older run that
finishes late takes the tier back. Let one job per namespace and language run at a time (a CI
concurrency group), from reading the base to `applied`, and switch off the server's own worker
for the language ([its flag](../operations/code-index-operations.md#compiler-tier)). On a host
with the server's own `loom` command and settings,
`loom code entry-lock --org <org> --namespace <ns> -- <command>` does the first part: it holds the
entry's lease while your command runs, and the server refuses its upload once the lease is lost.

## Related

- [Compiler tier](../operations/code-index-operations.md#compiler-tier): the server's own workers,
  failed batches and `loom code scip-retry`
- [The harness](https://github.com/ClickHouse/loom/blob/main/scripts/scip_harness/README.md): what
  each script and the converter do
