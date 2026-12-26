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
It pads a batch of pairs to its longest, so a process with few threads runs each pair in a
batch of its own and one with more runs small batches (`batch_for`).
`fastembed` is the optional `local-embedder` extra, imported lazily.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from server.core import cut_deadline, request_work
from server.core.background import detached_task, retrieve_task
from server.core.diagnostics import public_diagnostics
from server.core.slots import loop_value
from server.embedding import local_models
from server.embedding.local import onnx_threads
from server.settings.catalog import LOCAL_RERANK_MODELS

log = logging.getLogger(__name__)

# not a setting: how long a failed load (no network, a refused file) is not tried again;
# meanwhile each rerank keeps its input order at once and names the failure
LOAD_RETRY_S = 60.0
# not a setting: the characters of a query an inference reads. The pair is cut to the
# pinned 512 tokens anyway, but it is tokenized whole first, once per candidate, so a long
# query would hold the one inference slot.
QUERY_CHARS = 2000
# not a setting: how long before its caller's cut (`cut_deadline`) a search stops waiting
# for the slot, keeping its order as busy, and before a fixed cut its own inference must
# end, whether it waited or found the slot free (`inference_end`), so the steps after the
# rerank still finish before the cut: search.query's memory section then reads the
# namespace's serve line to drop the hits off it (`serve_line.drop_off_line_search_hits`)
CUT_RESERVE_S = 0.5
# not a setting: how often a search waiting for the slot reads its caller's cut again, which
# can move out while another call is a provider wait (`BudgetDeadline`)
_RECHECK_S = 0.25
# not a setting: the threads up to which each pair runs in a batch of its own, and the batch
# above them. A batch pads every pair to its longest, so one passage dense in tokens (hashes,
# symbols) makes every pair in its batch cost as much, in time and memory. On four threads
# batches of four gain nothing and lose when one dense passage sits among prose; on eight and
# sixteen they score 5 to 7% and 10 to 13% faster than one pair at a time, for about 80 MB
# more at the peak on dense text, and one dense passage slows only the three pairs beside it.
ONE_PAIR_MAX_THREADS = 6
MANY_THREADS_BATCH = 4  # not a setting: measured with the thread bound above it
# not a setting: the characters a pair's fixed cost in an inference is worth, counted per
# pair in the rate (`_Turns.rate`), so one short inference's rate does not price a longer
# search's pairs too high and leave out pairs that would fit
PAIR_CHARS = 100
# not a setting: how long before its end (`inference_end`) an inference's head is fitted to
# end and its run stops (`_Turns.fits`, `score`). Its scores reach the waiting search over
# four loop turns (the executor's future, the inference's task, the shield, the caller's
# task), and the deadline's timer firing first throws every score away. It also covers a
# caller whose own cut falls that much before the deadline the rerank reads (code.search's
# stage).
HANDOFF_S = 0.05


class _CrossEncoder(Protocol):
    """The part of `fastembed.rerank.cross_encoder.TextCrossEncoder` this module calls."""

    def rerank(
        self, query: str, documents: Iterable[str], batch_size: int = ...
    ) -> Iterable[float]: ...


def load_model(alias: str, path: Path, threads: int) -> _CrossEncoder:
    """`alias`'s cross-encoder from the files in `path`, run on `threads` ONNX threads. The
    server loads it here, and so does the image build's check (`local_models._reranks`)."""
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    # The cache directory is named as in `local.LocalEmbedder`.
    model: _CrossEncoder = TextCrossEncoder(
        model_name=LOCAL_RERANK_MODELS[alias],
        specific_model_path=str(path),
        cache_dir=str(path),
        threads=threads,
    )
    return model


def batch_for(threads: int) -> int:
    """The pairs per ONNX run for a model on `threads` threads: one up to
    ONE_PAIR_MAX_THREADS, MANY_THREADS_BATCH above."""
    return 1 if threads <= ONE_PAIR_MAX_THREADS else MANY_THREADS_BATCH


def _head_sizes(query: str, passages: list[str], batch: int) -> list[int]:
    """The characters of the first n + 1 pairs, at n, as `_Turns.rate` counts them: each
    pair's text and PAIR_CHARS, at the longest pair of its batch of `batch` among those
    first pairs, as a batch pads every pair to its longest. A head that ends mid-batch pads
    its last batch to that batch's pairs within the head alone."""
    sizes = [len(query) + len(p) + PAIR_CHARS for p in passages]
    heads: list[int] = []
    for i in range(len(sizes)):
        start = i - i % batch
        before = heads[start - 1] if start else 0
        heads.append(before + (i - start + 1) * max(sizes[start : i + 1]))
    return heads


