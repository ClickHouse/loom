"""A namespace admin's confirmation of an entity catalogue partition the removal guard
holds."""

from server.live.api.models_catalogues import (
    LiveCatalogueConfirmInput,
    LiveCatalogueConfirmOutput,
)
from server.live.app.catalogues import handle_live_catalogue_confirm
from server.operations.base import Operation, Role

live_catalogue_confirm = Operation(
    name="live.catalogue.confirm",
    maturity="experimental",
    input_model=LiveCatalogueConfirmInput,
    output_model=LiveCatalogueConfirmOutput,
    handler=handle_live_catalogue_confirm,
    # A repeat finds the partition no longer held and answers `not_held`.
    idempotent=False,
    writes=True,
    required_role=Role.ADMIN,
    # The handler writes the confirmation's one audit row, strictly and before the state;
    # a dry run writes none. The transport's row is written after the handler and is
    # fail-open.
    audit=False,
)
OPERATIONS = [live_catalogue_confirm]
