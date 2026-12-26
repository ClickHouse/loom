# Speech-to-text output

Transcripts as speech-to-text services and meeting products write them, which
`tests/unit/test_transcript_recipes.py` reads and
`tests/integration/test_transcript_uploads.py` uploads. A JSON file is converted first by
its recipe in the
[transcript upload guide](../../../docs/guides/transcript-uploads.md#convert-a-services-output),
run as the guide prints it (`../transcript_files.py`).

- `ami-es2002b-whisper.json`, `ami-es2002b-whisper.vtt`: real output of a local Whisper
  model on four minutes of a recorded meeting, as written ([below](#the-real-output)).
- `zoom-recording.vtt`, `teams-recording.vtt`: real transcripts of two meeting
  recordings, as Zoom and Teams export them, cut to a few cues
  ([below](#the-meeting-exports)).
- `deepgram.json`: a pre-recorded result with `utterances=true` and diarization, after the
  response example of Deepgram's utterances documentation
  (https://developers.deepgram.com/docs/utterances): its field names, types and units,
  and its first word's times and score. The words are the opening of the Gettysburg
  Address (public domain), the text of that example.
- `assemblyai.json`: a transcript with speaker labels, after the response example and
  field tables of AssemblyAI's speaker diarization documentation
  (https://www.assemblyai.com/docs/speech-to-text/pre-recorded-audio/speaker-diarization):
  a letter for each speaker, times in milliseconds. The words are written for the file.
- `assemblyai-identified.json`: the same with speaker identification on, which that page
  also documents: each `speaker` is the name it found.
- `whisperx.json`: WhisperX's JSON after alignment and diarization, in the shape its
  aligner and diarizer write (`whisperx/alignment.py`, `whisperx/diarize.py`; it publishes
  no response example): `speaker` on each segment it labelled, a `score` on each aligned
  word, a number with no `score` and the times of the nearest aligned word, and a segment
  whose one word has no time. The words are written for the file.
- `whisperx.vtt`: the `.vtt` file WhisperX's subtitle writer (`whisperx/utils.py`) writes
  for the result in `whisperx.json`: `[SPEAKER_00]: ` before the text of each labelled
  cue, times without hours, and the segment whose word has no time at the segment's
  times.
- `zoom.vtt`: a Zoom meeting's transcript: numbered cues, times with hours, the speaker's
  name before the text, a cue with no name and two cues that overlap. Zoom's
  documentation calls the file a time-coded VTT and shows none, so this is the shape of
  the files the Zoom recording source reads (`../recording_store.py`).
- `teams.vtt`: a Teams transcript as the Microsoft Graph `callTranscript` content
  documentation returns it in `text/vtt`
  (https://learn.microsoft.com/en-us/graph/api/calltranscript-get): a voice span per cue,
  a space after each timing line as one of its examples has, and a cue with no voice span,
  as its example without speaker attribution prints one. Two cues overlap.
- `teams-beta.vtt`: a Teams transcript in the form of the `text/vtt` example on the beta
  version of that page
  (https://learn.microsoft.com/en-us/graph/api/calltranscript-get?view=graph-rest-beta),
  which writes each field of a time without leading zeros (`0:0:0.0 --> 0:0:5.320`), with
  a voice span per cue. The example has one cue; the others, past ten seconds and past a
  minute, are written in its form.
- `webvtt.vtt`: the parts of the WebVTT format (https://www.w3.org/TR/webvtt1/) that none
  of those examples shows: text after the header, a `STYLE` and a `NOTE` block, a cue
  identifier, cue settings, a voice span with a class, one without its end tag, inline
  tags, an entity, a timestamp tag, a cue of two lines and two cues that overlap.
- `meet.json`: a transcript as the Meet REST API serves it, after its reference
  (https://developers.google.com/workspace/meet/api/reference/rest/v2/conferenceRecords.transcripts),
  in the object the guide's Meet recipe reads: the transcript (`transcripts.get`), the
  conference's `participants` (`participants.list`) and the transcript's
  `transcriptEntries` (`transcripts.entries.list`). A participant of each kind the
  reference names speaks: a signed-in user, an anonymous one and a phone user, whose name
  is a partly hidden number. The times carry 0, 3, 6 and 9 decimals, as the API's JSON
  times may, and one entry starts before the one above it ends. The words, names, ids
  and the number are written for the file.

Google documents no `.vtt` file for Meet. A Meet transcript is a Google Docs file, which
the Drive source reads. The Meet REST API also serves its entries; `meet.json` holds them
with the transcript and its participants, as the guide's Meet recipe reads them.
The tests hold no real Meet transcript as Meet or Drive writes it under a licence they
can use: the real ones published under such a licence are text copied out of the Google
Docs file, which an upload reads as a document with no turns.

## The meeting exports

Each file keeps a run of cues of a published transcript byte for byte, with its header,
cue identifiers, times and line ends. Two things change: each person's name, and the
organisation Zoom shows beside it, is replaced by a neutral one, and the Teams cut drops
the line ends after its last cue.

- `zoom-recording.vtt`: cues 118 to 128 of the audio transcript of a Zoom cloud recording
  of a public working-group call, the file Zoom names
  `GMT<date>-<time>_Recording.transcript.vtt`
  (https://github.com/OpenChain-Project/SBOM-wg/blob/37ad1658413a957a9b3653ce8a0cac9e563136f8/meetings/20250423/GMT20250423-075139_Recording.transcript.vtt).
  Each cue is numbered and names its speaker as `Name (Organisation): `, the display name
  Zoom shows; three people speak. The repository that publishes it dedicates its content
  to the public domain under CC0 1.0 Universal
  (https://creativecommons.org/publicdomain/zero/1.0/).
- `teams-recording.vtt`: cues 215 to 222 of the transcript of a Teams meeting recording,
  the file a recording's transcript downloads as,
  `<meeting title>-<date>_<time>-Meeting Recording-en-US.vtt`
  (https://github.com/AdobeDocs/experience-manager-cloud-service.en/blob/050336ce63253eb9ca07c878cb4021f5d89913d9/help/forms/AEM%20Forms%20Implementation%20%26%20Team%20Enablement%20Session-20250722_213351-Meeting%20Recording-en-US.vtt).
  It names no speaker. Each cue has an identifier of a GUID and a part number (`-0`,
  `-1`, `-2` for a sentence cut over three cues), many cues hold two lines and every line
  ends in CRLF. The line ends after cue 222 are dropped, so the file ends with the last
  cue's text and no line end, as the whole export does. The repository that publishes it
  is under the MIT License (`THIRD_PARTY_NOTICES`). Nobody is named in these cues, so
  nothing is replaced.

Teams also exports a transcript as a `.docx` file, which an upload reads as a Word
document, not as a transcript, and the tests hold no such file.

## The real output

- **Audio.** The AMI Meeting Corpus (https://groups.inf.ed.ac.uk/ami/corpus/), meeting
  ES2002b, its headset mix `ES2002b.Mix-Headset.wav` (16 kHz, mono), seconds 1,200 to
  1,440. Four people speak in it, with 55 changes of speaker in the corpus's manual
  segments. The corpus is released under the Creative Commons Attribution 4.0
  International licence (https://creativecommons.org/licenses/by/4.0/,
  https://groups.inf.ed.ac.uk/ami/corpus/license.shtml).
- **Change from the source.** The files are a speech recognition model's transcript of
  that excerpt, with the model's errors, not the recording. Neither the audio nor the
  model is in the repository.
- **Cut.** The excerpt's 3,840,000 samples, from sample 19,200,000, copied as they are (no
  resampling, still 16-bit PCM) by Python's `wave` module:
  `python3 -c 'import wave; r = wave.open("ES2002b.Mix-Headset.wav"); r.setpos(1200 * 16000); w = wave.open("ES2002b-1200-1440.wav", "wb"); w.setparams(r.getparams()); w.writeframes(r.readframes(240 * 16000)); w.close()'`.
- **Model.** Whisper small, as the CTranslate2 conversion `Systran/faster-whisper-small`
  at revision `536b0662742c02347bc0e980a01041f333bce120` (MIT), run in 8-bit integers on
  CPU.
- **Command.** whisper-ctranslate2 0.5.9, on faster-whisper 1.2.1 and CTranslate2 4.9.4:
  `whisper-ctranslate2 ES2002b-1200-1440.wav --model_directory <model> --language en --word_timestamps True --output_format all --device cpu --compute_type int8 --threads 4`.
  The `.json` and `.vtt` files it wrote are kept byte for byte, renamed.
- **No speakers.** Its speaker diarization runs `pyannote/speaker-diarization-3.1`, a gated
  model that needs an access token and accepted terms, so the output names no speakers.
