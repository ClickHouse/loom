"""Generate tests/fixtures/invisible_chars.json, the code-point ranges of the characters
that render as nothing (`server/core/invisible_chars.py`), for the ports of that rule
outside the server to test against.

    python scripts/codegen/invisible_chars.py          # rewrite the fixture
    python scripts/codegen/invisible_chars.py --check  # exit 1 when it is stale
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.codegen.common import GeneratedFile, generator_main  # noqa: E402
from server.core.invisible_chars import export_ranges  # noqa: E402

COMMAND = "python scripts/codegen/invisible_chars.py"


def render() -> str:
    ranges = ",\n".join(
        "    " + json.dumps({"first": a, "last": b, "class": name})
        for a, b, name in export_ranges()
    )
    about = json.dumps(
        "Characters that render as nothing, from server/core/invisible_chars.py, generated "
        f"by {COMMAND}. Each is written as ⟨U+XXXX⟩ (at least four upper-case hex "
        "digits). Class vs_after_no_ideograph is hidden unless a CJK ideograph comes before "
        "it, and escaped either way.",
        ensure_ascii=False,
    )
    return f'{{\n  "about": {about},\n  "ranges": [\n{ranges}\n  ]\n}}\n'


TARGET = GeneratedFile(ROOT / "tests" / "fixtures" / "invisible_chars.json", COMMAND)


def main(argv: list[str] | None = None) -> int:
    return generator_main(__doc__, TARGET, render, argv)


if __name__ == "__main__":
    raise SystemExit(main())
