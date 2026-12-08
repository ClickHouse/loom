"""Which names of a path list survive: the ones that are UTF-8.

An index document's path is a `string`, so no tier holds a row under a name that is
not UTF-8. Every reader of a path list in the harness takes its names through here:
`scip_to_delta.py` for the lists it is handed, and `lib.sh` `git_paths` (this file run
as a filter) for every list a harness script builds from git, before a shell step or
a Python step reads it as text.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Iterator


def utf8_names(lines: Iterable[bytes]) -> Iterator[str]:
    """The lines that decode as UTF-8; each one that does not is named once on stderr."""
    for raw in lines:
        try:
            yield raw.decode("utf-8")
        except UnicodeDecodeError:
            print(
                f"scip_to_delta: warning: skipping a path that is not UTF-8: {raw!r}",
                file=sys.stderr,
            )


def main() -> int:
    """stdin to stdout, one name per line, without the lines that are not UTF-8."""
    lines = (raw.rstrip(b"\n") for raw in sys.stdin.buffer)
    for name in utf8_names(lines):
        sys.stdout.buffer.write(name.encode("utf-8") + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