def _clock() -> float:
    """The clock `score` reads between batches, off the event loop's thread, where the
    loop's own clock is not read; `scores` converts its deadline to it (`until`)."""
    return time.monotonic()


def inference_end(deadline: float) -> float:
    """The loop time an inference that must end by `deadline` is fitted, judged and stopped
    by: `deadline`, or the caller's fixed cut (`cut_deadline.fixed_at`) less CUT_RESERVE_S
    when that is sooner. The reserve is the slot wait's own: the steps after the rerank
    still run before the cut. The head is fitted, and the run stopped, HANDOFF_S before this
    end (`_Turns.fits`, `LocalReranker.scores`). A moving cut (`search.query`'s sections)
    bounds only the wait: the caller's own provider waits meanwhile can move it out
    (`BudgetDeadline`)."""
    return min(deadline, cut_deadline.fixed_at() - CUT_RESERVE_S)


class ScoreCount(ValueError):
    """A run answered more scores than the passages it had read at a batch's end where it
    could stop, or, not stopped, another count than the passages it was handed (`score`):
    not the pinned model's answer, where any other ValueError is the libraries' own."""


# Whether the read-ahead warning was logged. Only a call whose diagnostics are public
# sets it: under private work `public_log` drops the line, and a flag set there would
# silence the next public call that meets the same model.
_read_ahead_warned = False


def _warn_read_ahead() -> None:
    """Logged once per process, by the first call whose diagnostics are public: the model
    read passages past the batch it scored."""
    global _read_ahead_warned
    if _read_ahead_warned or not public_diagnostics():
        return
    _read_ahead_warned = True
    log.warning(
        "builtin:local's fastembed read passages past the batch it scored; each inference "
        "runs every batch instead of stopping before one that would end past its end"
    )


def score(
    model: _CrossEncoder, query: str, passages: list[str], batch: int, until: float | None = None
) -> list[float]:
    """The scores of the first passages, in input order, `batch` pairs per ONNX run.

    With `until`, a `_clock` time, it stops before a batch whose estimated end falls past
    `until`: now plus the batch's padded characters (`_head_sizes`) at the slowest seconds
    per padded character of the batches it ran. So a batch that ran slow for its size, as
    on a busier CPU, prices the batches after it, and a long pair prices only its own
    batch; `PAIR_CHARS` in each pair's size is its fixed cost. The first batch always
    runs. A model that reads passages past the batch it scores is not stopped
    (`_warn_read_ahead`). Raises ScoreCount, a ValueError, when a run has more scores than
    the passages it has read at a batch's end where it could stop, or, not stopped,
    answers another count of scores than the passages it was handed."""
    heads = _head_sizes(query, passages, batch)
    scores: list[float] = []
    read = 0

    def reading() -> Iterator[str]:
        nonlocal read
        for passage in passages:
            read += 1
            yield passage

    mark = _clock()
    per_char = 0.0
    # fastembed reads a batch's passages and runs it as its first score is read, so the
    # inference can stop between two batches
    for s in model.rerank(query, reading(), batch_size=batch):
        scores.append(float(s))
        done = len(scores)
        if until is not None and done % batch == 0 and done < len(passages):
            if read < done:
                # Scores for passages it never read: stopped here, a run would serve them as
                # a head and price the rate by pairs that did not run.
                raise ScoreCount(f"{done} scores for {read} passages")
            if read > done:
                # A model that read past this batch may have run the later ones already:
                # stopping would save no time and leave the rate reading the whole run's
                # time against the scores kept.
                _warn_read_ahead()
                until = None
                continue
            now = _clock()
            ran = heads[done - 1] - (heads[done - batch - 1] if done > batch else 0)
            per_char, mark = max(per_char, (now - mark) / ran), now
            pairs = min(batch, len(passages) - done)
            chars = heads[done + pairs - 1] - heads[done - 1]
            if now + per_char * chars > until:
                return scores
    if len(scores) != len(passages):
        raise ScoreCount(f"{len(scores)} scores for {len(passages)} passages")
    return scores


class Unready(Exception):
    """The model cannot score yet: its load is running (`cause` None), or it failed less
    than LOAD_RETRY_S ago (`cause`, the load's error)."""

    def __init__(self, alias: str, cause: BaseException | None = None) -> None:
        super().__init__(f"builtin:local:{alias} is {'loading' if cause is None else 'unloaded'}")
        self.cause = cause


