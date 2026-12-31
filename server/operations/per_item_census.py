"""Every surface that can serve per-item content, each under one rule.

A per-item item is a copy read through its own access list; a per-item row is a stored
row whose label carries such an item, or one kept in a person's own scope
(`server.core.per_item_scope`). Each surface follows one of three rules:

1. A bulk or export read serves no item unless asked, and of the rows that carry one at
   most those the caller wrote.
2. Any other read serves what the caller's per-item check admits; a recall read only when
   asked, within its collection's limit.
3. A surface whose readers Loom cannot check one by one serves none: a rendered block, a
   SQL view, a command that publishes what it reads, an operator command that writes for
   publication, a webhook event.

The ops take their class from `server.operations.content.CENSUS` (rules 1 and 2, and 3
for a rendered block), read from the registry. This module classifies the rest: the SQL
surface's views, the client commands that publish what they read and those that show it
only to the person who runs them, the operator commands, the webhooks and the reads the
server makes on its own, and it names the reads earlier releases' clients make on their
own. `tests/unit/test_per_item_census.py` reads the registry, `schemas/schema.sql` and
the earlier clients' reads that `tests/fixtures/previous_release.json` holds, and fails on
an entry left unclassified or a surface that breaks its rule;
`tests/unit/test_publication_commands.py` reads the client commands' sources.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, Literal

from server.core import client_build, naming
from server.operations.content import census_class

ViewKind = Literal["emits_rows", "carries_none"]

# Each view of the SQL surface (`sql_v1_*`): one that can emit a memory row, a version, a
# conversation turn or a memory key, whose row policy carries `VIEW_PREDICATE`, or one
# that carries none of them.
VIEWS: Final[Mapping[str, ViewKind]] = {
    "sql_v1_agent_events": "emits_rows",
    "sql_v1_conversations": "emits_rows",
    "sql_v1_memories": "emits_rows",
    "sql_v1_memory_history": "emits_rows",
    "sql_v1_runs": "carries_none",
    "sql_v1_usage_daily": "carries_none",
}

# The term in each row policy of a view that emits rows: it leaves out the mirrors and the
# derived shadows, which hold every row whose label carries an item or a kept entry.
VIEW_PREDICATE: Final = naming.not_reserved_sql()


@dataclass(frozen=True)
class Command:
    """A command that publishes what it reads to people no per-item check runs for: a
    bundle committed to a repository, a pull request's description, a repository's
    instruction files, a file a person downloads."""

    command: str
    # The file that sends its reads.
    source: str
    # Each bulk or rendered read its source posts, with the `include_per_item` it sends:
    # `False` on a bulk read, None (no field) on a rendered block.
    reads: Mapping[str, bool | None]
    # Each other census op its source posts, with why no row it serves reaches what the
    # command publishes.
    unpublished: Mapping[str, str] = field(default_factory=dict)


CLIENT_COMMANDS: Final[tuple[Command, ...]] = (
    Command(
        "loom export",
        "server/cli/okf.py",
        {
            "memory.bulk_get": False,
            "memory.export_evidence": False,
            "memory.keys": False,
            "memory.list": False,
        },
        {
            "memory.set": "`loom import` writes a bundle's entries with it; no answer reaches one",
            **dict.fromkeys(
                ("namespace.list", "namespace.list_mine"),
                "they name the namespaces an export of every one reads, and a bundle keeps "
                "each name alone, as its folder",
            ),
        },
    ),
    Command(
        "loom pr decisions", "sdk/python/loom/cli_pr_decisions.py", {"decision.pr_block": None}
    ),
    *(
        Command(name, f"integrations/{plugin}/bin/{name}.mjs", {op: None})
        for plugin in ("claude-code-plugin", "codex-plugin")
        for name, op in (
            ("loom-pr-decisions", "decision.pr_block"),
            ("loom-instructions", "memory.instructions_plan"),
        )
    ),
    # The Repairs page's snapshot download, whose file keeps none of the answer's counts.
    Command(
        "Repairs snapshot download",
        "frontend/src/api/maintenance.ts",
        {"namespace.snapshot": False},
        dict.fromkeys(
            ("memory.health", "memory.user_corrections.list", "ops.projection_failures.list"),
            "a dashboard page shows it to the person signed in; no saved file holds it",
        ),
    ),
)

# The client commands of the sources `tests/unit/test_publication_commands.py` scans that
# publish nothing: each shows what it reads only to the person who runs it, in their own
# session, so its reads keep the rule of their class. By source, with what it shows.
CALLER_COMMANDS: Final[Mapping[str, str]] = {
    f"integrations/{plugin}/bin/{name}.mjs": shows
    for plugin in ("claude-code-plugin", "codex-plugin")
    for name, shows in (
        ("loom-brief", "the person's session briefs, which it lists, loads and saves"),
        (
            "loom-code-locate",
            "the code locations that answer the person's one question, printed to its caller",
        ),
        ("loom-memories-waiting", "the memories held for the person's review, and their decisions"),
        ("loom-runs", "the person's active runs and the questions that wait for them"),
    )
}


@dataclass(frozen=True)
class Surface:
    """A surface outside the ops: what keeps it to its rule, and the function that does."""

    name: str
    reason: str
    # `module:function`.
    where: str


# The commands an operator runs with the store credentials, which read the stores
# directly to write for publication.
OPERATOR_COMMANDS: Final[tuple[Surface, ...]] = (
    Surface(
        "loom entity-export",
        "it writes the entity graph, which takes nothing from a row a label set names",
        "server.memory.app.graph_holders:derives_graph",
    ),
)

# What Loom sends to a receiver whose token no per-item check ran for.
WEBHOOKS: Final[tuple[Surface, ...]] = (
    Surface(
        "memory webhook events",
        "a change in a derived shadow, where every labelled or kept row is stored, raises no event",
        "server.memory.app.webhooks:announce",
    ),
    Surface(
        "task inbox webhook",
        "a labelled line, and every event of a task whose line is labelled, is left out",
        "server.tasks.app.per_item:unlabelled",
    ),
)

# The recall reads the server makes on its own, outside a request the transport bound.
RECALL_SURFACES: Final[tuple[Surface, ...]] = (
    Surface(
        "MCP primer profile",
        "it binds a recall read's scope, under the `include_per_item` the connection names: "
        "the caller's own sections when it names none, no section under `false`",
        "server.core.per_item_scope:primer_scope",
    ),
)

# The reads an earlier release's stores, sessions, recall callbacks and plugin hooks make
# on their own (`server.core.client_build`).
EARLIER_AUTOMATIC_READS: Final = client_build.EARLIER_AUTOMATIC_READS

# The rule (2) reads an earlier release's clients make on their own that, as those
# clients call them, serve no row a label or a kept entry can carry, so the earlier-client
# rule need not name them.
EARLIER_READS_WITHOUT_ROWS: Final[Mapping[str, str]] = {
    "code.changed_paths": "the paths two commits differ in, from the repository's mirror",
    "code.files": "the repository's files and their declarations, from the code index",
    "code.history": (
        "pull requests and items from the code index's history, and each linked run's goal, "
        "which is stored with no per-item line"
    ),
    "code.index_status": "the code index's coverage and health",
    "code.map": "the repository's map, from the code index",
    "code.rename_plan": "a rename's edits and the old name's mentions, from the repository's files",
    "code.repos": "the repositories the caller reads, with their index health",
    "code.test_gate": "the tests that cover the changed files, from the code index",
    "code.test_home": "where a source file's tests live, from the code index",
    "code.verify_citations": (
        "the citations the caller sent, checked against the code index and the repository's history"
    ),
    "collection.list": "the collections the caller reads, by name and description",
    "conflicts.list": "the plugin asks only how many conflicted rows it holds (`count_only`)",
    "context.fetch": "a result the caller parked itself (`context.offload`), by its key",
    "memory.suggestions": (
        "the plugin asks only how many suggestions the caller made (`count_only`, `mine`)"
    ),
    "namespace.get": "the namespace's own settings",
    "namespace.try_ontology": "the namespace's registered vocabulary terms the sent text names",
    "task.counts": "counts of the inbox's tasks by state, without a task's text",
}


def unclassified() -> list[str]:
    """The registered ops that answer content and have no census class, by name."""
    # The registry imports every op module: read it when asked, not when the tables are.
    from server.operations.registry import ALL_OPERATIONS

    return sorted(
        op.name for op in ALL_OPERATIONS if op.returns_content and census_class(op) is None
    )


def complete() -> bool:
    """Whether every registered op that answers content has a census class."""
    return not unclassified()
