"""Two changes that each add an operation regenerate an SDK op table against their own
base. Git merges the two files with no conflict, and the merge is the file the
generator writes for both operations."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import create_model

from scripts.codegen import sdk_rb_gen, sdk_ts_gen
from server.operations import registry
from server.operations.base import Operation
from server.settings.catalog import OP_BUDGETS_P99_MS


def _new_op(name: str, monkeypatch: pytest.MonkeyPatch) -> Operation:
    """An op the registry does not serve, with input and output models of its own."""
    monkeypatch.setitem(OP_BUDGETS_P99_MS, name, 500)
    stem = "".join(part.title() for part in name.replace(".", "_").split("_"))
    return replace(
        registry.OPERATIONS_BY_NAME["memory.get"],
        name=name,
        input_model=create_model(f"{stem}Input", org=(str, ...)),
        output_model=create_model(f"{stem}Output", ok=(bool, ...)),
    )


@pytest.mark.parametrize(
    "build", [sdk_rb_gen.build_ops, sdk_ts_gen.build], ids=["ruby", "typescript"]
)
def test_two_changes_that_each_add_an_op_merge_into_the_generated_table(
    build: Callable[[], str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the table writes a line that every new op rewrites, such as a count:
    # both changes rewrite it the same way, so git merges them cleanly into a stale line.
    first = _new_op("memory.merge_probe", monkeypatch)
    second = _new_op("task.merge_probe", monkeypatch)
    served = list(registry.ALL_OPERATIONS)

    def table(*added: Operation) -> str:
        monkeypatch.setattr(registry, "ALL_OPERATIONS", [*served, *added])
        return build()

    for name, text in (("base", table()), ("ours", table(first)), ("theirs", table(second))):
        (tmp_path / name).write_text(text, encoding="utf-8")
    merged = subprocess.run(
        ["git", "merge-file", "-p", "ours", "base", "theirs"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert merged.returncode == 0, merged.stderr
    assert merged.stdout == table(first, second)
