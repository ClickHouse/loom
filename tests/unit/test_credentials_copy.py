"""The credential inventory's words are one set: the generated op reference carries the line
on uses byte for byte, the feature page that line, the profile note and each kind's removal
sentence as a page writes them (`prose`: a placeholder's `<` is `&lt;` there), and the
dashboard's copy (`frontend/src/lib/credentialRemoval.ts`) the same sentence for every kind
as the server's `REMOVAL_BY_KIND`."""

from __future__ import annotations

import json
import re
from pathlib import Path

from scripts.codegen.common import prose
from server.core.sealed_columns import PROFILE_NOTE, REFERENCE_NOTE, REMOVAL_BY_KIND, USES_NOTE

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = ROOT / "docs" / "reference" / "operations" / "credentials.md"
FEATURE = ROOT / "docs" / "features" / "credentials.md"
DASHBOARD = ROOT / "frontend" / "src" / "lib" / "credentialRemoval.ts"


def dashboard_removals(text: str) -> dict[str, str]:
    """Kind → sentence of the dashboard's `REMOVAL_BY_KIND`, a shared constant resolved."""
    constants = dict(re.findall(r'^const (\w+) = (".*?");$', text, re.M))
    body = text[text.index("export const REMOVAL_BY_KIND") :]
    body = body[: body.index("\n};")]
    out: dict[str, str] = {}
    for kind, value in re.findall(r'^\s+(\w+):\s*\n?\s*("(?:[^"\\]|\\.)*"|\w+),', body, re.M):
        out[kind] = json.loads(constants.get(value, value))
    return out


def test_the_op_reference_carries_the_line_on_uses() -> None:
    assert USES_NOTE in REFERENCE.read_text(encoding="utf-8")


def test_the_feature_page_carries_each_removal_and_the_line_on_uses() -> None:
    page = " ".join(FEATURE.read_text(encoding="utf-8").split())
    assert prose(USES_NOTE) in page
    assert [k for k, sentence in REMOVAL_BY_KIND.items() if prose(sentence) not in page] == []
    assert " ".join(prose(PROFILE_NOTE).split()) in page


def test_the_dashboard_words_each_removal_as_the_server_does() -> None:
    text = DASHBOARD.read_text(encoding="utf-8")
    assert dashboard_removals(text) == dict(REMOVAL_BY_KIND)
    assert json.dumps(REFERENCE_NOTE) in text and json.dumps(PROFILE_NOTE) in text


def test_the_dashboard_parse_sees_a_changed_sentence() -> None:
    text = DASHBOARD.read_text(encoding="utf-8").replace("is retired", "is gone", 1)
    assert dashboard_removals(text) != dict(REMOVAL_BY_KIND)
