"""Loom as a CrewAI crew's memory, and as tools for documents, code and one fact.

``LoomCrewMemory`` is a ``crewai.memory.Memory``, so a crew takes it as
``memory=``; set it on the crew, not on an agent, which CrewAI rebuilds with
its own memory when it copies the crew. CrewAI's ``StorageBackend`` searches
by an embedding vector the framework computes. This adapter does not implement
it: Loom embeds the query on the server, so the crew's memory is a ``Memory``
whose reads and saves call Loom. What a crew run asks of its memory
goes to Loom:

- after a task, the crew asks memory to extract facts from the output and
  save them: ``extract_memories`` hands the output through unchanged and
  ``remember_many`` sends it to ``memory.set_from_messages``, where Loom
  extracts the facts and resolves duplicates and conflicts;
- before a task, ``recall`` runs ``memory.search`` as a read the client makes on
  its own (``Agent.automatic_read``), and so does the crew's memory tool, which
  calls ``recall`` at the model's choice;
- the memory tools' explicit save of one item (``remember``) writes one
  ``memory.set``, sent once more with ``labels=[]`` when refused because the
  agent's run read nothing in Loom and it declares nothing; a save of several
  goes through ``remember_many``.

It needs no CrewAI LLM, embedder or local store: Loom embeds and extracts on
the server::

    from crewai import Crew
    from loom import SyncAgent
    from loom.integrations.crewai import LoomCrewMemory

    with SyncAgent(org="acme", namespace="research") as agent:
        crew = Crew(agents=[...], tasks=[...], memory=LoomCrewMemory(agent=agent))
        crew.kickoff()

Every agent of the crew shares the namespace's memory; identity and isolation
come from the Loom agent.

``loom_tools`` returns ``crewai.tools.BaseTool`` subclasses an agent calls.
``loom_search_documents`` runs ``knowledge.search`` as a read the client makes
on its own (``Agent.automatic_read``). ``loom_search_code`` runs ``code.search``
of one code namespace, and ``loom_save_memory`` writes one ``memory.set``. The
model chooses those two calls, so they send no automatic mark. A call Loom
refuses returns its message and the run goes on. Install with
``pip install 'clickhouse-loom[crewai]'``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Literal

try:
    from crewai.memory.types import MemoryMatch, MemoryRecord
    from crewai.memory.unified_memory import Memory
    from crewai.tools import BaseTool
    from pydantic import BaseModel, Field, PrivateAttr
except ImportError as e:  # the framework is an optional extra
    raise ImportError(
        "loom.integrations.crewai needs crewai: pip install 'clickhouse-loom[crewai]'"
    ) from e

from loom.errors import LoomError
from loom.file_selection import preview_request
from loom.integrations._outside import write_from_outside
from loom.integrations._session_protection import _CallbackProtection
from loom.integrations._stale_signal import stale_signal
from loom.knowledge import SearchHit, search_body, search_hits
from loom.memory import recall_body, search_result
from loom.per_item import warn_left_out
from loom.session_protection import automatic_roots
from loom.sync import SyncAgent

_NO_SCOPES = (
    "LoomCrewMemory has no scope tree, slices or record listing: Loom scopes memory by "
    "namespace and user_id; read it with recall"
)


class LoomCrewMemory(Memory):
    """CrewAI ``Memory`` over a ``loom.SyncAgent``.

    ``recall`` returns the matches above Loom's calibrated floor (with
    ``honour_abstain``, rows below it are left out), or nothing when Loom
    abstains, with ``score`` the similarity. ``tags`` and the ``categories`` of
    a save become Loom tags. A recall keeps memories carrying any of ``tags``
    and, when ``categories`` are given, any of them too. The scope tree,
    slices, private records and LLM analysis of CrewAI's own memory are not
    offered: those methods raise, and so do ``reset`` and ``forget``, because
    Loom deletes a memory only when its key is named (``memory.delete``) or
    through erasure. Do not checkpoint a crew that holds this memory: CrewAI
    saves it as its own ``Memory`` and restores that, with a local store.
    """

    agent: SyncAgent = Field(
        description="The loom.SyncAgent the memory calls; crews call memory synchronously."
    )
    user_id: str | None = Field(default=None, description="The end user the memories belong to.")
    tags: list[str] = Field(
        default_factory=list,
        description="Loom tags stamped on every save; recalls keep memories carrying any of them.",
    )
    honour_abstain: bool = Field(
        default=True,
        description="Leave out memories below Loom's floor; nothing when Loom abstains.",
    )
    defer: bool = Field(
        default=True, description="Queue the extraction on the server instead of waiting for it."
    )
    key_prefix: str = Field(default="crewai", description="Key prefix of explicit saves.")
    _protection: _CallbackProtection = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        """No CrewAI LLM, embedder or storage: Loom does that work."""
        self._protection = _CallbackProtection(self.agent.transport.session_protection)

    def extract_memories(self, content: str) -> list[str]:
        """Loom extracts the facts when ``remember_many`` sends the text."""
        self._protection.remember(self.agent.transport.session_protection)
        return [content] if content.strip() else []

    def remember(
        self,
        content: str,
        scope: str | None = None,
        categories: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        importance: float | None = None,
        source: str | None = None,
        private: bool = False,
        agent_role: str | None = None,
        root_scope: str | None = None,
    ) -> MemoryRecord | None:
        bound = self.agent.transport.session_protection
        self._protection.remember(bound)
        if self.read_only:
            return None
        _refuse_private(private)
        text = content.strip()
        if not text:
            raise ValueError("nothing to remember: the content is empty")
        key = _fact_key(self.key_prefix, text)
        tags = self._tags(categories)
        scope_for = self._protection.automatic if automatic_roots() else self._protection.observing
        with scope_for(bound):
            write_from_outside(
                self.agent.memory.set,
                key,
                text,
                tags=tags or None,
                user_id=self.user_id,
                wait_for_verdict=True,  # a recall right after the save finds the memory
            )
        return MemoryRecord(id=key, content=text, scope="/", categories=tags)

    def remember_many(
        self,
        contents: list[str],
        scope: str | None = None,
        categories: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        importance: float | None = None,
        source: str | None = None,
        private: bool = False,
        agent_role: str | None = None,
        root_scope: str | None = None,
    ) -> list[MemoryRecord]:
        """Send the texts for extraction; the memories Loom keeps are its own rows."""
        bound = self.agent.transport.session_protection
        self._protection.remember(bound)
        if self.read_only:
            return []
        _refuse_private(private)
        turns = [{"role": "assistant", "content": c} for c in contents if c.strip()]
        if turns:
            scope_for = (
                self._protection.automatic if automatic_roots() else self._protection.observing
            )
            with scope_for(bound):
                self.agent.memory.set_from_messages(
                    turns,
                    extra_tags=self._tags(categories) or None,
                    user_id=self.user_id,
                    defer=self.defer,
                )
        return []

    def recall(
        self,
        query: str,
        scope: str | None = None,
        categories: list[str] | None = None,
        limit: int = 10,
        depth: str = "deep",
        source: str | None = None,
        include_private: bool = False,
    ) -> list[MemoryMatch]:
        """The memories that match ``query``, read as the client's own read
        (``Agent.automatic_read``) whether the crew runs it before a task or the
        model runs it through the memory tool, sending the client's
        ``automatic_per_item`` (``loom.per_item``)."""
        bound = self.agent.transport.session_protection
        self._protection.remember(bound)
        if not query.strip():
            return []
        # A search keeps rows carrying any listed tag, so the memory's own tags go
        # to the server and the categories narrow its rows here, from a pool of
        # five times the limit: at least 50, at most memory.search's bound of 500.
        wanted = set(categories) if self.tags and categories else set()
        body = recall_body(
            query,
            top_k=min(max(limit * 5, 50) if wanted else limit, 500),
            # CrewAI's read-only memory does not refresh access times on recall.
            auto_touch=not self.read_only,
            tags=list(self.tags or categories or []),
            include_tags=bool(wanted),
            # Read the namespace the crew writes to, whatever the deployment's default.
            namespace_scope="this",
        )
        scope_for = self._protection.automatic if automatic_roots() else self._protection.observing
        with scope_for(bound):
            # A read the crew makes on its own, also when its memory tool runs it.
            result = search_result(
                self.agent.automatic_read("memory.search", body, user_id=self.user_id)
            )
        hits = list(result)
        if wanted:
            hits = [hit for hit in hits if wanted & set(hit.tags)]
        if self.honour_abstain:
            if result.abstain:
                return []
            # A response that does not abstain can still carry rows below the floor.
            hits = [hit for hit in hits if not hit.below_threshold]
        # Derived rows may come back above the top_k slice: cut after filtering.
        return [
            MemoryMatch(
                record=MemoryRecord(
                    id=hit.memory_key,
                    content=hit.content_excerpt,
                    metadata={"memory_key": hit.memory_key, "memory_type": hit.memory_type},
                ),
                score=hit.similarity,
                match_reasons=["semantic"],
            )
            for hit in hits[:limit]
        ]

    def drain_writes(self) -> None:
        """Every save is a request that has returned; nothing is pending."""

    def close(self) -> None:
        """The Loom agent belongs to the caller, who closes it."""

    def reset(self, scope: str | None = None) -> None:
        raise NotImplementedError(
            "LoomCrewMemory does not reset: delete a memory by key with memory.delete, "
            "or a user's memories through Loom's erasure"
        )

    def forget(self, *args: Any, **kwargs: Any) -> int:
        raise NotImplementedError(
            "LoomCrewMemory does not forget by scope or age: "
            "delete a memory by key with memory.delete"
        )

    def update(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(
            "LoomCrewMemory does not edit a record: save the new text with remember"
        )

    def scope(self, path: str) -> Any:
        raise NotImplementedError(_NO_SCOPES)

    def slice(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(_NO_SCOPES)

    def list_scopes(self, path: str | None = None) -> list[str]:
        raise NotImplementedError(_NO_SCOPES)

    def list_records(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(_NO_SCOPES)

    def info(self, path: str | None = None) -> Any:
        raise NotImplementedError(_NO_SCOPES)

    def tree(self, path: str | None = None, max_depth: int = 3) -> str:
        raise NotImplementedError(_NO_SCOPES)

    def list_categories(self, path: str | None = None) -> dict[str, int]:
        raise NotImplementedError(_NO_SCOPES)

    def reset_all(self) -> None:
        self.reset()

    def _tags(self, categories: list[str] | None) -> list[str]:
        return [*self.tags, *(categories or [])]


def _refuse_private(private: bool) -> None:
    if private:
        raise NotImplementedError(
            "LoomCrewMemory has no private records: a memory is visible to its namespace, "
            "or to one end user with user_id"
        )


def _fact_key(prefix: str, text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]
    return f"{prefix}/{digest}"


def _check_top_k(top_k: object) -> None:
    if type(top_k) is not int or top_k < 1:
        raise ValueError("top_k must be a positive int")


def _check_code_namespace(namespace: str) -> None:
    if (
        not isinstance(namespace, str)
        or not namespace
        or namespace in {"-", "*"}
        or namespace != namespace.strip()
    ):
        raise ValueError("code_namespace must name a code namespace")


def _prepare_tool(tool: Any) -> None:
    if not isinstance(tool.agent, SyncAgent):
        raise TypeError(
            f"{type(tool).__name__} needs a loom.SyncAgent: CrewAI calls a tool synchronously"
        )
    if "top_k" in type(tool).model_fields:
        _check_top_k(tool.top_k)
    if "code_namespace" in type(tool).model_fields:
        _check_code_namespace(tool.code_namespace)
    if "namespace_scope" in type(tool).model_fields and tool.namespace_scope not in (
        "this",
        "all_mine",
    ):
        raise ValueError("namespace_scope must be 'this' or 'all_mine'")
    tool._protection = _CallbackProtection(tool.agent.transport.session_protection)


@contextmanager
def _entered(tool: Any) -> Iterator[None]:
    """The tool's retained session family: automatic when a producer owns the call."""
    bound = tool.agent.transport.session_protection
    tool._protection.remember(bound)
    chosen = tool._protection.automatic if automatic_roots() else tool._protection.observing
    with chosen(bound):
        yield


