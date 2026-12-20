"""Loom server: the control plane over ClickHouse."""

import os

__version__ = "1.4.1"

# ONNX Runtime, which runs the local models, reports usage to its vendor unless this
# is set before the library loads: it keeps a device identifier under the home
# directory, writes to the temporary directory and starts an uploader. Every process
# that loads it imports this package first.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
