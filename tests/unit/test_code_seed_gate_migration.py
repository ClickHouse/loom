"""The copy of a build from a base waits for the fleet to carry the publication gate.

The copy lands in the live tables, so it runs only while every live replica reports
`SEED_GATE_MIGRATION` or later (`seed._barred`). This test fails when the constant differs
from the file that raises the schema version past the first build that refuses a read of a
namespace being seeded, so a renumbered file cannot open the gate early.
"""

from __future__ import annotations

from server.code.app.index.seed import SEED_GATE_MIGRATION
from server.core.paths import MIGRATIONS_DIR


def test_the_gate_names_the_migration_that_marks_the_refusal() -> None:
    marked = [p.name for p in MIGRATIONS_DIR.glob("*_code_seed_publication_gate.sql")]
    assert marked == [f"{SEED_GATE_MIGRATION:03d}_code_seed_publication_gate.sql"]


def test_the_migration_holds_no_statement() -> None:
    file = MIGRATIONS_DIR / f"{SEED_GATE_MIGRATION:03d}_code_seed_publication_gate.sql"
    body = [
        line
        for line in file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("--")
    ]
    assert body == []
