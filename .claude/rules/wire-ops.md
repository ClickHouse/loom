---
paths:
  - "server/**/api/**"
  - "server/operations/**"
  - "server/transport/**"
  - "sdk/**"
  - "server/auth/**"
  - "server/observability/budgets.py"
---

# Wire operations, transports and auth

- `server/operations/base.py` defines `Operation`, `Role` and `grant_rank`; `server/transport/mcp_primer.py` renders the primer and answers `prompts/*` / `resources/*`; `server/observability/budgets.py::effective_budget_ms` resolves each op's latency budget (runtime and per-consumer overrides).
- Nothing below `server/transport/` imports it (`tests/unit/test_transport_layering.py`), and `package_contract_allowlist.txt` only shrinks: fix the import, never add an exception.
- Models in `server/<domain>/api/models_<group>.py` import no handler; the `Operation` and its `OPERATIONS` entry live in `ops_<group>.py`. `server/operations/registry.py` imports each list, and the handler in `server/<domain>/app/` imports its models at module top. Transports discover ops from the registry; a change that edits transport code to add an op is in the wrong place.
- After any op or field change: `python -m scripts.codegen.<gen>` for `sdk_py_gen`, `sdk_py_client_gen`, `sdk_ts_gen`, `sdk_rb_gen`, `sdk_rust_gen`, `sdk_rust_gen --fixtures`, `sdk_go_gen`, `docs_reference`, `op_reach_census`, `plugin_eval_tools`. Generated SDK files are never edited by hand.
- Whether an agent calls `memory.set` or `memory.pin` is the model's judgement from the tool description (`server/transport/mcp_descriptions.py`), not a pattern match: change the wording, not a regex.
- A field description is what a model reads when it calls the tool: one sentence on what the value does, its unit and its default.
- The default MCP `tools/list` has a token ceiling (`test_mcp_listing_budget.py`); a new tool joins the default listing only when an agent needs it without asking.
- Auth fails closed and runs first: a revocation list not yet loaded, a missing grant or an unverifiable token refuses; an admin gate reads the effective auth mode, not a default; the idempotency replay is scoped to the caller and checked after auth.
- `tests/unit/session_content_senders.json` pins by digest (`reviewed_source_sha256`) each sender with a reviewed exception under `sites` (a call to an op without `session_content=True`) and each module that builds those bodies. An edit to a pinned file fails `tests/unit/test_session_content_senders.py` until the same PR, after checking that the edit sends nothing new, renews the digest of each changed file (the Codex copy has its own) and the key of any `sites` entry whose call changed (a shell entry's key covers all its code). A new send uses an op with `session_content=True`, or gets a reviewed exception under `sites` whose file joins `reviewed_source_sha256`.
- A removed field is served and named in `ignored_args`; the PR body's changelog entry names it.
- Guide: [adding-an-operation](../../docs/development/adding-an-operation.md).
