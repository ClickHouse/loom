# Loom test suite

| Directory                                                                 | Layer                                                                                        | Needs                                                                                        | CI job                |
| ------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- | --------------------- |
| `tests/unit/`                                                             | unit and contract tests: pure logic, handlers against fakes, registry and snapshot contracts | nothing: no network, no ClickHouse, no credential                                            | `unit` (random order) |
| `tests/unit/snapshots/`, `tests/unit/sdk_typing/`, `tests/unit/fixtures/` | pinned surfaces, type-contract cases, recorded inputs                                        |                                                                                              | `unit`                |
| `tests/integration/`                                                      | real serialization, auth, ClickHouse semantics, transports, workers                          | a control plane (`LOOM_BASE_URL`) and its ClickHouse                                         | `integration`         |
| `tests/analyzer/`                                                         | every statement builder's shapes through the ClickHouse analyzer                             | a migrated ClickHouse                                                                        | `integration`         |
| `tests/snapshots/`                                                        | the ClickHouse statements of each write and present-time read, a file an op and authority    | a control plane (`LOOM_BASE_URL`) and its ClickHouse; `make write-shapes` rewrites the files | `integration`         |
| `tests/code_lanes/`, `tests/fixtures/code_lanes/`                         | the multilingual extraction corpus and its expected rows                                     | nothing                                                                                      | `unit`                |
| `tests/fixtures/code_diagram/`, `tests/fixtures/code_diagram_graphs.py`   | Mermaid goldens: `test_code_mermaid.py` renders and checks them, vitest parses them          | nothing                                                                                      | `unit`, vitest        |
| `tests/fixtures/curator/`                                                 | the missing-knowledge report cases `test_curator_pass.py` drafts from                        | a control plane (`LOOM_BASE_URL`) and its ClickHouse                                         | `integration`         |
| `tests/inventory/`                                                        | the inventory and feature ledger ([README](inventory/README.md))                             | git                                                                                          | `unit`                |

## Tiers and markers

Marks must be registered (`strict_markers`). An unknown mark fails collection.

| Marker              | Meaning                                                               | Where it runs                                                                     |
| ------------------- | --------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| none                | ordinary test of its directory's layer                                | the directory's job                                                               |
| `slow`              | takes more than a few seconds                                         | `integration`                                                                     |
| `destructive`       | stops merges, or drops or rewrites shared objects                     | a disposable ClickHouse only                                                      |
| `provider`          | calls a real LLM or embedding provider                                | skips without its key                                                             |
| `local_model`       | runs the local embedder's libraries: a tokenizer count, a model build | `local-model`; elsewhere a case skips without the libraries or the files it needs |
| `recovery`          | kills, restarts or resumes a worker, saga or migration mid-flight     | `integration`                                                                     |
| `oldest_clickhouse` | an integration file whose behaviour depends on the ClickHouse release | `integration`, and `integration-oldest` on the oldest release Loom runs on        |

`pytest.mark.flaky` (rerunfailures) hides a flake instead of fixing it. The inventory lists every use as a smell.

A unit file whose cases run this tree's code as real processes stays in `tests/unit`, unmarked, though a case takes a few seconds: `tests/unit/test_lite_ephemeral_process.py` sends real signals and closes real pipes on the Lite supervisor. It needs no ClickHouse and no Loom server, which is what the `integration` job provides.

## Rules every test keeps

