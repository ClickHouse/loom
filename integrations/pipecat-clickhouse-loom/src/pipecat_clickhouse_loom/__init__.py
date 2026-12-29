"""ClickHouse Loom memory processors for a Pipecat pipeline.

``LoomMemoryService`` is the adapter in ``loom.integrations.pipecat``. This
package publishes that adapter as ``pipecat-clickhouse-loom``, the
``pipecat-{vendor}`` name a Pipecat community listing requires. Installing it
installs ``clickhouse-loom[pipecat]``. ``pip install 'clickhouse-loom[pipecat]'``
still imports the same classes from ``loom.integrations.pipecat``.
"""

from __future__ import annotations

from importlib.metadata import version

from loom.integrations.pipecat import (
    LoomCaptureProcessor as LoomCaptureProcessor,
)
from loom.integrations.pipecat import (
    LoomMemoryService as LoomMemoryService,
)
from loom.integrations.pipecat import (
    LoomRecallProcessor as LoomRecallProcessor,
)

__version__ = version("pipecat-clickhouse-loom")

__all__ = [
    "LoomCaptureProcessor",
    "LoomMemoryService",
    "LoomRecallProcessor",
]
