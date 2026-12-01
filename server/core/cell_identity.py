"""A cell's identity bounds, importable without loading server configuration."""

from __future__ import annotations

import re

# A cell's name: compared exactly, unique in the directory, and the middle field
# of the cell's SCIM tokens, so it holds no `_`.
NAME = re.compile(r"[a-z0-9-]{1,32}")
# The most UTF-8 bytes in a cell's deployment id and in a bot's name.
IDENTITY_BYTES = 64
