"""Primary key pruning in a ClickHouse EXPLAIN indexes plan."""

import re

Kept = tuple[int, int]


def primary_keys(plan: str) -> list[tuple[list[str], str, Kept, Kept]]:
    """The columns, condition, parts and granules of each primary key analysis."""
    out = []
    # PrimaryKeyExpand and later skip indexes report parts and granules of their own.
    for analysis in re.split(r"(?m)^[ │├└─]*PrimaryKey *$", plan)[1:]:
        lines = [line.strip(" │├└─") for line in analysis.splitlines()]
        at = lines.index("Keys:")
        condition = next(i for i in range(at, len(lines)) if lines[i].startswith("Condition:"))
        rest = "\n".join(lines[condition + 1 : condition + 3])
        parts = re.search(r"Parts: (\d+)/(\d+)", rest)
        granules = re.search(r"Granules: (\d+)/(\d+)", rest)
        assert parts is not None and granules is not None, plan
        out.append(
            (
                lines[at + 1 : condition],
                lines[condition].removeprefix("Condition: "),
                (int(parts.group(1)), int(parts.group(2))),
                (int(granules.group(1)), int(granules.group(2))),
            )
        )
    return out