def _failed(name: str, error: LoomError) -> str:
    return f"{name} failed: {error}"


class _QueryInput(BaseModel):
    query: str = Field(..., description="What to look for.")


class _TextInput(BaseModel):
    text: str = Field(..., description="The fact to save, as one or two sentences.")


def _passage(namespace: str, hit: SearchHit) -> str:
    source_ns = hit.namespace or namespace
    source = f"{source_ns}/{hit.source_uri}#{hit.chunk_idx}"
    signal = stale_signal(hit)
    suffix = f" (code_state={signal['code_state']})" if signal.get("code_state") else ""
    note = signal.get("stale_note")
    if note:
        suffix = f"{suffix} {note}"
    return f"[{source}] {hit.content}{suffix}"


def _save_text(key: str, answer: Mapping[str, Any]) -> str:
    """Whether ``memory.set`` stored a row, from the same receipt fields a model tool reads.

    A row was stored when the answer has a memory id and a version and is not a
    noop or a dry run. ``merge`` reinforces an existing row and sets ``noop``.
    ``dry_run`` writes nothing. A stored ``conflict``, ``duplicate``, ``refines``
    or ``pending`` is named so the crew does not read it as a plain save.
    """
    verdict = str(answer.get("conflict_verdict") or "")
    stored = bool(
        answer.get("memory_id")
        and answer.get("version")
        and not answer.get("noop")
        and not answer.get("dry_run")
    )
    if not stored:
        if answer.get("dry_run"):
            why = f"dry_run {verdict}".strip()
        else:
            why = verdict or "noop"
        return f"not saved {key}: {why}"
    if verdict in ("", "clear"):
        return f"saved {key}"
    return f"saved {key} ({verdict})"


