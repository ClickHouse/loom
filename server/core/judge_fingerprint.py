"""The form of a judge fingerprint: `jf1:` and 32 lower-case hex characters.

`server.observability.judge_trust.fingerprint` writes one, and a release-tier regression
suite result set names one in `config.judge`. The pattern lives here so the domain
packages, which cannot import observability, read the same one."""

from __future__ import annotations

import re
from typing import Final

FINGERPRINT_RE: Final = re.compile(r"jf1:[0-9a-f]{32}")