class Busy(Exception):
    """No turn at the slot in this process in time (`_Turns.admit` says when): a kept
    order, not a failed call."""

    def __init__(self, alias: str) -> None:
        super().__init__(f"builtin:local:{alias} is busy")


class Spent(Exception):
    """No inference on a free slot, for want of the time the checks between the call and
    the inference took (`_Turns.admit` says when): a kept order, not a failed call."""

    def __init__(self, alias: str) -> None:
        super().__init__(f"builtin:local:{alias} has too little time left before its end")


@dataclass(eq=False)
class _Seat:
    """The search waiting for the slot (`_Turns.seat`): its org, the timeout of the slice of
    its wait now running, and whether a search of another org took the seat from it."""

    org: str
    slice: asyncio.Timeout | None = None
    displaced: bool = False


class _Turns:
    """One inference at a time per process (per event loop: a server process runs one),
    since an inference holds every thread the process has (`onnx_threads`), and one search
    waiting for it: a queue would hold each search behind every earlier one. One waiter,
    not none, because search.query runs its memory and knowledge sections at once and both
    rerank (the namespace's `rerank_endpoint`, `LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT`): the
    second to reach the slot would usually find the first's inference running.

    The seat goes to another org than the one whose inference runs (`holder`) when one asks:
    a search of another org takes it from a search of the holder's org (a search.query
    section waiting for its other section's inference included), which keeps its order
    (`Busy`) at once. So no org holds the slot and the seat while another org's search that
    could still run after the running inference wants a turn (`admit`), and that search's
    turn comes after the running inference. A seat held by another org than the holder's is
    kept, so with three orgs asking at once the third can still find no turn. The org is the
    one the search addresses, which its caller passes.

    `rate` holds each alias's seconds per character in its last inference here, a head's
    characters counted as `_head_sizes` counts them, and sets how many of a search's first
    pairs are scored (`fits`); `running_ends` holds when the running inference should end
    at its alias's rate, in loop time: None while there is no rate, or no inference."""

    def __init__(self) -> None:
        self.slot = asyncio.Semaphore(1)
        self.holder: str | None = None
        self.seat: _Seat | None = None
        self.rate: dict[str, float] = {}
        self.running_ends: float | None = None

    def release(self) -> None:
        """Free the slot: its inference ended, or never started."""
        self.holder = self.running_ends = None
        self.slot.release()

    def _hold(self, alias: str, chars: int, org: str) -> None:
        """Mark the slot just taken as `org`'s inference of `alias` over `chars` characters."""
        self.holder = org
        rate = self.rate.get(alias)
        now = asyncio.get_running_loop().time()
        self.running_ends = None if rate is None else now + rate * chars

    def fits(
        self, alias: str, ends_by: float, heads: list[int], starts: float | None = None
    ) -> int:
        """How many of the first pairs, whose first n + 1 count `heads[n]` characters
        (`_head_sizes`), started now, or at `starts` if later, end HANDOFF_S before
        `ends_by`, in loop time, at the rate of `alias`'s last finished inference here: all
        of them while there is none."""
        rate = self.rate.get(alias)
        if rate is None:
            return len(heads)
        now = asyncio.get_running_loop().time()
        left = ends_by - HANDOFF_S - (now if starts is None else max(now, starts))
        for n, chars in enumerate(heads):
            if rate * chars > left:
                return n
        return len(heads)

    async def admit(
        self, alias: str, deadline: float, heads: list[int], *, org: str, since: float
    ) -> int:
        """Take the slot for `org`'s inference of `alias` that must end by `deadline`, in a
        rerank called at `since`, both in loop time, and return how many of the first
        pairs, whose heads count `heads` characters, it scores; the slot is held on return.
        "Its end" below is `inference_end(deadline)`. It scores the pairs that fit the time
        left to its end then (`fits`), and at least one for a search that found the slot
        free.

        Raises Spent, holding nothing, when the slot is free, no pair fits the time left,
        and `alias`'s last finished inference here, at its rate, says the first pair alone,
        started at `since`, would have ended at least HANDOFF_S before its end.

        Raises Busy, holding nothing:
        - the slot is free but the caller's cut is due;
        - another search holds the seat and this one may not take it (`_Turns`);
        - before the wait: no time is left to wait; its end comes before `running_ends`;
          `org` is not the holder's and its wait ends before `running_ends`; or no pair
          fits what is left from `running_ends`, or from now once that has passed, to its
          end (`fits`);
        - during the wait: `deadline` or the caller's cut less CUT_RESERVE_S passes
          (`cut_deadline.left_s`, read again every _RECHECK_S), or another search takes the
          seat;
        - after the wait: no pair fits what is left to its end (`fits`)."""
        loop = asyncio.get_running_loop()
        # Run past a fixed cut, the inference would hold the slot for scores the caller has
        # thrown away; a moving cut may yet leave it the time.
        ends_by = inference_end(deadline)

        def wait_left() -> float:
            return min(deadline - loop.time(), cut_deadline.left_s() - CUT_RESERVE_S)

        # A waiter is contention with the slot free too: between its slice's end and its next
        # acquire, a search taking the slot would put it behind that inference as well.
        if not self.slot.locked() and self.seat is None:
            # A task whose cut is due is cut at its caller's next check: an inference started
            # now would hold the slot while its scores are thrown away, and the kept order
            # may still answer before that check.
            if cut_deadline.left_s() <= 0:
                raise Busy(alias)
            # Read before the slot is taken, so nothing between taking it and the return can
            # raise and leave it held. When none fits but the first would have from the call,
            # the checks before the inference took the time it lacks: started, it would be
            # cut for their time alone, holding the slot for scores nobody reads.
            n = self.fits(alias, ends_by, heads)
            # `fits` finds none only with a rate and a non-empty head (`scores`' passages)
            if not n and self.rate[alias] * heads[0] <= ends_by - HANDOFF_S - since:
                raise Spent(alias)
            # Otherwise at least the first pair runs, so the finished inference keeps the
            # rate current: a search that has too little time for it stops waiting at
            # `deadline` or its caller's cut while it runs on (`LocalReranker.scores`).
            n = max(1, n)
            chars = heads[n - 1]
            await self.slot.acquire()  # free: returns without suspending
            self._hold(alias, chars, org)
            return n
        # These checks are bets: a moving cut can move out meanwhile, and the rate is the
        # one before the running inference's, not known until it ends. A search they refuse
        # might have run; seated on that chance, it would keep other searches from the seat,
        # the holder's org's next one included, which cannot take it.
        left = wait_left()
        # The latest the running inference may end for this search's turn: its wait's end,
        # or for the holder's org its own end alone, since the running inference may be its
        # own request's other section's, a provider wait that moves a moving cut out.
        turn_by = ends_by if org == self.holder else loop.time() + left
        if (
            left <= 0
            or (self.running_ends is not None and turn_by < self.running_ends)
            or not self.fits(alias, ends_by, heads, self.running_ends)
        ):
            raise Busy(alias)
        if (seated := self.seat) is not None:
            # Only a search of another org than the holder's takes the seat, and only from a
            # waiter of the holder's org; with no holder (a release woke the waiter) the seat
            # stays.
            if seated.org != self.holder or org == self.holder:
                raise Busy(alias)
            seated.displaced = True
            # set in the step that seats the waiter (`async with ... as seat.slice`)
            assert seated.slice is not None
            if not seated.slice.expired():
                # Its slice's end is queued now, ahead of any wake-up a release queues for
                # the waiter (a release clears the holder first, which refuses this search),
                # so the waiter is cancelled before it resumes, and a turn it was woken for
                # passes on (`Semaphore.acquire`).
                seated.slice.reschedule(loop.time())
        seat = self.seat = _Seat(org)
        try:
            while True:
                try:
                    async with asyncio.timeout(min(wait_left(), _RECHECK_S)) as seat.slice:
                        await self.slot.acquire()
                    break
                except TimeoutError:
                    if seat.displaced or wait_left() <= 0:
                        raise Busy(alias) from None
        finally:
            if self.seat is seat:
                self.seat = None
        if not (n := self.fits(alias, ends_by, heads)):
            # Started, it would end past its end and hold the slot from the next search,
            # leaving that one the same short time.
            self.release()
            raise Busy(alias)
        self._hold(alias, heads[n - 1], org)
        return n


