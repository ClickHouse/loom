"""Erasure statements of the label state (docs/architecture/labels.md): a shadow's label
sets (`loom.label_sets`, keyed by the shadow `<namespace>~derived`) and a target's removal
entries (`loom.label_removals`, keyed by the target).

A namespace's rows go with it: the namespace scope names each target's shadow too
(`saga_steps.erased_scope`), so a target's label sets go with it. So do its label settings
(`loom.namespace_label_settings`, no content), so a later owner of the name inherits none;
its incarnation (`loom.namespace_incarnations`) outlives it. A user's label sets are
those that hold the user's person entry (`user:<subject>`); a removal entry names a
namespace, never a person, so the user scope holds none. A person entry is plain
(`user:<subject>`) or in a bot's form (`user:<subject>/<bot>`), the form a bot's write made
for that one person carries. The user predicate is the census's too
(`server/erasure/store/census.py`), so the two never drift.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from server.core.repo_base import _CHClient
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ

LABEL_SETS: Final = "loom.label_sets"
LABEL_REMOVALS: Final = "loom.label_removals"
LABEL_SETTINGS: Final = "loom.namespace_label_settings"
# A label set that holds the user's person entry, plain or in a bot's form, in any case.
LABEL_SET_USER: Final = (
    "arrayExists(e -> lowerUTF8(e) = concat('user:', lowerUTF8({uid:String}))"
    " OR startsWith(lowerUTF8(e), concat('user:', lowerUTF8({uid:String}), '/')),"
    " input_namespaces)"
)


async def delete_label_state_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The namespaces' removal entries, then their label sets. The rows deleted."""
    n = 0
    for table in (LABEL_REMOVALS, LABEL_SETS):
        n += await delete_scoped(table, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)
    return n


async def delete_label_sets_by_user(org: str, user_id: str, *, ch: _CHClient | None = None) -> int:
    """The label sets that hold the user's person entry, in every shadow of the org. The
    rows deleted."""
    return await delete_scoped(
        LABEL_SETS, org=org, scope_where=LABEL_SET_USER, params={"uid": user_id}, ch=ch
    )


async def delete_label_settings_by_namespace(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The namespaces' label settings. The rows deleted."""
    if not namespaces:
        return 0
    return await delete_scoped(
        LABEL_SETTINGS, org=org, scope_where=NS_EQ, params={"ns": list(namespaces)}, ch=ch
    )
