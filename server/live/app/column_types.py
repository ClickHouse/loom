"""clickhouse-connect's column type parser, as the live plane calls it (`parse`)."""

from __future__ import annotations

import logging
from contextvars import ContextVar

from clickhouse_connect.datatypes import registry as type_registry
from clickhouse_connect.datatypes.base import ClickHouseType

# Set while `parse` runs.
_PARSING: ContextVar[bool] = ContextVar("live_type_parsing", default=False)


class _ParseQuiet(logging.Filter):
    """Drops the parser's records while `parse` runs (`_PARSING`)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not _PARSING.get()


logging.getLogger(type_registry.__name__).addFilter(_ParseQuiet())


def parse(type_name: str) -> ClickHouseType:
    """`type_name` parsed by clickhouse-connect (`registry.get_from_name`), which raises for
    a type it cannot parse, leaving no name behind. The parser keeps every name it parses,
    an element's included, in its cache (`registry.type_cache`) with no bound or expiry,
    and logs a base type it does not know at ERROR with the whole name; a column type's
    name can hold request text or a table's Enum labels. So the names this parse added to
    the cache are removed, and the parser's records are dropped while it runs, on this
    context alone. A name another parse added meanwhile is removed too, which costs that
    one a re-parse."""
    cache = type_registry.type_cache
    before = set(cache)
    token = _PARSING.set(True)
    try:
        return type_registry.get_from_name(type_name)
    finally:
        _PARSING.reset(token)
        for name in cache.keys() - before:
            cache.pop(name, None)