_TURNS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Turns] = weakref.WeakKeyDictionary()


def _turns() -> _Turns:
    return loop_value(_TURNS, _Turns)


class LocalReranker:
    """One alias's model, loaded once per process off the event loop, and scored off it."""

    def __init__(self, alias: str) -> None:
        self.alias = alias
        self._model: _CrossEncoder | None = None
        # One load shared by every caller and owned by none (`detached_task`): no caller
        # waits for it, and it runs to its end whatever their deadlines.
        self._loading: asyncio.Task[_CrossEncoder] | None = None
        self._failed_at = 0.0
        self._threads = 1  # the loaded model's

    def _load(self) -> _CrossEncoder:
        path = local_models.model_dir(self.alias, local_models.RERANKERS)
        threads = onnx_threads()
        log.info("loading local reranker %s from %s (threads=%d)", self.alias, path, threads)
        model = load_model(self.alias, path, threads)
        self._threads = threads
        return model

    async def _load_off_loop(self) -> _CrossEncoder:
        try:
            return await asyncio.to_thread(self._load)
        except BaseException:
            self._failed_at = time.monotonic()
            raise

    def model(self) -> _CrossEncoder:
        """The loaded model. Raises Unready while its load runs, starting the load when
        none ran, the last one was cancelled, or it failed LOAD_RETRY_S ago or more, and
        with the load's error until then."""
        if self._model is not None:
            return self._model
        task = self._loading
        if task is not None and task.done():
            if not task.cancelled():
                if (cause := task.exception()) is None:
                    self._model = task.result()
                    return self._model
                if time.monotonic() - self._failed_at < LOAD_RETRY_S:
                    raise Unready(self.alias, cause)
            task = None
        if task is None:
            task = self._loading = detached_task(
                self._load_off_loop(), name=f"local-reranker-load:{self.alias}"
            )
            task.add_done_callback(retrieve_task)
        raise Unready(self.alias)

    async def scores(
        self, query: str, passages: list[str], *, deadline: float, since: float, org: str
    ) -> list[float]:
        """The scores of the first passages, in input order, by `deadline`, for the wait for
        the slot and the inference, in a rerank called at `since`, both in loop time: every
        passage while the alias has no estimate here, else the run of first ones the
        estimate says ends by the inference's end once the slot is taken (`_Turns.admit`),
        at least one, and of those the ones scored before the inference stops short of that
        end (`score`). The end is `deadline`, or the caller's fixed cut less CUT_RESERVE_S
        when that is sooner (`inference_end`), so a fixed cut fits and stops the inference;
        a moving cut does not bound it (`BudgetDeadline`). `passages` is not empty. Only the
        inference is a provider wait. Raises Unready while the model is not loaded, Busy
        when the search, which addresses `org`, gets no turn at the slot, Spent when it
        starts none for want of the time the checks before it took (both `_Turns.admit`),
        and TimeoutError when `deadline` passes during a batch, which keeps the slot until
        it ends."""
        model = self.model()
        query = query[:QUERY_CHARS]
        batch = batch_for(self._threads)
        heads = _head_sizes(query, passages, batch)
        loop = asyncio.get_running_loop()
        turns = _turns()
        n = await turns.admit(self.alias, deadline, heads, org=org, since=since)
        head = passages[:n]
        # Nothing suspends from here until `_done` is attached, which alone releases the slot,
        # so no cancellation can leave it held.
        started = loop.time()
        # The head fits the last inference's rate, which denser text or a busier CPU can
        # outrun: the inference then stops short of its end, keeping the scores it has. The
        # timer below stays at `deadline`: a caller's cut is the caller's to make.
        until = _clock() + (inference_end(deadline) - started) - HANDOFF_S
        work = asyncio.ensure_future(asyncio.to_thread(score, model, query, head, batch, until))
        waiter = asyncio.shield(work)

        def _done(task: asyncio.Future[list[float]]) -> None:
            # released when the inference ends, whether or not its caller still waits
            turns.release()
            if task.cancelled():
                return
            if (error := task.exception()) is None:
                chars = heads[len(task.result()) - 1]
                turns.rate[self.alias] = (loop.time() - started) / chars
                return
            # A shield whose caller left stops reading the inference (it drops its own
            # callback), so the error is read here and named, as nobody else will.
            if waiter.cancelled():
                log.warning(
                    "builtin:local:%s inference failed after its caller left (%r)",
                    self.alias,
                    error,
                )

        work.add_done_callback(_done)
        async with asyncio.timeout_at(deadline):
            with request_work.provider_wait():
                return await waiter


_RERANKERS: dict[str, LocalReranker] = {}


def reranker(alias: str) -> LocalReranker:
    """The process's reranker for `alias`, made on first use; `alias` is a pinned one."""
    found = _RERANKERS.get(alias)
    if found is None:
        found = _RERANKERS[alias] = LocalReranker(alias)
    return found
