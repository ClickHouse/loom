"""Loom as DSPy retrievers.

``LoomKnowledgeRetriever`` searches the documents in a Loom namespace
(``knowledge.search``), ``LoomMemoryRetriever`` its memories (``memory.search``)
and ``LoomCodeRetriever`` the indexed source (``code.search``). Each is a plain
callable, the shape of DSPy's own ``dspy.retrievers.Embeddings``: a program calls
it in ``forward`` and gets a ``dspy.Prediction`` whose ``passages`` are the texts,
with ``sources``, ``scores`` and ``metadata`` alongside so the program can cite
what it used. ``as_tool()`` hands the same search to ``dspy.ReAct``.
``LoomSaveLesson`` saves one lesson with ``memory.set``, also as a tool. Every
search is a read the client makes on its own (``Agent.automatic_read``), also
through the tool, and sends the client's ``automatic_per_item``
(``loom.per_item``); a knowledge or code search that left out per-item documents
the caller may read warns once per process (``loom.LoomPerItemWarning``).

Usage::

    import dspy
    from loom import SyncAgent
    from loom.integrations.dspy import LoomKnowledgeRetriever

    with SyncAgent(org="acme", namespace="support") as agent:
        search = LoomKnowledgeRetriever(agent, k=3)
        found = search("refund policy for annual plans")
        found.passages, found.sources

        react = dspy.ReAct("question -> answer", tools=[search.as_tool()])

Call it with a ``SyncAgent``; ``await retriever.acall(query)`` takes an ``Agent``
or a ``SyncAgent``. Identity and isolation come from the agent: the retriever
reads only what its token may read. Install with
``pip install 'clickhouse-loom[dspy]'``.
"""

from __future__ import annotations

import asyncio
import hashlib
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager
from typing import Any, ClassVar, Literal

try:
    import dspy
except ImportError as e:  # the framework is an optional extra
    raise ImportError(
        "loom.integrations.dspy needs dspy: pip install 'clickhouse-loom[dspy]'"
    ) from e

from loom.code import search_body as code_search_body
from loom.integrations._outside import awrite_from_outside, write_from_outside
from loom.integrations._session_protection import _CallbackProtection
from loom.integrations._stale_signal import stale_signal
from loom.knowledge import search_body, search_hits
from loom.memory import recall_body, search_result
from loom.per_item import warn_left_out
from loom.session_protection import automatic_roots
from loom.sync import SyncAgent


def _check_k(k: object) -> int:
    if type(k) is not int or k < 1:
        raise ValueError("k must be a positive int")
    return k


