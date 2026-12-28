"""The dashboard names a document's writer as the server's notes name it: `writerLabel` in
frontend/src/lib/guardedWrite.ts keeps the owners of source fields and the person, agent and
worker forms of `server.knowledge.domain.mark_notes.actor_label`, which it copies. A
decision version's writer reads "Mined by Loom" for the extractor's actors, which
`MINED_ACTORS` in frontend/src/lib/decisionWords.ts copies."""

from __future__ import annotations

import re
from pathlib import Path

from server.knowledge.domain.mark_notes import TEMPLATES
from server.knowledge.domain.sources import SOURCE_METADATA_OWNERS
from server.memory.domain.lineage import EXTRACTOR_ACTORS

FRONTEND = Path(__file__).resolve().parents[2] / "frontend/src/lib"
GUARDED_WRITE = FRONTEND / "guardedWrite.ts"
DECISION_WORDS = FRONTEND / "decisionWords.ts"


def _match(pattern: str, what: str) -> str:
    m = re.search(pattern, GUARDED_WRITE.read_text(), re.S)
    assert m, f"{what} not found in frontend/src/lib/guardedWrite.ts"
    return m.group(1)


def test_the_source_owners_are_the_servers() -> None:
    owners = _match(r"const SOURCE_OWNERS = new Map\(\[(.*?)\]\);", "SOURCE_OWNERS")
    assert dict(re.findall(r'\["([^"]+)", "([^"]+)"\]', owners)) == SOURCE_METADATA_OWNERS


def test_the_writer_forms_are_the_servers() -> None:
    body = _match(r"function writerLabel\(.*?\{\n(.*?)\n\}", "writerLabel")
    forms = {re.sub(r"\$\{[^}]*\}", "{name}", t) for t in re.findall(r"`([^`]*)`", body)}
    assert forms == {TEMPLATES[f"actor.{kind}"] for kind in ("person", "agent", "worker")}


def test_the_mined_actors_are_the_extractors() -> None:
    m = re.search(
        r"const MINED_ACTORS[^=]*= new Set\(\[(.*?)\]\);", DECISION_WORDS.read_text(), re.S
    )
    assert m, "MINED_ACTORS not found in frontend/src/lib/decisionWords.ts"
    assert set(re.findall(r'"([^"]*)"', m.group(1))) == EXTRACTOR_ACTORS