def _code_text(answer: Mapping[str, Any]) -> str:
    if answer.get("abstain"):
        reason = answer.get("abstain_reason") or answer.get("abstain_code") or "no match"
        return f"abstain: {reason}"
    blocks: list[str] = []
    for hit in answer.get("results") or []:
        if not isinstance(hit, Mapping):
            continue
        path = str(hit.get("path") or "")
        start, end = hit.get("start_line"), hit.get("end_line")
        span = f":{start}-{end}" if isinstance(start, int) and isinstance(end, int) else ""
        symbol = str(hit.get("symbol") or hit.get("signature") or "")
        head = f"{path}{span} {symbol}".strip()
        body = str(hit.get("body") or "").rstrip()
        blocks.append(head if not body else f"{head}\n{body}")
    return "\n\n".join(blocks)


class LoomSearchDocumentsTool(BaseTool):
    """Document chunks from ``knowledge.search``, one passage line per chunk.

    A line is ``[<namespace>/<source_uri>#<chunk_idx>] <text>``, and names
    ``code_state`` and ``stale_note`` when the hit carries them. The search is
    a read the client makes on its own. ``tags`` keep chunks carrying any of
    them; ``uri_prefix`` keeps documents whose ``source_uri`` starts with one
    of the prefixes; ``namespace_scope`` ``this`` reads the agent's namespace.
    """

    name: str = "loom_search_documents"
    description: str = (
        "Search the team's documents in ClickHouse Loom. Returns matching passages, "
        "each prefixed with its source to cite."
    )
    args_schema: type[BaseModel] = _QueryInput
    agent: Any = Field(description="The loom.SyncAgent the tool calls.")
    top_k: int = 5
    tags: list[str] = Field(default_factory=list)
    uri_prefix: list[str] | None = None
    namespace_scope: Literal["this", "all_mine"] = "this"
    _protection: _CallbackProtection = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        super().model_post_init(__context)
        _prepare_tool(self)

    def _run(self, query: str) -> str:
        text = query.strip()
        if not text:
            return ""
        kwargs: dict[str, Any] = {"top_k": self.top_k, "namespace_scope": self.namespace_scope}
        if self.tags:
            kwargs["tags"] = list(self.tags)
        if self.uri_prefix:
            kwargs["uri_prefix"] = list(self.uri_prefix)
        body = search_body(text, **kwargs)
        try:
            with _entered(self):
                answer = self.agent.automatic_read("knowledge.search", body)
        except LoomError as error:
            return _failed(self.name, error)
        warn_left_out(self, answer)
        return "\n".join(_passage(self.agent.namespace, hit) for hit in search_hits(body, answer))


