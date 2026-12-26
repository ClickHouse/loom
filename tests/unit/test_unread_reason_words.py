"""The dashboard words every reason the server records: the keys of
`UNREAD_REASON_WORDS` in frontend/src/lib/sourceUnread.ts are `source_unread.REASONS`, in
the same order, so the Not read section never shows a reason as a bare id. The wire
description of `UnreadItem.reason` names the same ids, in the same order."""

from __future__ import annotations

import re
from pathlib import Path

from server.knowledge.api.models_source_unread import UnreadItem
from server.knowledge.domain.source_unread import REASONS

SOURCE_UNREAD = Path(__file__).resolve().parents[2] / "frontend/src/lib/sourceUnread.ts"


def test_the_dashboard_words_the_servers_reasons_in_order() -> None:
    m = re.search(
        r"export const UNREAD_REASON_WORDS = \{(.*?)\} as const;", SOURCE_UNREAD.read_text(), re.S
    )
    assert m, "UNREAD_REASON_WORDS not found in frontend/src/lib/sourceUnread.ts"
    assert tuple(re.findall(r"^\s*(\w+):", m.group(1), re.M)) == REASONS


def test_the_wire_names_the_servers_reasons_in_order() -> None:
    described = UnreadItem.model_fields["reason"].description or ""
    assert tuple(re.findall(r"`(\w+)`", described)) == REASONS
