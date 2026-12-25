"""Erasure statements of the label state (docs/architecture/labels.md): a shadow's label
sets (`loom.label_sets`, keyed by the shadow `<namespace>~derived`), a target's removal
entries (`loom.label_removals`, keyed by the target) and the items of per-item labels
(`loom.label_item_sets`, keyed by the item's mirror).

A namespace's rows go with it: the namespace scope names each target's shadow too
(`saga_steps.erased_scope`), so a target's label sets go with it, and a mirror's items go
with the mirror, so every label set that carried one loads short and reads for nobody. So
do its label settings (`loom.namespace_label_settings`, no content), so a later owner of
the name inherits none; its incarnation (`loom.namespace_incarnations`) outlives it. A
user's label sets are those that hold the user's person entry (`user:<subject>`); a
removal entry names a namespace, never a person, and an item set names items, so the user
scope holds neither. A person entry is plain (`user:<subject>`), in a bot's form
(`user:<subject>/<bot>`), the form a bot's write made for that one person carries, or kept
(`user:<subject>#kept`). The user predicate is the census's too
(`server/erasure/store/census.py`), so the two never drift.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from server.core.repo_base import _CHClient
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import MIRROR_NS_EQ, NS_EQ

LABEL_SETS: Final = "loom.label_sets"
LABEL_REMOVALS: Final = "loom.label_removals"
LABEL_ITEM_SETS: Final = "loom.label_item_sets"
LABEL_SETTINGS: Final = "loom.namespace_label_settings"
# A label set that holds the user's person entry, plain, kept or in a bot's form, in any
# case.
LABEL_SET_USER: Final = (
    "arrayExists(e -> lowerUTF8(e) IN (concat('user:', lowerUTF8({uid:String})),"
    " concat('user:', lowerUTF8({uid:String}), '#kept'))"
    " OR startsWith(lowerUTF8(e), concat('user:', lowerUTF8({uid:String}), '/')),"
    " input_namespaces)"
)


async def delete_label_state_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The namespaces' removal entries, their label sets, then the items of their
    mirrors. The rows deleted."""
    n = 0
    for table, where in (
        (LABEL_REMOVALS, NS_EQ),
        (LABEL_SETS, NS_EQ),
        (LABEL_ITEM_SETS, MIRROR_NS_EQ),
    ):
        n += await delete_scoped(table, org=org, scope_where=where, params={"ns": namespace}, ch=ch)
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