- **Order-independent and parallel-safe.** The unit job runs in parts on separate runners (`LOOM_TEST_SHARD`, `tests/_shards.py`), each under pytest-randomly with a printed seed and one pytest-xdist worker per core. A test writes only under `tmp_path` and listens only on port 0, since another test runs beside it. To reproduce a failure in part k of n, prefix the commands that name `tests/unit` with `LOOM_TEST_SHARD=k/n`, so they shuffle the same files the part did (in a checkout with no untracked test files, which would join the split); run the ones that name test ids without it, since the split is worked out from the paths on the command line:
  - the seed's order: `pytest tests/unit -p randomly --randomly-seed=<seed>`, without `-n`. The seed fixes the order, but xdist hands tests to workers as they free up, so only a run without `-n` repeats it exactly;
  - a neighbour that breaks it: `pytest -p randomly --randomly-seed=<seed> --randomly-dont-reorganize <earlier ids> <failing id>`, which runs the ids in the order given with the same per-test random seeds as CI. The CI log does not say which tests shared the failing test's worker; the earlier ids are the ones before the failing test in `pytest tests/unit -p randomly --randomly-seed=<seed> --collect-only -q`. Start with those from its own file, and halve them until one is left;
  - two tests colliding while they run at once: the same with `-n 2` and the two ids.
