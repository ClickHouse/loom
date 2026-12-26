# Estimate code index work on a local repository

Use `bench/code_index_census.py` to check the file selection before registering a
large repository. Run from the server checkout with the code dependencies
installed. It reads committed Git objects, including the ignore and attributes
files at each selected revision. It does not clone the repository, write an index,
execute builds, or contact a model.

```bash
PYTHONPATH=$PWD .venv/bin/python bench/code_index_census.py /path/to/repo \
  --revision HEAD --base HEAD~1 --exclude-generated --embed-exclude 'tests/*'
```

Use `--prefix`, `--exclude` and `--embed-exclude` once per entry in the
repository configuration. The default includes every prefix. Set `--ignore-file`
to the configured name, or an empty string to disable the file. The default
is `.loomignore`. Use `--include-contrib` with the built-in denylist as needed.
The server settings for the built-in denylist and maximum file size apply.
The command does not read the registry. Reproduce the intended configuration
explicitly. Use a complete local object store.

The report shows the initial work at the specified revision. With `--base`,
it compares file identities and decisions from both trees. A policy change can
alter the work for an unchanged blob. Removed paths are counted separately.
The delta counts directly changed inputs, including changes outside the selected
scope. It excludes dependencies that need rebinding, retries, and compiler or
extractor configuration changes. A compiler candidate follows from an eligible
build manifest at the root or a nested `go.mod`. Only an actual compiler run
can establish which units it covers. The byte totals omit missing sizes, counted
under `unknown_sizes`. Files with missing objects or paths outside UTF-8
have no reliable language estimate.

## Read the counts

| Action                                                          | Expected work                                                                                    |
| --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| `embed_candidate`                                               | File eligible for chunking and vector work                                                       |
| `lexical`                                                       | Reference data or a path excluded from vector work                                               |
| `declare`                                                       | Generated file eligible for declarations without searchable text                                 |
| `binary`, `oversize`, `excluded`, `unsupported`, `out_of_scope` | Skipped for the stated reason                                                                    |
| `unknown`                                                       | Missing source or a file beyond the tool's 16 MiB page limit when the server allows larger files |

Treat fixture, test, generated, vendor and production categories as path or header
heuristics. Production means a remaining file with a symbol parser. The census
uses language detection. It does not validate a successful parse. Metadata
scales with the number of paths. Each source page contains at most 256 blobs
and 16 MiB. `--samples 2` includes up to two paths per action for local review.
The default includes no sample paths. Keep reports containing paths private.

Each language shows eligible source bytes, files with a symbol parser and
source bytes eligible for embedding. A chunk can add context, get split,
reuse an embedding or produce no input. These byte counts cannot predict a
provider invoice.

## Estimate processing time

Supply `--observations timing.json` with measurements from comparable builds.
Each observation records the input bytes and processing seconds for one language.
For example, this file describes two measurements in the same lane.

```json
[
  { "language": "python", "bytes": 100000, "seconds": 4 },
  { "language": "python", "bytes": 200000, "seconds": 10 }
]
```

The report multiplies eligible bytes by the lowest and highest observed seconds
per byte in each lane. A missing measurement yields `null`. One observation gives
equal endpoints. This is a sensitivity range for serial processing work. It
does not model variance, concurrency, fixed startup work or elapsed deployment
time. Keep the hardware, configuration and cache state comparable.
