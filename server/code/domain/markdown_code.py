"""Where Markdown text quotes code: a code span on one line, which GitHub renders with no
markup or reference inside it."""

from __future__ import annotations

import re
from typing import Final

# a code span on one line
TICKED: Final = re.compile(r"`([^`\n]+)`")
