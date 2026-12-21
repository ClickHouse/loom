"""The drift lane (`--drift`): does a ref's state follow the code it points at?

Each case of `fixture/drift.jsonl` registers an entry of its own on the drift namespace,
whose one ref is checked at the head the index holds then, so an earlier case's edit to
the same file never colours it. Its edit is committed to the fixture repository, the
head indexed, and the state read once the refs worker has checked that head. A confirm
case runs its steps on one entry: `namespace.confirm_ontology` with the commit of each
stale ref, then the next edit, each step scored as a case of its own. The server needs
LOOM_BACKGROUND_WORKERS on (and LOOM_ONTOLOGY_CODE_REFS_INTERVAL_SECONDS low, so a pass
follows each commit soon).
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bench.vocabulary_delivery.arms import PlannedStep, planned_steps
from bench.vocabulary_delivery.live import Loom, backfill, git, wait_checked
from bench.vocabulary_delivery.scoring import DriftStep


def apply_edit(repo: Path, edit: Mapping[str, Any]) -> None:
    """One edit of the fixture's shapes: a text replaced once, a file moved, a file
    deleted."""
    if "rename" in edit:
        src, dst = edit["rename"]
        (repo / dst).parent.mkdir(parents=True, exist_ok=True)
        git(repo, "mv", src, dst)
    elif "delete" in edit:
        git(repo, "rm", "-q", edit["delete"])
    else:
        path = repo / edit["path"]
        text = path.read_text(encoding="utf-8")
        if text.count(edit["find"]) != 1:
            raise SystemExit(f"{edit['path']}: {edit['find']!r} is not there exactly once")
        path.write_text(text.replace(edit["find"], edit["replace"]), encoding="utf-8")


def entry_name(case: str) -> str:
    """The drift namespace's entry of a case: its id before any step number."""
    return case.split("#")[0]


def ref_of(loom: Loom, namespace: str, name: str) -> dict[str, Any]:
    """The entry's one ref as `namespace.list_ontology` serves it."""
    answer = loom.post(
        "namespace.list_ontology",
        {"org": loom.org, "namespace": namespace, "kind": "entity_type", "names": [name]},
    )
    for entry in answer.get("entries", []):
        if entry.get("name") == name and entry.get("refs"):
            ref: dict[str, Any] = entry["refs"][0]
            return ref
    return {}


def members_missing(ref: Mapping[str, Any], names: Sequence[str]) -> tuple[str, ...]:
    """The names of `names` not in the members the stale ref lists at its confirmed
    commit."""
    before = "\n".join(str(m) for m in ref.get("members_before") or [])
    return tuple(n for n in names if n not in before)


def run(
    loom: Loom,
    cases: Sequence[Mapping[str, Any]],
    repo: Path,
    *,
    namespace: str,
    repo_name: str,
    code_namespace: str,
    index: Callable[[], None] | None = None,
) -> list[DriftStep]:
    """Every case's steps, each read after the worker's pass over its commit. A step that
    fails, a wait that times out included, is recorded with its error; a fixture edit
    that does not apply (SystemExit) ends the lane."""
    index = index or (lambda: backfill(loom.org, code_namespace))
    out = []
    registered = ""
    for step in planned_steps(cases):
        name = entry_name(step.case)
        try:
            # A case's entry is registered at its first step, whatever that step's number.
            if name != registered:
                registered = name
                register(loom, namespace, name, f"{repo_name}:{step.ref}")
                settled(loom, namespace, name)
            if step.confirm_before:
                confirm(loom, namespace, name)
            out.append(_step(loom, step, repo, namespace, code_namespace, index))
            print(f"drift {step.case}: {out[-1].state} ({step.expect} expected)", file=sys.stderr)
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001 — a step that fails is counted, not fatal
            out.append(DriftStep(step.case, step.lane, step.expect, "", error=str(e)))
    return out


def register(loom: Loom, namespace: str, name: str, ref: str) -> None:
    loom.register(
        {
            "org": loom.org,
            "namespace": namespace,
            "kind": "entity_type",
            "name": name,
            "description": f"The drift case {name}.",
            "code_refs": [ref],
        }
    )


def settled(loom: Loom, namespace: str, name: str, *, timeout_s: float = 60) -> None:
    """Wait until the entry's ref is checked: an edit made while it is pending would
    become its baseline."""
    deadline = time.monotonic() + timeout_s
    while ref_of(loom, namespace, name).get("state", "pending") == "pending":
        if time.monotonic() > deadline:
            raise TimeoutError(f"{name}: its ref stayed pending for {timeout_s:.0f} s")
        time.sleep(1)


def confirm(loom: Loom, namespace: str, name: str) -> None:
    """Confirm the entry at the commits its stale ref shows."""
    ref = ref_of(loom, namespace, name)
    loom.post(
        "namespace.confirm_ontology",
        {
            "org": loom.org,
            "namespace": namespace,
            "kind": "entity_type",
            "name": name,
            "seen_commits": [ref["commit"]] if ref.get("commit") else [],
            "note": "still matches the code",
        },
    )


def _step(
    loom: Loom,
    step: PlannedStep,
    repo: Path,
    namespace: str,
    code_namespace: str,
    index: Callable[[], None],
) -> DriftStep:
    apply_edit(repo, step.edit)
    git(repo, "commit", "-q", "-am", f"drift {step.case}")
    head = git(repo, "rev-parse", "HEAD")
    index()
    wait_checked(loom, code_namespace, head)
    ref = ref_of(loom, namespace, entry_name(step.case))
    return DriftStep(
        case=step.case,
        lane=step.lane,
        expect=step.expect,
        state=str(ref.get("state", "")),
        members_missing=members_missing(ref, step.members_before),
        listed=tuple(str(m) for m in ref.get("members_before") or ()),
        after_confirm=step.after_confirm,
    )
