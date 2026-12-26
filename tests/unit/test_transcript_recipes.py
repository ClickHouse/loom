"""Speech-to-text output read as an upload: files in the shapes the services and Meet's
REST API document, a local Whisper model's real output of a recorded meeting and real Zoom
and Teams exports, each JSON one converted by the guide's recipe as printed
(docs/guides/transcript-uploads.md), then read by the upload parser. Pins each file's
turns, their speakers and the words reported below the threshold;
tests/fixtures/transcripts/README.md says where each file comes from.

A defect these fail on: a recipe that drops a field its service sends (a word's score, a
speaker's name), a cue whose voice tag, settings or tags reach the text, overlapping cues
out of order, a scored word of real output left unreported or reported wrongly, a real
export's cue identifier, organisation or line end misread, and a Meet entry timed from
anything but its transcript's start or named by anything but its participant's name.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from functools import cache
from typing import Any

import pytest

from server.knowledge.domain import transcript_upload as tu
from server.settings import Settings
from tests.fixtures import transcript_files as files

THRESHOLD = Settings.model_fields["knowledge_transcript_low_confidence"].default
WHISPER = "ami-es2002b-whisper"


def _converted(name: str) -> tu.Converted:
    filename, data = files.upload(name)
    c, _ = tu.convert(data, name=filename, media_type="", threshold=THRESHOLD)
    return c


def _turns(c: tu.Converted) -> list[tuple[str, int, int]]:
    """Each turn as its paragraph, start and end in ms."""
    return [
        (c.text[t.char_start : t.char_end], t.offset_start_ms, t.offset_end_ms)
        for t in c.turn_map.turns
    ]


def _spans(c: tu.Converted) -> list[tuple[str, float, int]]:
    """Each low-confidence report as the words it covers, its score and its offset."""
    return [(c.text[a:b], score, at) for a, b, score, at in c.turn_map.low_confidence]


# WhisperX's JSON and the `.vtt` it writes for the same result give the same turns and
# speakers. An alignment score is no recognition confidence: `launch` at 0.403 is no report.
WHISPERX = (
    [
        ("SPEAKER_00: We moved the launch to May.", 31, 1912),
        ("SPEAKER_01: It costs 300 more.", 2334, 3996),
        ("2027.", 4200, 4900),
    ],
    [],
)

DOCUMENTED = {
    "deepgram.json": (
        [
            ("Speaker 0: four score and seven years ago,", 419, 2650),
            ("Speaker 1: Our fathers brought forth a new nation.", 3010, 5425),
        ],
        # The lower score of two low words in a row, at the first one's start.
        [("four", 0.5821198, 419), ("brought forth", 0.3018, 3688)],
    ),
    "assemblyai.json": (
        [
            ("Speaker A: The pilot starts in March.", 250, 1890),
            ("Speaker B: Then Oslo hears first.", 2240, 3720),
        ],
        [("Oslo", 0.41, 2480)],
    ),
    "assemblyai-identified.json": (
        [
            ("Ana Ruiz: The pilot starts in March.", 250, 1890),
            ("Ben Ode: Then Oslo hears first.", 2240, 3720),
        ],
        [("Oslo", 0.41, 2480)],
    ),
    "whisperx.json": WHISPERX,
    "whisperx.vtt": WHISPERX,
    "zoom.vtt": (
        [
            ("Ana Ruiz: The vendor sent the revised quote this morning.", 1110, 4380),
            ("Ben Ode: Is it under the cap?", 4900, 6020),
            ("Okay.", 5700, 6400),
            ("Ana Ruiz: Yes, by about four percent.", 6500, 9950),
        ],
        [],
    ),
    "teams.vtt": (
        [
            ("Ana Ruiz: Hello, thanks for joining.", 1500, 4000),
            ("Ben Ode: Glad to be here.", 4000, 7200),
            ("Ana Ruiz: The budget comes first.", 6800, 8100),
            ("Sure.", 8400, 9000),
        ],
        [],
    ),
    # Times with unpadded fields, as the beta version of the Graph page writes them.
    "teams-beta.vtt": (
        [
            ("Ana Ruiz: Hello, thanks for joining.", 0, 5320),
            ("Ben Ode: Glad to be here.", 5320, 12_400),
            ("Ana Ruiz: The budget comes first.", 62_500, 68_000),
        ],
        [],
    ),
    "webvtt.vtt": (
        [
            ("Ana Ruiz: We keep the cache & the index.", 1000, 4000),
            ("Ben Ode: Both of them?", 3500, 5000),
            ("Agreed for one more quarter.", 5200, 7000),
        ],
        [],
    ),
    # Times from the transcript's start; two entries of one participant in a row are one
    # turn, and an entry that starts before the one above it ends follows it.
    "meet.json": (
        [
            (
                "Ana Ruiz: Thanks for joining. The vendor sent the revised quote this "
                "morning. It is under the cap.",
                1130,
                7880,
            ),
            ("Ben Ode: By how much?", 7753, 9000),
            ("Ana Ruiz: About four percent.", 9480, 10_890),
            ("+1 555-***-**42: Sorry, I joined late. Could you repeat the total?", 16_003, 18_380),
        ],
        [],
    ),
}


# Real exports, which give no confidence. Zoom's speaker is the display name with its
# organisation, and cues of one speaker in a row are one turn. A Teams recording's
# transcript names no speaker, so its cues are one turn: a sentence cut over the cues
# `-0`, `-1` and `-2` and a cue's two lines join with single spaces.
EXPORTS = {
    "zoom-recording.vtt": (
        [
            (
                "Ana Ruiz (Example Corporation): Yes, thank you. I agree with your opinion. "
                "You are salt. Yes, we should. device, spom document quality guide. "
                "Yes, I agree. Thank you.",
                1_244_980,
                1_259_149,
            ),
            (
                "Ben Ode (Example Project): I don't know if everybody else, you know, thinks "
                "this way, but I think this is not just my my thinking.",
                1_261_920,
                1_267_440,
            ),
            ("Chen Li (Example Labs): Hello!", 1_272_720, 1_273_660),
            ("Ana Ruiz (Example Corporation): Yes.", 1_275_770, 1_276_170),
            (
                "Chen Li (Example Labs): Hi, hi! So I also wanted to suggest one thing. So "
                "what about adding one more topic there? Why, good quality S bomb matters and "
                "how it can help. And what are the standards of good quality? S. Bombs. "
                "Kind of.",
                1_276_170,
                1_294_850,
            ),
            (
                "Ana Ruiz (Example Corporation): Yes, sorry. I missed to implement.",
                1_297_240,
                1_302_219,
            ),
        ],
        [],
    ),
    "teams-recording.vtt": (
        [
            (
                "So what are these? So let's go back to the actual form. Here we have these "
                "three fields. So what we can do is that if we think that there are in "
                "majority of the cases three children is the norm, then the minimum "
                "repetitions we can set as one and maximum repetitions we can set as 3. So "
                "what does this do? It adds an add button and then delete button.",
                826_720,
                850_840,
            )
        ],
        [],
    ),
}


CASES = {**DOCUMENTED, **EXPORTS}


@pytest.mark.parametrize("name", list(CASES))
def test_a_documented_or_exported_file_keeps_its_turns_speakers_and_low_words(
    name: str,
) -> None:
    turns, spans = CASES[name]
    c = _converted(name)
    assert _turns(c) == turns
    assert _spans(c) == spans
    assert c.turn_map.confidence_available == bool(spans)
    assert c.blank == 0


@cache
def _whisper() -> dict[str, Any]:
    return dict(json.loads((files.DIR / f"{WHISPER}.json").read_bytes()))


def test_every_output_has_a_case() -> None:
    on_disk = sorted(p.name for p in files.DIR.iterdir() if p.suffix in {".json", ".vtt"})
    assert on_disk == sorted(files.OUTPUTS)
    assert on_disk == sorted([*CASES, f"{WHISPER}.json", f"{WHISPER}.vtt"])


def test_meet_turns_are_said_at_their_entries_utc_start_by_their_participants() -> None:
    # The entries' times carry 0, 3, 6 and 9 decimals, as the API writes a time. Each
    # speaker is the participant of that name: a phone user, an anonymous one and a
    # signed-in one, as the conference lists them.
    c = _converted("meet.json")
    turns, people = c.turn_map.turns, c.turn_map.participants
    assert c.turn_map.recording_start == datetime(2026, 3, 2, 9, 30, 4, 120_000, tzinfo=UTC)
    assert [t.said_at for t in turns] == [
        datetime(2026, 3, 2, 9, 30, 5, 250_000, tzinfo=UTC),
        datetime(2026, 3, 2, 9, 30, 11, 873_000, tzinfo=UTC),
        datetime(2026, 3, 2, 9, 30, 13, 600_000, tzinfo=UTC),
        datetime(2026, 3, 2, 9, 30, 20, 123_000, tzinfo=UTC),
    ]
    assert [p.name for p in people] == ["+1 555-***-**42", "Ben Ode", "Ana Ruiz"]
    assert [t.speaker_ref for t in turns] == [2, 1, 2, 0]
    assert [people[t.speaker_ref].name for t in turns] == [t.speaker for t in turns]


def test_the_teams_export_keeps_its_line_ends() -> None:
    # Every line ends in CRLF and the last cue in none, as the export is written; a
    # checkout that converted them would test a file Teams never writes.
    data = (files.DIR / "teams-recording.vtt").read_bytes()
    assert data.count(b"\r\n") == data.count(b"\n") > 0
    assert not data.endswith(b"\n")


def test_real_whisper_json_reports_each_word_below_the_threshold_and_no_other() -> None:
    words = [w for s in _whisper()["segments"] for w in s["words"]]
    low = [w for w in words if w["probability"] < THRESHOLD]
    c = _converted(f"{WHISPER}.json")
    spans = _spans(c)
    # Words in a row are one report: its words, in order, are the low words.
    assert [word for text, _, _ in spans for word in text.split()] == [
        w["word"].strip() for w in low
    ]
    # Each report carries the lowest score of its words, at its first word's start.
    rest = iter(low)
    for text, score, offset_ms in spans:
        covered = [next(rest) for _ in text.split()]
        lowest = min(w["probability"] for w in covered)
        assert (score, offset_ms) == (lowest, round(covered[0]["start"] * 1000))
    assert (len(words), len(low), len(spans)) == (661, 116, 93)
    # No speaker names: one turn over the whole excerpt, scored as its words' mean.
    (turn,) = c.turn_map.turns
    assert (turn.speaker, turn.offset_start_ms, turn.offset_end_ms) == ("", 0, 239_980)
    assert turn.asr_confidence == pytest.approx(sum(w["probability"] for w in words) / len(words))


def test_the_guide_states_the_real_whisper_counts() -> None:
    segments = _whisper()["segments"]
    words = [w for s in segments for w in s["words"]]
    below = sum(w["probability"] < THRESHOLD for w in words)
    first = sum(s["words"][0]["probability"] < THRESHOLD for s in segments)
    under = sum(w["probability"] < 0.3 for w in words)
    # "about one in six", "one in fifteen" and "most of its segments", as the guide says
    assert (round(len(words) / below), round(len(words) / under)) == (6, 15)
    assert first * 2 > len(segments)
    guide = " ".join(files.GUIDE.read_text(encoding="utf-8").split())
    assert (
        f"scores {below} of its {len(words)} words below {THRESHOLD}, about one word in six. "
        f"Of those, {first} are the first word of a segment, so at {THRESHOLD} most of its "
        f"{len(segments)} segments open with a report. A threshold of 0.3 reports {under} "
        "words, about one in fifteen."
    ) in guide


def test_real_whisper_vtt_reads_every_cue_as_one_unnamed_turn() -> None:
    raw = (files.DIR / f"{WHISPER}.vtt").read_text(encoding="utf-8")
    cues = re.findall(r"^\d\d:\d\d\.\d{3} --> .*\n(.+)$", raw, re.MULTILINE)
    c = _converted(f"{WHISPER}.vtt")
    assert (c.turns, c.blank) == (59, 0)
    assert _turns(c) == [(" ".join(cues), 0, 239_980)]
    assert not c.turn_map.confidence_available
    # The same words as the JSON written in the same run.
    said = " ".join(s["text"].strip() for s in _whisper()["segments"])
    assert c.text.endswith(said)
