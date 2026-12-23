"""`live.query` as the op serves it: with a read receipt for each live leg its calls ran.

The receipt recorder lives with the memory plane's (`server.memory.app.read_receipts`),
which an op declaration of this plane may not import, so the handler is wrapped here and
the op is declared with it. The answer names no stored item: each leg that answered has
its `live_op` row, and each item-shaped hit it served its `live_item` row
(`live_receipt_items`), from the legs the handler hands on (`_live_legs`).
"""

from __future__ import annotations

from server.live.app.query import handle_live_query
from server.memory.app.read_receipts import live_query_items, records_receipts
from server.memory.domain.read_receipts import RECEIPT_COVERAGE_MIGRATION

receipted_live_query = records_receipts(live_query_items, required_from=RECEIPT_COVERAGE_MIGRATION)(
    handle_live_query
)
