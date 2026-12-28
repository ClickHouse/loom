"""`_call_graph.callers_of` reads the calls `paths_to` follows, backwards from the targets.

A defect this fails on: a start one of them finds reaching a target and the other not, or
a shortest chain of calls of another length, for a start that calls a target itself, one
that reaches it through a method of a class, and one that reaches none.
"""

from __future__ import annotations

import inspect

from tests.unit._call_graph import Function, callers_of, paths_to


def test_callers_of_finds_what_paths_to_finds_from_fixed_starts() -> None:
    """Fails when the two disagree on which of the starts reach the purges' checks for an
    unfinished mutation, or on the length of a shortest chain to one."""
    from server.knowledge.app import revocation_purge
    from server.knowledge.store import document_purge, retired_purge
    from server.knowledge.workers import chunk_vector_clear
    from server.knowledge.workers import document_purge as document_purge_worker
    from server.knowledge.workers import retired_purge as retired_purge_worker

    targets: list[Function] = [
        document_purge.unfinished_mutations,
        retired_purge.unfinished_mutations,
    ]
    starts: list[Function] = [
        document_purge_worker.run_pass,
        retired_purge_worker.run_pass,
        revocation_purge.run_leg,
        chunk_vector_clear.run_pass,
    ]
    forwards = {inspect.unwrap(s): len(chain) for s, chain in paths_to(starts, targets).items()}
    found = callers_of(targets)
    backwards = {
        inspect.unwrap(s): len(found[inspect.unwrap(s)])
        for s in starts
        if inspect.unwrap(s) in found
    }
    assert backwards == forwards
    assert inspect.unwrap(revocation_purge.run_leg) in forwards
    assert inspect.unwrap(chunk_vector_clear.run_pass) not in forwards