- **Collection is deterministic.** Every xdist worker collects the suite and must get the same test ids, so a parametrize id never comes from `uuid4()`, the clock or a random draw.
- **State goes back as it was found.** `tests/unit/conftest.py` holds autouse guards. Each one resets its state and fails the test that leaked it:
  - settings fields: use the `settings_override` fixture or `monkeypatch.setattr(settings, ...)`;
  - the auth principal; the query tag, the cost accumulator and the saved provider keys (reset, not failed);
  - a worker pass that a sync test or fixture bound with `pass_context.begin`: clear it with `pass_context.clear()` in a `finally` or the fixture's teardown;
  - a budget shape a sync test noted outside a coroutine (`decision_trust.row_trust` notes one when it is called, not when it is awaited): make the call inside a coroutine, as a handler does;
  - a mentor hint code a sync test published, through a transport's mentor helper (`_mentor_hint`, `_mentor_headers`) or `ledger.set_hint_context`: call the helper in `contextvars.copy_context().run(...)`;
  - the security mirrors and ClickHouse statement guards that `server.wiring.wire()`, which every in-process CLI command runs, registers in Postgres mode (reset, not failed);
  - environment variables, the working directory, `logging.disable` and non-daemon threads left running: use `monkeypatch`, and join what you start. The root logger (handlers, level and the CLI's logging latch) is reset after every test without failing it. `sys.path` is not checked, because bench modules insert their directory on first import;
  - pending tasks on the session loop;
  - the LLM and embedder singletons. A test double left in either cache fails the test, and the embedding cache is emptied after every test;
  - a test double bound at import: a repository module outside `tests/` and dot directories (`server/`, `scripts/`, `bench/`, ...) first imported while a test patches a name it imports (`from pkg import Name` under `patch("pkg.Name")`) would keep the double for the rest of the process. A double is a mock (an autospec'd function included), an instance of a class defined under `tests/`, or a function or class defined under `tests/`; a `SimpleNamespace`, a `partial` or a plain value is not one. After such a test every repository module first imported in it, `tests/` helpers included, is dropped (reset, not failed), so the next import binds the real names. A module first imported in a module-, class- or session-scoped fixture's setup is outside that window. The op registry, and with it the module of every op's handler, is imported in a session-scoped fixture of `tests/conftest.py` (`_op_registry_imported`), for every suite: a handler imports the registry inside a function, so a run of files that do not import it would otherwise first import those modules inside a test, under its time bounds and its doubles, and inside each test after it again.

  They also empty the module caches (search key axis, corpus stats, error codes, deferred ledgers) before and after every test. `tests/conftest.py` unfreezes the garbage collector after every test of every suite, since the server's startup freezes its heap (reset, not failed).

- **Async tests.** The event loop is session-scoped (`asyncio_mode = "auto"`), so `@pytest.mark.asyncio` is optional. Use `await asyncio.sleep(...)`, never `time.sleep`. To wait for a condition, poll with a bounded `time.monotonic()` deadline rather than a fixed sleep. A test that leaves the process's Postgres pool on another loop (one `asyncio.run` opened, or a function loop) fails at its teardown, as does an integration test that leaves the ClickHouse client connected there (`tests/_loop_state.py`): while such a pool is held, every `pg.close_pool()` on the session loop raises `ProcessStopping`. Await that work in an async test instead; a test that needs a loop of its own patches in a registry of its own (`pg._pools`, `pg._opening` and `pg._closing`).
- **Deterministic time and randomness.** Inject a clock (a `_utcnow`-style seam) instead of comparing with the wall clock, and pass seeds explicitly. A dated fixture compared against today's date will eventually fail. A new test that waits on a sub-second cleanup deadline read by `pg`, `pg_migrate`, `cell_control` or `provider_barrier`, or by the test's own loop (a native-command drain), takes the `pg_clock` fixture from `tests/unit/conftest.py` and runs on a function loop, so a paused process cannot spend the deadline. A module with its own clock is added to the fixture before its first such test. A fixture declared with `loop_scope="function"` that runs that loop on a manual clock (`idle_time`) starts with `needs_function_loop(request)` from `tests/unit/clock_fake.py`: for a test on the session loop, or a plain function, that clock never moves, and the guard fails such a test at setup in the fixture's name. A fixture declared with no `loop_scope` that runs its loop, the session loop, on a manual clock starts with `needs_session_loop(request)`: for a test under `pytest.mark.asyncio(loop_scope="function")`, or a plain function, that clock never moves either. A test whose close child can cancel itself stays on the wall clock with bounds far above a pause. If a close (`Owner.close`, `pg.close_owned`) looped on a cancelled close child, it would always be ready to run, a manual clock would never reach its deadline, and the test would hang (the suite has no per-test timeout) instead of failing.
- **A child Python process is bounded.** A new test that starts a Python process which imports the server passes `INNER_TIMEOUT_S` from `tests/_inner_run.py` to `pytester.runpytest_subprocess`, or starts the process with `run_inner` from the same module, which fails the test with the child's output so far when the bound passes. The suite has no per-test timeout: without a bound, a child that hangs ends the job at the job's limit. A case that asserts how long a child's code takes asserts it inside the child, on a manual clock (`tests/unit/clock_fake.py`), and bounds the child with `run_inner`: the time the child takes on the host, its imports included, is no part of the claim. A case with parameters starts one child for all of them with `run_inner_cases`, whose program ends with `run_each`: the child writes one line a parameter, and the case fails with the parameter's name.
- **Unit tests never read the developer's environment.** The unit conftest removes `LOOM_*`, provider keys and `PYTHON_DOTENV_DISABLED` before `server.settings` loads, and it shadows the integration suite's `.env` loader and token minting.

## Shared unit helpers

Each helper is narrow and typed, and a new one comes with a test of its own; an underscore module with none is held by the tests that import it. A helper builds the input or plays a boundary; the scenario and its assertions stay in the test.

| Module                                 | What it gives a test                                                                                                                                                                                    |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tests/unit/ch_fake.py`                | `RecordingCH`: routed reads, recorded writes, and a failure on an unrouted read                                                                                                                         |
| `tests/unit/llm_fake.py`               | `ScriptedLLM`: scripted replies and faults, recorded prompts                                                                                                                                            |
| `tests/unit/clock_fake.py`             | `ManualClock`: time that moves only when told, and a record of every sleep; `idle_time`: a loop whose time moves only while every task waits; `needs_function_loop`, `needs_session_loop`: its guards   |
| `tests/unit/principals.py`             | `principal(...)` builds an `AuthInfo`; `acting_as(...)` sets it and always resets it                                                                                                                    |
| `tests/unit/not_public.py`             | `not_public(kind)`, `NOT_PUBLIC`: a block where diagnostics are not public (private work, a mirror-marked owner); `unfiltered_lines`: what it logs                                                      |
| `tests/unit/posture_world.py`          | `RestrictedDirectory`, `ORG`, `MIRROR`, `sent`, `wire_client`, `WireLLM`, `LLM_URL`, `EMBED_URL`, `reranker`, `memory_hit`, `knowledge_hit`, `code_unit`, `ask`, `assistant`: calls by text's namespace |
| `tests/unit/bisect_world.py`           | `BisectSource`, `BisectRepo`, `issue_record`, `scan_prs`, `BODY`, `STATS`, `SRC`: a bisect's reads; `WindowSource`, `window_row`: a fusion window                                                       |
| `tests/unit/code_search_world.py`      | `ChunkRepo`, `chunk_row`, `Embedder`, `ISSUE`, `PickModel`: code.search over four made-up units, and a pick model that keeps what it was sent                                                           |
| `tests/unit/tracker_ask_world.py`      | `wired`, `RouteSource`, `ask_input`, `ORG`, `CODE_NS`, `QA`: memory.ask's code namespace bound to a tracker with test, release, component records                                                       |
| `tests/unit/identity_world.py`         | `IdentityDirectory`, `directory`: identity headers' reads, stubbed; `request_as(...)`: a token's request; `embedding_stub(...)`: a job's row                                                            |
| `tests/unit/memory_ask_world.py`       | `make_env(...)` and `ask_memory(...)`: a two-call `memory.ask` against fakes, whose model records each call                                                                                             |
| `tests/unit/model_cache_fake.py`       | `CacheTables`: the model caches' tables; `settle()`: waits for the cache writes left running                                                                                                            |
| `tests/unit/stored_advice_fake.py`     | `StoredAdvice`: the two advice tables and their key leases as every process shares them, on a `ManualClock`; `install(...)` puts them in place                                                          |
| `tests/unit/memory_rows.py`            | a full `loom.memory` FINAL projection row                                                                                                                                                               |
| `tests/unit/schema_ddl.py`             | one object's DDL and columns from `schemas/schema.sql`                                                                                                                                                  |
| `tests/unit/_tracker_config.py`        | the tracker source and credential JSON, the way a deploy sets them                                                                                                                                      |
| `tests/unit/install_versions.py`       | `GUARD_CASES`: release versions as `install.sh`'s downgrade guard orders them                                                                                                                           |
| `tests/unit/_memory_search_pkg.py`     | patching a name every module of `server/memory/app/search/` binds                                                                                                                                       |
| `tests/unit/git_repo.py`               | `git(repo, ...)`: git in a repository the test made, no signing, no hooks                                                                                                                               |
| `tests/unit/markdown_links.py`         | the links and GitHub heading anchors of a Markdown page                                                                                                                                                 |
| `tests/unit/mcp_listing.py`            | `listed_tools(...)`: the tools `tools/list` sends a `?toolset=` connection, by name                                                                                                                     |
| `tests/unit/workflow_expressions.py`   | `expression_value(...)`: a workflow's `${{ }}` expression worked out as Python, over the contexts the test supplies                                                                                     |
| `tests/unit/code_edit_fakes.py`        | `EditRepo` and `run_edit_context(...)`: `code.edit_context` over made-up index rows                                                                                                                     |
| `tests/unit/code_bundle_fakes.py`      | `World`, `FakeRepo` and `install(...)`: `code.read` with `prefix` over made-up index rows, mirror blobs and call sites                                                                                  |
| `tests/unit/code_closing_fakes.py`     | `World`, `ledger_row`, `issue`, `world`: one entry's ledger rows as the closing links' catch-up reads them, and a link writer that keeps each owner's derivation record                                 |
| `tests/unit/join_fake.py`              | `wire_join(...)` and `directory_row(...)`: `namespace.join` over a fake directory row, admin list and grant lookup, with the rows it writes                                                             |
| `tests/unit/namespace_get_fake.py`     | `registry_row(...)`, `wire_namespace_get(...)` and `get_namespace(...)`: `namespace.get` over a made-up registry row, with no tag registry, guide or document rules                                     |
| `tests/unit/copy_fakes.py`             | `unlabelled_copies(...)`: every `memory.copy_to` and `memory.cross_promote` copy unlabelled, into a destination that holds no version of its key                                                        |
| `tests/unit/_document_people_conn.py`  | `DocumentPeopleConn`: an org's document heads and owed rows, as a user erasure's paged rewrite of the user's name reads and rewrites them                                                               |
| `tests/unit/_erasure_steps.py`         | `PageConn`, `serve_pages(...)`: a paged erasure step's Postgres connection, which answers scripted pages and keeps each transaction's statements (`Statements`)                                         |
| `tests/unit/_pg_counts.py`             | `CountConn`, `counting(...)`: a dedicated Postgres connection that answers each count of the erasure census and failover guard with 1 and keeps it; `on_a_bitmap_read(...)`: what a count by name sends |
| `tests/unit/sdk_signin_header.py`      | `assert_refusal(...)`, `Op` and `blocking_get(...)`: the SDK's refusal of a sign-in token, an op that keeps each header, one blocking request                                                           |
| `tests/unit/served_routes.py`          | `flattened(...)`: the app's routes, each included router's own in its place; `every_route()`: those and the routes of routers a setting attaches; `route_bodies()`: each non-op route's declared body   |
| `tests/unit/journey_answers.py`        | `journey_answers(...)`: each request of the `loom` command or a worker answered from its op's queue and recorded; `served`, `refused`, `whoami`, `evidence_pack`: answers their models accept           |
| `tests/unit/okf_fakes.py`              | `FakeLoom`, `Deployment`, `entry`, `bundle`, `TOKEN`: the memory ops `loom export` and `loom import` call, one per namespace, and the bundle an export of listed rows writes                            |
| `tests/unit/_absorb_client.py`         | `FakeClient`, `opening(...)`: a ClickHouse client that records whether it was closed, and a `move_ch.connect` that keeps each client the absorb opens                                                   |
| `tests/unit/_assistant_script.py`      | `ScriptedModel`, `Turn`, `run_answer(...)`, `whole_response(...)`, `tool_call(...)`: one assistant answer played offline through the runtime as the chat route streams it, and a composite call's parts |
| `tests/unit/_audit_key_fake.py`        | `fake_audit_key(...)`, `FakeAuditKeys`: `server.core.audit_keys` over two Ed25519 keys, before and after a rotation, so a test runs the real verifier against a fake key store                          |
| `tests/unit/_audit_key_table.py`       | `audit_key_table(...)`, `Table`: a fake `loom.audit_keys` on a clock the test moves, and the process state around it, for the tests that sign and check notes with the audit key                        |
| `tests/unit/_bench_answers.py`         | `answer_under(...)`: a knowledge search's answer as the server serves it to the retrieval bench harnesses, with the reranker in force and the one applied                                               |
| `tests/unit/_call_graph.py`            | `callees`, `calls_method`, `paths_to`, `callers_of`: the calls a function can make, read from its source and followed into every function of `server` it names                                          |
| `tests/unit/_cell_move_model.py`       | `explore(...)`, `Steps`, `Violation`, `assert_holds`, `assert_breaks` and each broken guarantee's text (`I1_FLIP`, ...): the shared parts of the state models of moving an org between cells            |
| `tests/unit/_compliance_world.py`      | `World`, `section_pages(...)`, `pack_files(...)`: the listings the evidence pack's access sections read, answered by org and namespace, page by page                                                    |
| `tests/unit/_covering_world.py`        | `World`, `install(...)`, `world`, `anchor_row`, `page_document`, `indexed`: a repository, its documents' anchors and the reads `knowledge.covering` makes, held in memory and recorded                  |
| `tests/unit/_credential_fields.py`     | `credential_fields(...)`, `input_fields(...)`: the input fields of an op that carry a credential, marked `CREDENTIAL` or named as one, at any depth                                                     |
| `tests/unit/_decision_reads.py`        | `got`, `search_hit`, `searched`, `history`, `chain` and their parts: decision reads as memory.get, memory.search, search.query, memory.history and memory.chain serve them, from the ops' output models |
| `tests/unit/_docs_tables.py`           | `section`, `table`, `cells`, `code_spans`, `ops_in`, `ts_methods`, `cli_help`, `cli_commands`: a docs page's sections, tables and code spans, and what a documented `loom ...` command stands for       |
| `tests/unit/_evidence_pack.py`         | `plan_of`, `capture`, `hold_of`, `stream`, `pack_bytes`, `local_entries`: an evidence pack built in process through the stream route's own body, its audit and export rows captured                     |
| `tests/unit/_fake_credentials.py`      | `OPENAI_KEY`, `AWS_KEY_ID`, `PRIVATE_KEY_LINES`, `PRIVATE_KEY_BLOCK`: credential shapes `reads_high` matches, each split so the secret scan does not read it as a key                                   |
| `tests/unit/_field_class_world.py`     | `classed_world(...)`, `parties_world(...)`, `requests_with_another_party(...)`: an org whose namespaces declare field classes, for a test of what a read masks                                          |
| `tests/unit/_fleet.py`                 | `heartbeats(...)`, `lowest_live(...)`: the live fleet's heartbeat read every rollout gate decides by, as rows or as their lowest schema version                                                         |
| `tests/unit/_gh_stub.py`               | a stand-in for the GitHub CLI, run as a program: it answers the `gh` calls of the instructions and ontology workflows from a JSON file of pull requests and records each call                           |
| `tests/unit/_goal_report_world.py`     | `world()`, `replay_world(...)`, `write(...)`: a measured-goal report's stored records, synthetic and held in memory, and the fixture under `bench/fixtures/goal_report/`                                |
| `tests/unit/_group_read.py`            | `answered(...)`: the group read's answer built from rows that list their members, as its statement compares them with a reader's emails                                                                 |
| `tests/unit/_health_client.py`         | `health_client(...)`: a client of `GET /v1/health` over a ClickHouse that answers, with no migration pending                                                                                            |
| `tests/unit/_hook_world.py`            | `hook_world(...)`, `copied_hook_world(...)`: the covering world of the file hook's tests, a source file covered by its repository's own document and by a glob of another page                          |
| `tests/unit/_hosts.py`                 | `resolves(...)`: answers the name lookups of `server.core.hosts`, the in-loop one and the system one                                                                                                    |
| `tests/unit/_injection_corpus.py`      | `CASES`, `SURFACES`, `serve(...)`, `answers(...)`, `Obedient`: the injection corpus, the read that returns a case's item, and a model that does what the copied text says                               |
| `tests/unit/_insert_sites.py`          | `sites`, `statements`, `server_sites`, `CONTENT_SITES`: the functions under `server/` that hold a statement writing a table, and each such statement, for the censuses that list them                   |
| `tests/unit/_marked_transport_exit.py` | `prepare(...)`, `assert_row(...)`, `Input`, `Output`, `Stopped`: isolated transport calls with a real ledger, accumulator and required writer                                                           |
| `tests/unit/_mcp_request.py`           | `handle_request(...)`: one JSON-RPC request dispatched in process, gated and observed as `/mcp` does, without the endpoint's `loom_op` routing and screen                                               |
| `tests/unit/_migration_example.py`     | `load_example(...)`, `EXAMPLE`: the example file of the agent framework migration guide, loaded as a module                                                                                             |
| `tests/unit/_module_assignments.py`    | `assigned(...)`: a module's top-level assignment read from its source with `ast`, for code the unit job does not install                                                                                |
| `tests/unit/_ontology_rows.py`         | `stored_row(...)`: a stored row of `loom.namespace_ontology`, every column at its default but the fields given                                                                                          |
| `tests/unit/_page_lists.py`            | `page_list(...)`, `record_keys(...)`: a string list a dashboard source file declares, read as the page sends it, and the keys of a record it declares                                                   |
| `tests/unit/_pg_tables.py`             | `migrated_sql()`: the Postgres migrations' SQL in apply order, less the `CREATE TABLE` of each table a later file drops                                                                                 |
| `tests/unit/_proven_rows.py`           | `source_row(...)`, `proven_value(...)`: a ClickHouse live source's stored row and a proven-query record's value                                                                                         |
| `tests/unit/_registry_seams.py`        | `install(...)`, `Seams`, `flat(...)`: the statements each store was sent by the namespace registry's reads, and the rows each answers                                                                   |
| `tests/unit/_run_reads_gate.py`        | `install_gate_key(...)`, `GateKey`: the run record's gate key as held, absent, or one that cannot be read or created, with its reads and creates counted                                                |
| `tests/unit/_sdk_scan.py`              | `functions`, `methods_of`, `senders`, `typed_reads`, `reads`, `reader`: a Python SDK module read with `ast`: its functions, the ones that post through a sender, and the reads each makes               |
| `tests/unit/_search_pages_fakes.py`    | `search_hit`, `cut_answer`, `BlobClient`, `PageStore`, `callers_namespaces`: memory.search pages: hits, the client that stores and reads a page, and a caller's namespaces                              |
| `tests/unit/_search_plan.py`           | `search_plan`, `plan_of`, `knowledge_plan`, `section_plan`, `answered`, `searched`, `turns_found`: plans and stand-ins for tests of `search.query`'s sections                                           |
| `tests/unit/_served_marks.py`          | `mark`, `check`, `decision_mark`, `decision_change`, `stored_decision_mark`, `superseded`, `changed`: served marks and check views as a reader is told them, for code and for decisions                 |
| `tests/unit/_table_mentions.py`        | `names_table`, `text_names_table`, `module_strings`, `module_constants`: whether code names a table in a statement, as a literal or through a table constant                                            |
| `tests/unit/_tracker_loom.py`          | `bind(...)`, `LoomGate`, `install(...)`, `reach(...)`, `loom_row(...)`: a tracker binding on Loom's store, and the source gate over it that answers and keeps each projected statement                  |
| `tests/unit/_tracker_statements.py`    | `configure(...)`, `capture(...)`, `READER_CALLS`, `RecordingGate`: every statement the tracker readers send for one namespace, captured at the source gate with no upstream                             |
| `tests/unit/_warm_graphs.py`           | `every_graph_warm(...)`: one ClickHouse replica that holds every graph loaded, for the vector read tests that are not about the warm gate                                                               |
| `tests/knowledge_factory_example.py`   | `comparable(...)`: an example result without the values that differ between runs                                                                                                                        |
| `tests/knowledge_factory_scripted.py`  | `ScriptedLoom`: a scripted server for the knowledge factory example, with `run(...)` and `cleanup(...)` of its two commands                                                                             |

A new shared helper earns its place when several independent files need the same stable boundary. Don't create a catch-all utils module.

## Skip policy

A test whose prerequisite is absent skips at setup with a reason that says how to supply it. It never errors during collection.

- A missing env var: `os.environ.get(...) or pytest.skip("set X to …")`.
- A quality assertion that only holds on a real embedder: `require_real_embedder`.

A skip is not a pass. When CI provides the prerequisite, the test must run there.

A prerequisite that is configured but broken is not absent: a set `LOOM_BASE_URL` that does not answer 200 on `/v1/health` fails `control_plane_url` with the URL and the error.

## Integration isolation

Every scenario mints its own identities, so tests never share rows:

- namespaces (`test-<random>`) and agents;
- tokens, through `mint_test_token` with the test's own org.

Cleanup runs on failure too, and it is checked by reading the data back, not by trusting a delete response. `ch_client` forces synchronous inserts, so a row is readable as soon as the insert returns.

## Adding a test

Put it in the layer that matches the boundary it checks, and name it after the behaviour it pins, not after an issue number. Then run:

```sh
pytest tests/unit/test_x.py -p randomly --randomly-seed=1   # and two more seeds
make format lint typecheck test-unit
```

The inventory gate adds the new file's row automatically. If the test adds the first reference to a feature listed in `tests/inventory/gaps.toml`, run `python -m tests.inventory.ledger --prune-gaps`.
