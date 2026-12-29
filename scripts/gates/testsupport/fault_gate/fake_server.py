"""The servers' web process for the leakage file, whose in-process fake embedder gives a text
the vector the gate's stub gives it (embedder.vector).

The writers go on beside the file, and the second oracle searches for what they wrote with the
stub again. A row under the plain fake's vector is as far from its sentinel's as any other row,
so no search finds it. Each web process uvicorn spawns runs this module's body first, since it
is the parent's main module.
"""

from __future__ import annotations

import sys

from scripts.gates.testsupport.fault_gate.embedder import vector
from server.core import web_server
from server.embedding.fake import FakeNGramEmbedder


class _Plain(FakeNGramEmbedder):
    """The fake before the change below."""

    _embed_raw = FakeNGramEmbedder._embed_raw


_PLAIN = _Plain()


def _as_the_stub(_self: FakeNGramEmbedder, text: str) -> list[float]:
    return vector(text, _PLAIN)


def apply() -> None:
    FakeNGramEmbedder._embed_raw = _as_the_stub  # type: ignore[method-assign]


if __name__ in ("__main__", "__mp_main__"):
    apply()
if __name__ == "__main__":
    sys.exit(web_server.main())
