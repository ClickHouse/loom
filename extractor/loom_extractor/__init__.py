"""Loom's reference extractor: source bytes into the extraction artifact, served
over HTTP by `service` and run one extraction per child process by `child`.
`source` detects and decodes, one module per format parses. Nothing here
imports the Loom server, and the service holds no Loom or database credential.
"""

import os

# ONNX Runtime, which runs the speech models, reports usage to its vendor unless this
# is set before the library loads: it keeps a device identifier under the home
# directory, writes to the temporary directory and starts an uploader.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"

from loom_extractor.source import (
    KNOWN_FORMATS,
    PARSED_FORMATS,
    ExtractionError,
    Options,
    decode,
    detect_format,
    extract,
)

__all__ = [
    "KNOWN_FORMATS",
    "PARSED_FORMATS",
    "ExtractionError",
    "Options",
    "decode",
    "detect_format",
    "extract",
]
