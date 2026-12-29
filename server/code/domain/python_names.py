"""Python import spellings of retained parser scope segments."""

from __future__ import annotations

from collections.abc import Sequence

from server.code.domain.extract.name_scope import TOP_LEVEL_SCOPE, root_python_path


def root_qualified_name(scoped: str) -> str:
    """The possible Python root identity of a normalized module::member spelling."""
    module, sep, member = scoped.partition("::")
    if not sep or not module or not member:
        return ""
    if any(not part or any(ch in part for ch in "./:\\") for part in scoped.split("::")):
        return ""
    return f"{TOP_LEVEL_SCOPE}{module}.py::{member}"


def import_forms(path: str, parts: Sequence[str]) -> tuple[str, ...]:
    if not path.endswith(".py") or len(parts) < 2:
        return ()
    if root := root_python_path(parts[0]):
        if root != path:
            return ()
        return (".".join([root.removesuffix(".py"), *parts[1:]]),)
    full = ".".join(parts)
    # Only the file's module scope is implicit. Constructors and directories named
    # __init__ keep their names.
    if path.endswith("/__init__.py") and parts[0].endswith(".__init__"):
        return full, ".".join([parts[0].removesuffix(".__init__"), *parts[1:]])
    return (full,)
