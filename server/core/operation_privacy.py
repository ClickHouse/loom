"""Payloads kept out of diagnostics even when the caller opts into capture.

Every transport, the ledger and the read-scope gate ask `retains_no_payload`, so an
op joins this handling by name here, with no transport change."""

KNOWLEDGE_SOURCE_LIVE = "knowledge.source.live"


def retains_no_payload(operation: str) -> bool:
    return operation == KNOWLEDGE_SOURCE_LIVE
