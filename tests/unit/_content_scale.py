"""A feed of the generator's documents for `bench/content_scale_hosted.py`'s load, as a
loader (`bench/content_scale_loaders.py`) hands it its batches."""

from __future__ import annotations

from collections.abc import AsyncIterator

from bench import content_scale_corpus as corpus
from bench import content_scale_hosted as hosted


def generator_batches(spec: corpus.Spec, total: int, batch: int) -> hosted.Batches:
    """The generator's first `total` documents, `batch` at a time, those the load wants
    alone: a feed for `hosted.load_corpus` as a loader's (`content_scale_loaders`)."""

    async def batches(wanted: hosted.Wanted) -> AsyncIterator[hosted.Batch]:
        for docs in corpus.batches(spec, total, batch):
            if kept := [d for d in docs if wanted(d.index)]:
                yield hosted.generator_batch(kept)

    return batches
