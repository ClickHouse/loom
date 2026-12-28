"""Erasure statements of the document-source registry's older versions
(`loom.knowledge_sources`, a ReplacingMergeTree(version)). A user erasure writes `<erased>`
in place of the user as a binding's accountable person in a new version of each row that
names them (`knowledge.app.sources.forget_accountable`); every version below a row's live
one keeps its bytes until a merge drops it, and no merge is promised. This deletes those
that name the user, the ClickHouse rows the first boot copied under the Postgres authority
included."""

from __future__ import annotations

from collections.abc import Collection

from server.core.ch import decision_reads, own_write_reads
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.knowledge.domain import audience_admission
from server.knowledge.domain.audience_admission import AUDIENCE_ADMISSION
from server.knowledge.domain.sources import json_object

TABLE = "loom.knowledge_sources"
# A version of a row that holds an audience admission, below the row's live version.
_REPLACED = (
    f"JSONHas(options_json, '{AUDIENCE_ADMISSION}') AND (namespace, name, version) NOT IN "
    f"(SELECT namespace, name, max(version) FROM {TABLE} WHERE org = {{org:String}} "
    "GROUP BY namespace, name)"
)
_VERSIONS = "(namespace, name, version) IN {versions:Array(Tuple(String, String, UInt64))}"


def _names_user(options_json: str, spellings: Collection[str]) -> bool:
    """Whether a version's audience admission names one of the lower-cased `spellings` as
    an accountable person, or does not read (a newer build's, or a corrupt one), so may:
    no read serves a version below the live one, so deleting it changes no answer."""
    enrolments = audience_admission.parse(json_object(options_json).get(AUDIENCE_ADMISSION))
    return enrolments is None or audience_admission.names_accountable(enrolments, spellings)


async def delete_replaced_accountable(
    org: str, spellings: Collection[str], *, ch: _CHClient | None = None
) -> int:
    """Delete each version of the org's registry rows below the row's live version whose
    audience admission names one of the user's lower-cased `spellings` as an accountable
    person, read after the step's rewrite of the live versions. Every version, keyed by
    (namespace, name, version), so a re-run binds the same values and finds its own
    pending mutation. How many were deleted."""
    client = ch or _default_client()
    with own_write_reads(), decision_reads():
        rows = await client.query_all(
            f"SELECT namespace, name, version, options_json FROM {TABLE} "
            f"WHERE org = {{org:String}} AND {_REPLACED}",
            params={"org": org},
        )
    named = sorted(
        (str(r["namespace"]), str(r["name"]), int(r["version"]))
        for r in rows
        if _names_user(str(r["options_json"]), spellings)
    )
    deleted = 0
    for part in chunks(named):
        deleted += await delete_scoped(
            TABLE, org=org, scope_where=_VERSIONS, params={"versions": part}, ch=client
        )
    return deleted
