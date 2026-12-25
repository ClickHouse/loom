"""The preview record's key read (`speaker_items.preview_keys`), run as real SQL on
clickhouse-local: the keys a record holds as a kind in any namespace, and with states
left out, none recorded in one of them.

A defect these fail on: a key of another kind or another record answered, or a key
recorded in a state left out answered."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.erasure.store import speaker_items
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
PREVIEW = "6b0b2f4e-8a51-4f0e-9c3d-2e7a1b5c9d40"
OTHER = "0d4e9a77-35c2-4b1f-8e60-7f2c1a9b3e58"


def _row(preview: str, kind: str, ns: str, key: str, state: str) -> str:
    value = speaker_items.dumps({"kind": "document", "state": state})
    return f"('{ORG}', '{preview}', '{kind}', '{ns}', '{key}', '{value}', now(), 1)"


async def test_the_keys_a_record_holds_leave_out_the_states_asked(tmp_path: Path) -> None:
    derived = speaker_items.PREVIEW_DERIVED
    ch = KeptCH(
        tmp_path,
        ddl("speaker_erasure_items"),
        "INSERT INTO loom.speaker_erasure_items"
        " (org, erasure_id, kind, namespace, key, value, requested_at, version) VALUES "
        + ", ".join(
            [
                _row(PREVIEW, derived, "eng", "kept", "kept"),
                _row(PREVIEW, derived, "eng", "copies", "mirrored"),
                _row(PREVIEW, derived, "eng", "hidden", "per_item"),
                _row(PREVIEW, derived, "ops", "listed", "listed"),
                _row(PREVIEW, speaker_items.PREVIEW_DOC, "eng", "item", "listed"),
                _row(OTHER, derived, "eng", "elsewhere", "kept"),
            ]
        ),
    )
    keys = ["kept", "copies", "hidden", "listed", "item", "elsewhere", "absent"]
    found = await speaker_items.preview_keys(ORG, PREVIEW, derived, keys, ch=ch)  # type: ignore[arg-type]
    assert found == {"kept", "copies", "hidden", "listed"}
    left = await speaker_items.preview_keys(
        ORG,
        PREVIEW,
        derived,
        keys,
        except_states=("per_item", "mirrored"),
        ch=ch,  # type: ignore[arg-type]
    )
    assert left == {"kept", "listed"}
    one = await speaker_items.preview_keys(
        ORG,
        PREVIEW,
        derived,
        keys,
        except_states=("mirrored",),
        ch=ch,  # type: ignore[arg-type]
    )
    assert one == {"kept", "hidden", "listed"}