class LoomSearchCodeTool(BaseTool):
    """Spans from ``code.search`` of one code namespace.

    The model chooses this call, so it is not an automatic read. The body is
    ``preview_request``: ``bodies`` ``preview`` (up to three files, each with up
    to three verified numbered lines), ``rerank`` ``none`` and ``llm_legs``
    ``none``, so the deployment's reranker and model-backed legs do not run.
    The query embedding is the one model call. An abstaining answer returns
    ``abstain:`` and the server's reason.
    """

    name: str = "loom_search_code"
    description: str = (
        "Search the code index in ClickHouse Loom. Returns matching paths, symbols "
        "and short source previews from one code namespace."
    )
    args_schema: type[BaseModel] = _QueryInput
    agent: Any = Field(description="The loom.SyncAgent the tool calls.")
    code_namespace: str = Field(description="The code namespace the search reads.")
    top_k: int = 5
    _protection: _CallbackProtection = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        super().model_post_init(__context)
        _prepare_tool(self)

    def _run(self, query: str) -> str:
        text = query.strip()
        if not text:
            return ""
        body = preview_request(text)
        body["top_k"] = self.top_k
        body["namespace"] = self.code_namespace
        try:
            with _entered(self):
                answer = self.agent.call("code.search", body)
        except LoomError as error:
            return _failed(self.name, error)
        return _code_text(answer)


