"""Every server model is built once the operation registry is imported.

A model that names a class defined below it keeps that field unresolved until its first
validation. A reader of `model_fields` before then (an SDK generator, a census walk)
finds neither the field's type nor its tags, so what it writes depends on what the
process ran first.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Run in an interpreter of its own: in this one an earlier test may have built a model
# by validating it.
_UNBUILT = """
from pydantic import BaseModel

import server.operations.registry


def subclasses(base):
    for sub in base.__subclasses__():
        yield sub
        yield from subclasses(sub)


for name in sorted(
    f"{model.__module__}:{model.__qualname__}"
    for model in set(subclasses(BaseModel))
    if model.__module__.startswith("server.") and not model.__pydantic_complete__
):
    print(name)
"""


def test_no_server_model_waits_for_its_first_call_to_be_built() -> None:
    done = subprocess.run(
        [sys.executable, "-c", _UNBUILT],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split() == [], (
        "these models name a class defined below them; define the class first, or call "
        "`<Model>.model_rebuild()` below it"
    )