class _LoomRetriever(ABC):
    op: ClassVar[str]  # the search the retriever posts
    tool_name: ClassVar[str]
    tool_desc: ClassVar[str]

    def __init__(self, agent: Any, *, k: int, search_tags: list[str] | None) -> None:
        self.agent = agent
        self.k = _check_k(k)
        self.search_tags = list(search_tags) if search_tags else None
        self._protection = _CallbackProtection(self._bound())

    def _bound(self) -> Any:
        return getattr(getattr(self.agent, "transport", None), "session_protection", None)

    def _callback_scope(self) -> AbstractContextManager[None]:
        if automatic_roots():
            return self._protection.automatic(self._bound())
        return self._protection.observing(self._bound())

    @abstractmethod
    def _body(self, query: str, k: int) -> dict[str, Any]: ...

    def _identity(self) -> dict[str, Any]:
        """The identity the search is sent under, beside the agent's own."""
        return {}

    @abstractmethod
    def _rows(
        self, sent: dict[str, Any], answer: dict[str, Any], k: int
    ) -> list[tuple[str, str, float, dict[str, Any]]]:
        """(passage, source, score, metadata) per hit of the answer to `sent`, best first."""

    def _prediction(self, sent: dict[str, Any], answer: dict[str, Any], k: int) -> dspy.Prediction:
        rows = self._rows(sent, answer, k)
        return dspy.Prediction(
            passages=[row[0] for row in rows],
            sources=[row[1] for row in rows],
            scores=[row[2] for row in rows],
            metadata=[row[3] for row in rows],
        )

    def _sync_search(self, query: str, k: int) -> dspy.Prediction:
        body = self._body(query, k)
        answer = self.agent.automatic_read(self.op, body, **self._identity())
        return self._prediction(body, answer, k)

    def __call__(self, query: str, k: int | None = None) -> dspy.Prediction:
        """Search Loom; ``k`` overrides the retriever's own for this call."""
        return self.forward(query, k)

    def forward(self, query: str, k: int | None = None) -> dspy.Prediction:
        if not isinstance(self.agent, SyncAgent):
            raise TypeError(
                f"{type(self).__name__}() needs a loom.SyncAgent; with a loom.Agent, await acall()"
            )
        n = self.k if k is None else _check_k(k)
        with self._callback_scope():
            return self._sync_search(query, n)

    async def acall(self, query: str, k: int | None = None) -> dspy.Prediction:
        n = self.k if k is None else _check_k(k)
        with self._callback_scope():
            if isinstance(self.agent, SyncAgent):
                # A SyncAgent blocks; its own loop thread serves the call.
                return await asyncio.to_thread(self._sync_search, query, n)
            body = self._body(query, n)
            answer = await self.agent.automatic_read(self.op, body, **self._identity())
            return self._prediction(body, answer, n)

    def as_tool(self, name: str | None = None) -> dspy.Tool:
        """The search as a ``dspy.Tool`` for ``dspy.ReAct``: it returns one
        ``[source] passage`` line per hit, so the model sees where each came from.
        Sync with a ``SyncAgent``, async (``acall``) with an ``Agent``. The tool's
        search is still a read the client makes on its own, as every search of the
        retriever is."""

        def lines(found: dspy.Prediction) -> list[str]:
            return [f"[{s}] {p}" for p, s in zip(found.passages, found.sources, strict=True)]

        func: Callable[[str], list[str]] | Callable[[str], Awaitable[list[str]]]
        if isinstance(self.agent, SyncAgent):

            def search(query: str) -> list[str]:
                return lines(self(query))

            func = search
        else:

            async def asearch(query: str) -> list[str]:
                return lines(await self.acall(query))

            func = asearch
        return dspy.Tool(func, name=name or self.tool_name, desc=self.tool_desc)


