"""The capability words each native kind is proven to keep by a release, not by a report
of its own: CI runs the conformance harness over recorded client fixtures for each kind
(`tests/integration/native_conformance.py`), and a native source's card reads the words
proven there. A word a kind declares (`source_contract.NATIVE_WORDS`) without a CI proof
stays unproven, and the modes it would lift stay closed.

`person_listing` is per person, which an adapter replaying one credential cannot prove:
a kind's proof of it is the verdict of its committed live set (`NATIVE_PERSON_LISTING`),
never `NATIVE_PROVEN`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any, Final

from server.knowledge.domain.source_contract import NATIVE_WORDS, Word

# The words of each native kind its CI adapter proves on every run; a unit test keeps each
# a subset of the kind's declared words and each kind one with an adapter.
NATIVE_PROVEN: Final[Mapping[str, frozenset[Word]]] = MappingProxyType(
    {
        "gdrive": frozenset(
            {"listing", "list_changes", "revisions", "removal_evidence", "document_permissions"}
        ),
        # Its partial word, `subscriptions`, has no criterion: it stays unproven.
        "github": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "revisions",
                "service_auth",
                "live_ops",
            }
        ),
        "linear": frozenset({"listing", "revisions", "removal_evidence"}),
        "notion": frozenset({"listing", "list_changes", "revisions", "removal_evidence"}),
        "recording": frozenset({"document_permissions"}),
        "repository": frozenset({"listing", "revisions", "complete_enumeration"}),
        "slack": frozenset({"listing", "removal_evidence"}),
    }
)


@dataclass(frozen=True, slots=True)
class NativePersonListing:
    """A native kind's `person_listing` verdict on its committed live set."""

    proven: bool
    reason: str  # '' when proven, else failed:<probe>:<rule>
    enumeration_complete: bool | None  # the verdict's when proven, else None


# The verdict of each kind's committed live set
# (`source_worker/tests/fixtures/person_listing/<kind>/live/verdict.json`), which the
# worker's replay test proves on every CI run; `tests/unit/test_native_person_listing.py`
# holds this mapping, the kind's declared words, its capability cell and its docs row equal
# to those files. A kind with no live set has no entry and proves nothing.
NATIVE_PERSON_LISTING: Final[Mapping[str, NativePersonListing]] = MappingProxyType({})


def native_digest(kind: str) -> str:
    """The spec digest of a native kind in this release: the SHA-256 of its declared and
    proven words and of its person listing verdict when it has one, so a release that
    changes any of them is another spec."""
    spec: dict[str, Any] = {
        "kind": kind,
        "declared": sorted(NATIVE_WORDS.get(kind, frozenset())),
        "proven": sorted(NATIVE_PROVEN.get(kind, frozenset())),
    }
    if (listing := NATIVE_PERSON_LISTING.get(kind)) is not None:
        spec["person_listing"] = asdict(listing)
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()
