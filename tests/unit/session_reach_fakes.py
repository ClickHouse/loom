"""Session reach stand-ins for tests that are not about reach."""

from __future__ import annotations

from server.knowledge.domain.session_reach import NamespaceReach, Reach


def everyone(*namespaces: str) -> Reach:
    """A reach that reads every session in `namespaces`."""
    return Reach(
        me="",
        mine=(),
        by_ns={
            ns: NamespaceReach(
                ns, everyone=True, own=True, recording=False, not_before_s=0, owner_email=""
            )
            for ns in namespaces
        },
    )


async def every_session(_org: str, namespaces: list[str]) -> Reach:
    """`session_reach` that reads every session in each namespace asked for."""
    return everyone(*namespaces)


async def no_directory_rows(*_a: object, **_kw: object) -> list[dict]:
    """`session_reach_rows` for a test with no namespace directory."""
    return []
