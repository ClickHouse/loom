"""The transcript artifact from a model process's words, regions and speakers: the
hallucination guard, speakers per word, turns in Loom's transcript upload form,
what the transcript lost, and the artifact. Pure, in the service process."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

from loom_extractor.artifact import Artifact, Coverage
from loom_extractor.stt.decode import Probe
from loom_extractor.stt.model import RawWord, Region, SpeakerSegment
from loom_extractor.stt.options import JobOptions
from loom_extractor.stt.profiles import FormatCaps

PARSER = "loom-transcriber"
REPEAT_MIN = 5  # an n-gram (n = 1..4) said this many times in a row is a loop
KEEP_REPEATS = 2  # a loop keeps its first two times
MAX_NGRAM = 4
TURN_GAP_S = 1.0
TURN_MAX_S = 60.0
NEAREST_S = 1.0  # a word in no speaker's segment takes one at most this far away
# The upload form's bounds (server/knowledge/domain/transcript_upload.py), which a test holds
# equal: a transcript past MAX_TURNS is refused, never cut.
MAX_TURNS = 50_000
MAX_WORDS_PER_TURN = 5_000
LOST = ("speakers", "word_times", "word_confidence", "visual")
_WORD = re.compile(r"[\w']+")


def normalize(text: str) -> str:
    """A word as compared: lower case, punctuation dropped."""
    return "".join(_WORD.findall(text.lower()))


def _in_regions(word: RawWord, regions: Sequence[Region], pad_s: float) -> bool:
    return any(r.start - pad_s <= word.start <= r.end + pad_s for r in regions)


def _repeats(keys: Sequence[str], at: int, n: int) -> int:
    """How many times the n-gram at `at` is said in a row from there."""
    gram = keys[at : at + n]
    count = 1
    while keys[at + count * n : at + (count + 1) * n] == gram:
        count += 1
    return count


def guard(
    words: Sequence[RawWord], regions: Sequence[Region], *, pad_s: float = 0.2
) -> tuple[list[RawWord], int]:
    """The words a recognizer heard rather than made up, and how many were dropped:
    each starting outside every speech region (with `pad_s`) is dropped, and a loop
    (an n-gram said REPEAT_MIN times or more in a row) keeps its first KEEP_REPEATS."""
    voiced = [w for w in words if _in_regions(w, regions, pad_s)]
    keys = [normalize(w.text) for w in voiced]
    kept: list[RawWord] = []
    at = 0
    while at < len(voiced):
        for n in range(1, MAX_NGRAM + 1):
            count = _repeats(keys, at, n) if at + n <= len(keys) else 1
            if count >= REPEAT_MIN:
                kept += voiced[at : at + KEEP_REPEATS * n]
                at += count * n
                break
        else:
            kept.append(voiced[at])
            at += 1
    return kept, len(words) - len(kept)


def confidence(word: RawWord) -> float | None:
    """The word's probability from its mean log-probability, in [0, 1]; None for a
    word with no letter or digit, which no listener can check."""
    if word.logprob is None or not any(c.isalnum() for c in word.text):
        return None
    return min(1.0, max(0.0, math.exp(word.logprob)))


def assign_speakers(words: Sequence[RawWord], found: Sequence[SpeakerSegment]) -> list[int | None]:
    """Each word's speaker: the segment overlapping it most, else the nearest within
    NEAREST_S, else the previous word's."""
    out: list[int | None] = []
    for w in words:
        best: tuple[float, int] | None = None
        for s in found:
            overlap = min(w.end, s.end) - max(w.start, s.start)
            if overlap > 0 and (best is None or overlap > best[0]):
                best = (overlap, s.cluster)
        if best is None:
            near = min(found, key=lambda s: max(s.start - w.end, w.start - s.end), default=None)
            if near is not None and max(near.start - w.end, w.start - near.end) <= NEAREST_S:
                best = (0.0, near.cluster)
        out.append(best[1] if best else (out[-1] if out else None))
    return out


def _turn(words: Sequence[RawWord], label: str) -> dict[str, Any]:
    scores = [confidence(w) for w in words]
    scored = [s for s in scores if s is not None]
    return {
        "speaker": label,
        "start": words[0].start,
        "end": max(w.end for w in words),
        "text": " ".join(w.text for w in words),
        "confidence": round(sum(scored) / len(scored), 3) if scored else None,
        "words": [
            {
                "text": w.text,
                "start": w.start if w.timed else None,
                "confidence": None if s is None else round(s, 3),
            }
            for w, s in zip(words, scores, strict=True)
        ],
    }


def turns(
    words: Sequence[RawWord], speakers: Sequence[int | None], *, diarize: bool
) -> list[dict[str, Any]]:
    """The upload form's turns: a new turn at a speaker change, a gap over TURN_GAP_S,
    TURN_MAX_S or MAX_WORDS_PER_TURN words. A diarized speaker is labelled
    "Speaker N" by first appearance; without diarization every label is ''."""
    labels: dict[int | None, str] = {}
    out: list[dict[str, Any]] = []
    run: list[RawWord] = []
    current: int | None = None
    for w, who in zip(words, speakers, strict=True):
        if run and (
            who != current
            or w.start - run[-1].end > TURN_GAP_S
            or w.end - run[0].start > TURN_MAX_S
            or len(run) >= MAX_WORDS_PER_TURN
        ):
            out.append(_turn(run, labels.get(current, "")))
            run = []
        if diarize and who is not None:
            labels.setdefault(who, f"Speaker {len(labels) + 1}")
        current = who
        run.append(w)
    if run:
        out.append(_turn(run, labels.get(current, "")))
    return out


def lost_of(
    fmt: str,
    probe: Probe,
    caps: FormatCaps,
    *,
    diarize: bool,
    speakers: int,
    words: Sequence[RawWord],
) -> tuple[str, ...]:
    """What the transcript cannot serve: `speakers` without diarization or with fewer
    than two speakers found, `word_times` when a word is untimed, `word_confidence`
    when no word is scored, and `visual` for a video, whose pictures are never read."""
    lost = {
        "speakers": not (caps.speakers and diarize) or speakers < 2,
        "word_times": not caps.word_times or not all(w.timed for w in words),
        "word_confidence": not caps.word_confidence or all(confidence(w) is None for w in words),
        "visual": fmt == "video" or probe.video_streams > 0,
    }
    return tuple(k for k in LOST if lost[k])


def artifact(
    fmt: str,
    transcript_turns: Sequence[dict[str, Any]],
    *,
    seconds: float,
    speech_seconds: float,
    lost: Sequence[str],
    caps: FormatCaps,
    opts: JobOptions,
    dropped: int,
    speakers: int,
) -> Artifact:
    """The artifact: no blocks, the turns in `transcript`, and coverage in seconds,
    where total and extracted are both the decoded length rounded up."""
    decoded = math.ceil(seconds)
    return Artifact(
        format=fmt,
        parser=PARSER,
        parser_version=f"1+{caps.profile}+{caps.backend}+{caps.model}",
        blocks=(),
        coverage=Coverage(unit="seconds", total=decoded, extracted=decoded, lost=tuple(lost)),
        options={"language": opts.language, "diarize": opts.diarize},
        attrs={
            "speech_seconds": round(speech_seconds),
            "speakers": speakers,
            "repeats_dropped": dropped,
        },
        transcript={"turns": list(transcript_turns)},
    )
