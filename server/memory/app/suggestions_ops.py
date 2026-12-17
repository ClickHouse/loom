"""Handler for memory.suggestions."""

from __future__ import annotations

from server.memory.api.models_suggestions import MemorySuggestionsInput, MemorySuggestionsOutput
from server.memory.app import link_suggestions


async def handle_memory_suggestions(input: MemorySuggestionsInput) -> MemorySuggestionsOutput:
    return await link_suggestions.list_page(input.org, input.namespace, input)
