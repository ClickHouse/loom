"""The modes a worker source is set up in."""

from typing import Literal

type WorkerMode = Literal["live", "snapshot", "selected_refresh"]