class LoomSaveMemoryTool(BaseTool):
    """One ``memory.set`` under ``<key_prefix>/<first 20 hex of sha256(text)>``.

    The same text saves the same key as ``LoomCrewMemory.remember``. A save
    refused because the run read nothing in Loom and declared nothing is sent
    once more with ``labels=[]``. The text says ``saved`` only when the answer
    stored a row. ``tags`` are stamped on the row.
    """

    name: str = "loom_save_memory"
    description: str = (
        "Save one fact in ClickHouse Loom so a later crew can recall it. Pass the fact as text."
    )
    args_schema: type[BaseModel] = _TextInput
    agent: Any = Field(description="The loom.SyncAgent the tool calls.")
    user_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    key_prefix: str = "crewai"
    _protection: _CallbackProtection = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        super().model_post_init(__context)
        _prepare_tool(self)

    def _run(self, text: str) -> str:
        fact = text.strip()
        if not fact:
            raise ValueError("nothing to save: the text is empty")
        key = _fact_key(self.key_prefix, fact)
        try:
            with _entered(self):
                answer = write_from_outside(
                    self.agent.memory.set,
                    key,
                    fact,
                    tags=self.tags or None,
                    user_id=self.user_id,
                    wait_for_verdict=True,
                )
        except LoomError as error:
            return _failed(self.name, error)
        return _save_text(key, answer)


def loom_tools(
    agent: SyncAgent,
    *,
    user_id: str | None = None,
    code_namespace: str | None = None,
    top_k: int = 5,
    tags: list[str] | None = None,
    uri_prefix: list[str] | None = None,
) -> list[BaseTool]:
    """Document search, a one-fact save, and code search when ``code_namespace`` is set.

    Pass the list as an agent's ``tools``. The code search reads ``code_namespace``,
    which is the indexed repository's namespace and may differ from the agent's.
    """
    if not isinstance(agent, SyncAgent):
        raise TypeError("loom_tools needs a loom.SyncAgent: CrewAI calls a tool synchronously")
    stamped = list(tags) if tags else []
    tools: list[BaseTool] = [
        LoomSearchDocumentsTool(
            agent=agent,
            top_k=top_k,
            tags=stamped,
            uri_prefix=list(uri_prefix) if uri_prefix else None,
        ),
        LoomSaveMemoryTool(agent=agent, user_id=user_id, tags=stamped),
    ]
    if code_namespace is not None:
        tools.append(LoomSearchCodeTool(agent=agent, code_namespace=code_namespace, top_k=top_k))
    return tools
