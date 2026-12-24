"""Where a `linear` source's issues, projects, project updates and customer requests are
stored: `linear://<organization>/<kind>/<id>` (`kinds.linear.address`). The catalogue
card reads a copy's item off this prefix, and the kinds package imports the card, so the
prefix lives apart from the kind. Pure: no I/O."""

from __future__ import annotations

from typing import Final

ADDRESS_PREFIX: Final = "linear://"
