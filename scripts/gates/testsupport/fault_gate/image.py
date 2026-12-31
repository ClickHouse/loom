"""The hosted gate's image check: every module the gate and this package import, at the top
of a file or in a function, imported, so a module the image lacks fails the build, not a
run. deploy/fault-proxy/Dockerfile runs it:

    python -m scripts.gates.testsupport.fault_gate.image
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path


def imports() -> list[str]:
    """Import every module the gate and this package import; the modules imported."""
    here = Path(__file__).resolve().parent
    done = []
    for path in sorted([*here.glob("*.py"), here.parents[1] / "fault_gate.py"]):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                done += [importlib.import_module(a.name).__name__ for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                module = importlib.import_module(node.module)
                for a in node.names:
                    # A name that is not the module's attribute is a submodule of it.
                    if not hasattr(module, a.name):
                        importlib.import_module(f"{node.module}.{a.name}")
                done.append(node.module)
    return sorted(set(done))


if __name__ == "__main__":
    print(len(imports()), "modules")
