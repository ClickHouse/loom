"""The search hits a task briefing (`code.context_pack` with a `task`) is built around,
parked by a reply budget's cut of the briefing, so that every replay of the cut builds the
briefing again from them, with no search.

A briefing's leads start at one `code.search` for the task, which may expand the query or
pick among its hits with a model. A cut of the briefing continues by replaying the call
from a position (`ReplyResume`), and a replay that searched again would pay for, and could
rank, other hits. So the cut parks the hits the call's search found (`pinner`, which the
transport's `reply_budget.PINNERS` names) as a page of their own in `loom.context_blobs`,
and every replay sends its handle in `page`. A replay reads each hit again by its key, a
chunk by its path and id under the embedding model the search read and a symbol by its id
at its path, and the briefing is built from the hits the index still holds, as parked,
line spans included, with no search, rerank or model call (`read_hits`). A chunk's id
names its path, scope and text and a symbol's its name and signature, so a chunk whose own
text or scope changed, a symbol renamed or re-signed, and either one gone from its path
are left out, while a chunk whose file changed elsewhere and a symbol whose body was
rewritten are kept; a briefing that differs from the first page's says `set_changed`. A
search that found nothing parks an empty list, whose replay serves the repository map
again.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from server.code.store.index import CodeRepo
from server.core.ch import get_client
from server.memory.app import search_pages

if TYPE_CHECKING:
    from pydantic import BaseModel

    from server.auth.jwt import AuthInfo

OP: Final = "code.context_pack"
# The version of a briefing's parked hits: one no other page is stored as and no search
# page reader reads, so a handle sent to a search answers as an unknown page.
PAGE_VERSION: Final = 5
# The hit fields a briefing reads (`task_pack.build_task_pack`) and a page keeps: the key
# a replay reads the hit again by, and where it is.
KEPT: Final = ("unit_id", "path", "start_line", "end_line", "symbol", "kind")


class Searched(NamedTuple):
    """The hits a call's search for its task found, in rank order, each as a dict of the
    unit served, and the org and code namespace it searched, where a cut parks them."""

    org: str
    namespace: str
    hits: list[dict[str, Any]]


async def park_hits(searched: Searched, input: BaseModel) -> str:
    """Park `searched`'s hits, the fields a briefing reads of each, under the identity of
    `input`, the call answered, in the namespace it searched (`search_pages.page_owner`),
    with the embedding model the search read the chunks under; the handle of the page. A
    page that cannot be stored raises."""
    from server.code.app.search.handler import _embedding_model_name

    content = json.dumps(
        {
            "v": PAGE_VERSION,
            "op": OP,
            "model": _embedding_model_name(),
            "hits": [{key: hit.get(key) for key in KEPT} for hit in searched.hits],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    owner = search_pages.page_owner(input)
    # The code namespace the replay reads the page from, which a call names apart from
    # its own memory namespace.
    owner["org"], owner["namespace"] = searched.org, searched.namespace
    key = await search_pages.store_page(
        get_client(), **owner, content=content, summary=f"{OP} reply budget cut"
    )
    return search_pages.make_handle(key, 0)


async def read_hits(repo: CodeRepo, org: str, ns: str, handle: str) -> list[dict[str, Any]] | None:
    """The hits the page `handle` parked that the index of `ns` still holds, in parked
    order and as parked; None when the handle is unknown, not yet stored or expired, or
    names no page of a briefing's."""
    found = await search_pages.read_page(get_client(), org, ns, handle, version=PAGE_VERSION, op=OP)
    if found is None:
        return None
    page = found[2]
    hits = [hit for hit in page.get("hits") or [] if isinstance(hit, dict)]
    held = await _held(repo, org, ns, str(page.get("model") or ""), hits)
    return [hit for hit in hits if (str(hit.get("path")), str(hit.get("unit_id"))) in held]


async def _held(
    repo: CodeRepo, org: str, ns: str, model: str, hits: Sequence[Mapping[str, Any]]
) -> set[tuple[str, str]]:
    """The (path, unit id) of each of `hits` the index holds now: a chunk under `model`,
    whose id names its path, scope and text, and a symbol defined at that path, whose id
    names its name and signature."""
    chunks = [(str(h["path"]), str(h["unit_id"])) for h in hits if h.get("kind") != "symbol"]
    symbols = [str(h["unit_id"]) for h in hits if h.get("kind") == "symbol"]
    chunk_rows, symbol_rows = await asyncio.gather(
        repo.chunks_by_keys(org, ns, model, chunks),
        repo.symbol_spans_by_ids(org, ns, symbols, collapse=False),
    )
    return {(str(r["path"]), str(r["chunk_id"])) for r in chunk_rows} | {
        (str(r["path"]), str(r["symbol_id"])) for r in symbol_rows
    }


def pinner(
    result: Any, auth: AuthInfo | None, input: BaseModel
) -> Callable[[], Awaitable[Mapping[str, Any]]]:
    """The transport's pin factory for `code.context_pack` (`reply_budget.PINNERS`), over
    the handler's answer, the caller and the input the handler ran on. Its pin parks the
    hits of the search the call ran for its task (the answer's `_searched`) and names
    their page in `page`; for an answer whose call ran no search (a PR's pack, the map of
    a call with no task, a page, which already sends its `page`) it names nothing, since
    its replay searches nothing."""

    async def pin() -> Mapping[str, Any]:
        searched = getattr(result, "_searched", None)
        if not isinstance(searched, Searched):
            return {}
        return {"page": await park_hits(searched, input)}

    return pin


__all__ = ["KEPT", "OP", "PAGE_VERSION", "Searched", "park_hits", "pinner", "read_hits"]
