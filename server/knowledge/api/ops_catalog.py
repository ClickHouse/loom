"""The `knowledge.catalog` operation declaration; its wire models are in `models_catalog`."""

from __future__ import annotations

from server.knowledge.api.models_catalog import KnowledgeCatalogInput, KnowledgeCatalogOutput
from server.knowledge.app.catalog import handle_catalog
from server.operations.base import Operation, Role

knowledge_catalog = Operation(
    name="knowledge.catalog",
    maturity="stable",
    input_model=KnowledgeCatalogInput,
    output_model=KnowledgeCatalogOutput,
    handler=handle_catalog,
    idempotent=True,
    required_role=Role.VIEWER,
)

OPERATIONS = [knowledge_catalog]