class LoomKnowledgeRetriever(_LoomRetriever):
    """Document chunks from ``knowledge.search``, one passage per chunk.

    A passage is the chunk text; its source is ``<namespace>/<source_uri>#<chunk_idx>``,
    its score the similarity, and its metadata carries ``source_uri``, ``chunk_idx``,
    ``similarity``, ``section``, ``namespace``, ``tags`` and, when the hit carries them,
    ``code_state``, ``stale_note`` and ``use_guidance``. ``search_kwargs`` are further
    keyword arguments of ``KnowledgeClient.search``; ``fields`` and a ``format`` other than
    ``objects`` raise ValueError before a search is sent.
    """

    op = "knowledge.search"
    tool_name = "loom_search_documents"
    tool_desc = (
        "Search the team's documents in Loom. Returns matching passages, "
        "each prefixed with its [source] to cite."
    )

    def __init__(
        self,
        agent: Any,
        *,
        k: int = 3,
        search_tags: list[str] | None = None,
        uri_prefix: list[str] | None = None,
        namespace_scope: Literal["this", "all_mine"] = "this",
        search_kwargs: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(agent, k=k, search_tags=search_tags)
        if namespace_scope not in ("this", "all_mine"):
            raise ValueError("namespace_scope must be 'this' or 'all_mine'")
        self.uri_prefix = list(uri_prefix) if uri_prefix else None
        self.namespace_scope = namespace_scope
        self.search_kwargs = dict(search_kwargs or {})

    def _body(self, query: str, k: int) -> dict[str, Any]:
        kwargs: dict[str, Any] = {**self.search_kwargs, "top_k": k}
        if self.search_tags:
            kwargs["tags"] = list(self.search_tags)
        if self.uri_prefix:
            kwargs["uri_prefix"] = list(self.uri_prefix)
        # Always sent: the server's own default is `all_mine`.
        kwargs["namespace_scope"] = self.namespace_scope
        return search_body(query, **kwargs)

    def _rows(
        self, sent: dict[str, Any], answer: dict[str, Any], k: int
    ) -> list[tuple[str, str, float, dict[str, Any]]]:
        warn_left_out(self, answer)
        rows = []
        for hit in search_hits(sent, answer)[:k]:
            # A hit names its namespace only on a fan-out; otherwise it is the agent's.
            namespace = hit.namespace or self.agent.namespace
            score = round(float(hit.similarity), 4)
            metadata = {
                "source_uri": hit.source_uri,
                "chunk_idx": hit.chunk_idx,
                "similarity": score,
                "section": hit.section,
                "namespace": namespace,
                "tags": list(hit.tags),
                **stale_signal(hit),
            }
            source = f"{namespace}/{hit.source_uri}#{hit.chunk_idx}"
            rows.append((hit.content, source, score, metadata))
        return rows


class LoomMemoryRetriever(_LoomRetriever):
    """Memories from ``memory.search``, one passage per memory.

    A passage is the memory's text; its source is ``<namespace>/<memory_key>``, its
    score the similarity, and its metadata carries ``namespace``, ``memory_key``,
    ``memory_type``, ``similarity``, ``source`` and, when set, ``valid_at``. When Loom
    abstains (no memory above its calibrated floor) the prediction has no passages, and
    a memory below the floor in a response that does not abstain is left out, unless
    ``honour_abstain`` is false.
    """

    op = "memory.search"
    tool_name = "loom_search_memories"
    tool_desc = (
        "Search what Loom remembers (facts, preferences, past decisions). Returns "
        "matching memories, each prefixed with its [source] to cite."
    )

    def __init__(
        self,
        agent: Any,
        *,
        k: int = 3,
        search_tags: list[str] | None = None,
        memory_type: str | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        agent_id: str | None = None,
        honour_abstain: bool = True,
    ) -> None:
        super().__init__(agent, k=k, search_tags=search_tags)
        self.memory_type = memory_type
        self.user_id = user_id
        self.session_id = session_id
        self.run_id = run_id
        self.agent_id = agent_id
        self.honour_abstain = honour_abstain

    def _body(self, query: str, k: int) -> dict[str, Any]:
        return recall_body(
            query, top_k=k, tags=self.search_tags, memory_type=self.memory_type or None
        )

    def _identity(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "agent_id": self.agent_id,
        }

    def _rows(
        self, sent: dict[str, Any], answer: dict[str, Any], k: int
    ) -> list[tuple[str, str, float, dict[str, Any]]]:
        result = search_result(answer)
        hits = list(result)
        if self.honour_abstain:
            if result.abstain:
                return []
            # A response that does not abstain can still carry rows below the
            # floor; honouring abstention drops them.
            hits = [hit for hit in hits if not hit.below_threshold]
        rows = []
        # Derived rows may come back above the top_k slice: cut after filtering.
        for hit in hits[:k]:
            # Named on a fan-out (the server's memory_search_default_namespace_scope).
            namespace = hit.namespace or self.agent.namespace
            score = round(float(hit.similarity), 4)
            metadata: dict[str, Any] = {
                "namespace": namespace,
                "memory_key": hit.memory_key,
                "memory_type": hit.memory_type,
                "similarity": score,
                "source": hit.source,
            }
            if hit.valid_at:
                metadata["valid_at"] = hit.valid_at
            rows.append((hit.content_excerpt, f"{namespace}/{hit.memory_key}", score, metadata))
        return rows


def _text(hit: Mapping[str, Any], name: str) -> str:
    value = hit.get(name)
    return value if isinstance(value, str) else ""


def _whole(hit: Mapping[str, Any], name: str) -> int | None:
    value = hit.get(name)
    if type(value) is int and value > 0:
        return value
    return None


def _code_passage(hit: Mapping[str, Any]) -> str:
    for name in ("body", "signature", "description", "symbol"):
        text = _text(hit, name)
        if text:
            return text
    return _text(hit, "path")


def _code_source(hit: Mapping[str, Any]) -> str:
    path = _text(hit, "path")
    start = _whole(hit, "start_line")
    end = _whole(hit, "end_line")
    place = f"{path}:{start}-{end}" if start is not None and end is not None else path
    if start is not None and end is None:
        place = f"{path}:{start}"
    symbol = _text(hit, "symbol")
    if symbol:
        place = f"{place}#{symbol}"
    namespace = _text(hit, "namespace")
    return f"{namespace}/{place}" if namespace else place


def _code_score(hit: Mapping[str, Any]) -> float:
    score = hit.get("score")
    if isinstance(score, bool) or not isinstance(score, int | float):
        return 0.0
    return round(float(score), 4)


def _code_row(hit: Mapping[str, Any]) -> tuple[str, str, float, dict[str, Any]]:
    score = _code_score(hit)
    metadata = {
        "path": _text(hit, "path"),
        "symbol": _text(hit, "symbol"),
        "kind": _text(hit, "kind"),
        "start_line": _whole(hit, "start_line") or 0,
        "end_line": _whole(hit, "end_line") or 0,
        "namespace": _text(hit, "namespace"),
        "score": score,
    }
    return _code_passage(hit), _code_source(hit), score, metadata


class LoomCodeRetriever(_LoomRetriever):
    """Code units from ``code.search``, one passage per unit.

    A passage is the unit's body, else its signature, description or symbol, else
    its path. Its source is the path, with ``:start-end`` when the unit names both
    lines, ``:start`` when it names only the start, and ``#symbol`` when it names
    one, prefixed with the hit's namespace on a fan-out. Its score is the unit's,
    rounded to four places. Metadata carries ``path``, ``symbol``, ``kind``,
    ``start_line``, ``end_line``, ``namespace`` and ``score``.

    The body is ``loom.code.search_body``. ``org`` and ``namespace`` are blank:
    ``Agent.automatic_read`` would otherwise name the agent's, and the server fills
    a blank of each with the deployment's code namespace, as ``CodeClient.search``
    does by leaving both out. ``search_kwargs`` are further keyword arguments of
    ``CodeClient.search``; ``k`` and this constructor's own fields win. When the
    answer abstains the prediction has no passages unless ``honour_abstain`` is
    false.
    """

    op = "code.search"
    tool_name = "loom_search_code"
    tool_desc = (
        "Search the indexed source in Loom. Returns matching code, "
        "each prefixed with its [source] to cite."
    )

    def __init__(
        self,
        agent: Any,
        *,
        k: int = 3,
        path_prefix: str = "",
        namespaces: list[str] | None = None,
        repo_group: str | None = None,
        honour_abstain: bool = True,
        search_kwargs: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(agent, k=k, search_tags=None)
        self.path_prefix = path_prefix
        self.namespaces = list(namespaces) if namespaces else None
        self.repo_group = repo_group or None
        self.honour_abstain = honour_abstain
        self.search_kwargs = dict(search_kwargs or {})

    def _body(self, query: str, k: int) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            **self.search_kwargs,
            "top_k": k,
            "path_prefix": self.path_prefix,
        }
        if self.namespaces:
            kwargs["namespaces"] = list(self.namespaces)
        if self.repo_group:
            kwargs["repo_group"] = self.repo_group
        body = code_search_body(query, **kwargs)
        # automatic_read stamps the agent's org and namespace. A blank of each
        # is the deployment's code namespace, which CodeClient.search relies on.
        body["namespace"] = ""
        body["org"] = ""
        return body

    def _rows(
        self, sent: dict[str, Any], answer: dict[str, Any], k: int
    ) -> list[tuple[str, str, float, dict[str, Any]]]:
        warn_left_out(self, answer)
        if self.honour_abstain and answer.get("abstain"):
            return []
        rows = []
        for hit in answer.get("results") or []:
            if not isinstance(hit, Mapping) or not _text(hit, "path"):
                continue
            rows.append(_code_row(hit))
            if len(rows) == k:
                break
        return rows


def _lesson_key(prefix: str, text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]
    return f"{prefix}/{digest}"


def _lesson_files(files: list[str] | None) -> list[str] | None:
    if files is None:
        return None
    if type(files) is not list or any(type(path) is not str or not path for path in files):
        raise ValueError("files must be a list of repository-relative paths")
    return list(files) or None


def _lesson_receipt(result: Mapping[str, Any], key: str) -> str:
    saved = str(result.get("memory_key") or key)
    verdict = result.get("conflict_verdict") or ""
    state = "noop" if result.get("noop") else "saved"
    return f"{state} {saved}" + (f" {verdict}" if verdict else "")


class LoomSaveLesson:
    """A ``dspy.Tool`` that saves one lesson with ``memory.set``.

    The key is ``<key_prefix>/<first 20 hex of sha256 of the lesson>``, so the same
    text is one memory. ``files`` are repository-relative paths the lesson is about;
    omit them and Loom keeps the references it detects. A write refused because the
    run read nothing and declared nothing is sent once more with ``labels=[]``.
    """

    tool_name = "loom_save_lesson"
    tool_desc = (
        "Save one lesson to Loom memory so a later session can recall it. "
        "lesson is one or two sentences. files lists repository-relative paths "
        "the lesson is about."
    )

    def __init__(
        self,
        agent: Any,
        *,
        key_prefix: str = "dspy",
        tags: list[str] | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        agent_id: str | None = None,
    ) -> None:
        prefix = key_prefix.strip("/")
        if not prefix:
            raise ValueError("key_prefix must not be empty")
        self.agent = agent
        self.key_prefix = prefix
        self.tags = list(tags) if tags else None
        self.user_id = user_id
        self.session_id = session_id
        self.run_id = run_id
        self.agent_id = agent_id
        self._protection = _CallbackProtection(self._bound())

    def _bound(self) -> Any:
        return getattr(getattr(self.agent, "transport", None), "session_protection", None)

    def _scope(self) -> AbstractContextManager[None]:
        if automatic_roots():
            return self._protection.automatic(self._bound())
        return self._protection.observing(self._bound())

    def _prepared(self, lesson: str, files: list[str] | None) -> tuple[str, str, dict[str, Any]]:
        text = lesson.strip()
        if not text:
            raise ValueError("lesson must not be empty")
        paths = _lesson_files(files)
        kwargs: dict[str, Any] = {
            "tags": list(self.tags) if self.tags else None,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "agent_id": self.agent_id,
            "wait_for_verdict": True,
        }
        if paths is not None:
            kwargs["files"] = paths
        return _lesson_key(self.key_prefix, text), text, kwargs

    def _save_sync(self, lesson: str, files: list[str] | None) -> str:
        key, text, kwargs = self._prepared(lesson, files)
        with self._scope():
            result = write_from_outside(self.agent.memory.set, key, text, **kwargs)
        if not isinstance(result, Mapping):
            return f"saved {key}"
        return _lesson_receipt(result, key)

    async def _save_async(self, lesson: str, files: list[str] | None) -> str:
        key, text, kwargs = self._prepared(lesson, files)
        with self._scope():
            result = await awrite_from_outside(self.agent.memory.set, key, text, **kwargs)
        if not isinstance(result, Mapping):
            return f"saved {key}"
        return _lesson_receipt(result, key)

    def as_tool(self, name: str | None = None) -> dspy.Tool:
        """The save as a ``dspy.Tool`` for ``dspy.ReAct``. Sync with a ``SyncAgent``,
        async with an ``Agent``."""
        func: Callable[..., str] | Callable[..., Awaitable[str]]
        if isinstance(self.agent, SyncAgent):

            def save(lesson: str, files: list[str] | None = None) -> str:
                return self._save_sync(lesson, files)

            func = save
        else:

            async def asave(lesson: str, files: list[str] | None = None) -> str:
                return await self._save_async(lesson, files)

            func = asave
        return dspy.Tool(func, name=name or self.tool_name, desc=self.tool_desc)
