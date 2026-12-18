"""Local CPU cross-encoder reranker via `fastembed` (ONNX), no API key: the rerank choice
`builtin:local` or `builtin:local:<alias>` (`LOCAL_RERANK_MODELS`).

A cross-encoder reads the query and one passage together and scores how well the passage
answers it. The model runs in this process: no candidate text leaves the server, so it
reranks behind a required gateway. Its files are pinned and checked as the local
embedders' are (`local_models.RERANKERS`); the image carries the default alias, and
another is fetched when it is first named (`fetch-reranker <alias>` gets it ahead).

fastembed truncates each query and passage pair at the length the model's tokenizer
files state (the longer of the two loses tokens first), which is the pinned input limit:
the files are checked by sha256, and `fetch-reranker` checks that limit against the pin.
`fastembed` is the optional `local-embedder` extra, imported lazily.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import Iterable
from typing import Protocol

from server.core import request_work
from server.core.background import detached_task
from server.embedding import local_models
from server.embedding.local import onnx_threads
from server.settings.catalog import LOCAL_RERANK_MODELS

log = logging.getLogger(__name__)

# not a setting: how long a failed load (no network, a refused file) is not tried again;
# meanwhile each rerank keeps its input order at once and names the failure
LOAD_RETRY_S = 60.0


class _CrossEncoder(Protocol):
    """The part of `fastembed.rerank.cross_encoder.TextCrossEncoder` this module calls."""

    def rerank(
        self, query: str, documents: list[str], batch_size: int = ...
    ) -> Iterable[float]: ...


class Unready(Exception):
    """The model cannot score yet: its load is running (`cause` None), or it failed less
    than LOAD_RETRY_S ago (`cause`, the load's error)."""

    def __init__(self, alias: str, cause: BaseException | None = None) -> None:
        super().__init__(f"builtin:local:{alias} is {'loading' if cause is None else 'unloaded'}")
        self.cause = cause


class Busy(Exception):
    """An inference runs and another search already waits for the slot."""

    def __init__(self, alias: str) -> None:
        super().__init__(f"builtin:local:{alias} is busy")


class _Slot:
    """One inference at a time per process (per event loop: a server process runs one),
    since an inference holds every thread the process has (`onnx_threads`), and one
    search waiting for it: a queue would hold each search behind every earlier one."""

    def __init__(self) -> None:
        self.free = asyncio.Semaphore(1)
        self.waiting = 0


_SLOTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Slot] = weakref.WeakKeyDictionary()


def _inference_slot() -> _Slot:
    loop = asyncio.get_running_loop()
    slot = _SLOTS.get(loop)
    if slot is None:
        slot = _SLOTS[loop] = _Slot()
    return slot


class LocalReranker:
    """One alias's model, loaded once per process off the event loop, and scored off it."""

    def __init__(self, alias: str) -> None:
        self.alias = alias
        self.model_name = LOCAL_RERANK_MODELS[alias]
        self._model: _CrossEncoder | None = None
        # One load shared by every caller and owned by none (`detached_task`): no caller
        # waits for it, and it runs to its end whatever their deadlines.
        self._loading: asyncio.Task[_CrossEncoder] | None = None
        self._failed_at = 0.0

    def _load(self) -> _CrossEncoder:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        path = local_models.model_dir(self.alias, local_models.RERANKERS)
        threads = onnx_threads()
        log.info("loading local reranker %s from %s (threads=%d)", self.alias, path, threads)
        model: _CrossEncoder = TextCrossEncoder(
            model_name=self.model_name, specific_model_path=str(path), threads=threads
        )
        return model

    async def _load_off_loop(self) -> _CrossEncoder:
        try:
            return await asyncio.to_thread(self._load)
        except BaseException:
            self._failed_at = time.monotonic()
            raise

    def model(self) -> _CrossEncoder:
        """The loaded model. Raises Unready while its load runs, starting the load when
        none ran or the last one failed LOAD_RETRY_S ago or more, and with the load's
        error until then."""
        if self._model is not None:
            return self._model
        task = self._loading
        if task is not None and task.done():
            cause = None if task.cancelled() else task.exception()
            if cause is None and not task.cancelled():
                self._model = task.result()
                return self._model
            if cause is not None and time.monotonic() - self._failed_at < LOAD_RETRY_S:
                raise Unready(self.alias, cause)
            task = None
        if task is None:
            task = self._loading = detached_task(
                self._load_off_loop(), name=f"local-reranker-load:{self.alias}"
            )
            # read when it ends, so a failure no caller asks about again is not reported
            # as never retrieved
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        raise Unready(self.alias)

    async def scores(self, query: str, passages: list[str]) -> list[float]:
        """One relevance score per passage, in input order (higher answers better).
        Raises Unready at once while the model is not loaded, and Busy at once while an
        inference runs and another search waits. The inference holds the process's one
        inference slot until it ends, past the caller's deadline too: a caller cut while
        it waits for the slot never starts one. Only the inference is a provider wait;
        the wait for the slot is Loom time, so contention shows against op budgets."""
        model = self.model()

        def _run() -> list[float]:
            return [float(s) for s in model.rerank(query, passages)]

        slot = _inference_slot()
        if slot.free.locked() and slot.waiting:
            raise Busy(self.alias)
        slot.waiting += 1
        try:
            await slot.free.acquire()
        finally:
            slot.waiting -= 1
        try:
            work = asyncio.ensure_future(asyncio.to_thread(_run))
        except BaseException:
            slot.free.release()
            raise
        # released when the inference ends, whether or not its caller still waits
        work.add_done_callback(lambda _: slot.free.release())
        with request_work.provider_wait():
            return await asyncio.shield(work)


_RERANKERS: dict[str, LocalReranker] = {}


def reranker(alias: str) -> LocalReranker:
    """The process's reranker for `alias`, made on first use; `alias` is a pinned one."""
    found = _RERANKERS.get(alias)
    if found is None:
        found = _RERANKERS[alias] = LocalReranker(alias)
    return found
