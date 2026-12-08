"""The reader of the required regression suites that every memory write's commit asks
(`server/memory/store/suite_gate.py`), handed in by the composition root."""

from __future__ import annotations

from collections.abc import Sequence

from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient
from server.identity.app.request_scope import request_narrowed
from server.knowledge.app import suite_checks
from server.memory.domain.suite_gate import Check, SuiteAnswer


async def read_required(
    org: str, namespace: str, pairs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> SuiteAnswer:
    """What the required suites of `(org, namespace)` say about each `(memory_key,
    content hash)` of `pairs`, read through `ch` (the process's client when None): every
    pair is answered, and a pair a required suite covers carries its checks. Both
    statements are sequentially consistent, so a requirement or a result set another
    replica just stored is seen. Nothing is cached: a process that remembered "no
    required suite here" would write unchecked after another replica served the
    publish."""
    with sequential_reads():
        read = await suite_checks.for_keys(org, namespace, pairs, required_only=True, ch=ch)
    return SuiteAnswer(
        answered=frozenset((org, namespace, key, sha) for key, sha in pairs),
        checks={
            (org, namespace, key, sha): Check(
                suite=c.suite,
                revision=c.revision,
                state=c.state,
                passed=c.passed,
                failed=c.failed,
                unavailable=c.unavailable,
            )
            for (key, sha), c in read.items()
        },
        narrowed=request_narrowed(),
    )
