"""Operations over the wire models in `server.memory.api.models_loom_search`."""

from __future__ import annotations

from server.memory.api.models_loom_search import SearchInput, SearchOutput
from server.memory.app.loom_search.handler import handle_search, shed_hit_links
from server.memory.app.read_receipts import records_receipts, search_query_items
from server.memory.app.served_reads import records_served, search_query_keys
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

search = Operation(
    name="search.query",
    # MCP serves it as the `loom_search` tool (synthetic descriptor).
    mcp_tool="loom_search",
    input_model=SearchInput,
    output_model=SearchOutput,
    handler=records_served(search_query_keys)(records_receipts(search_query_items)(handle_search)),
    idempotent=True,
    required_role=Role.VIEWER,
    contract=1,
    reply_shape=ReplyShape(
        kind="items",
        paths=(
            "memory.results",
            "knowledge.results",
            "conversations.results",
            "tracker.results",
            "catalog.results",
            "live.results",
        ),
        narrow=("top_k", "sections", "bodies", "fields", "snippet_chars"),
        narrow_items=(("snippet_chars", "knowledge.results"),),
        # The connected sources' hits come last, and a cut names the live handle that pages
        # the ones it left out (`cut.next_live`).
        live_paths=("live.results",),
        # The memory section's reader block repeats its hits' excerpts, and the knowledge
        # section's fold count counts the copies of every hit it held: a page of the cut
        # counts those of the hits it serves.
        derived=(
            ("memory.results", ("memory.reader_block", "memory.reader_instructions")),
            ("knowledge.results", ("knowledge.dedupe_collapsed",)),
        ),
        # A cut of any list parks the next documents of a listing by date with its dropped
        # hits, so the knowledge section's own continuation goes while the cut names a
        # `next`: the reply names one.
        replaced_by_next=("knowledge.cut",),
        shed=shed_hit_links,
        spare=("memory.private_results",),
    ),
)

OPERATIONS = [search]
