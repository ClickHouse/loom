import { describe, expect, it } from "vitest";
import fixture from "./speakerPreview.fixture.json";
import { speakerRequestFromPreview, type SpeakerErasureChoices, type SpeakerPreview } from "./speakerErasure";

// The same fixture `tests/unit/test_speaker_request_builder.py` holds the Python SDK's builder to.
const answer = fixture.saved.answer as unknown as SpeakerPreview;
const choices: SpeakerErasureChoices = {
  identifiers: fixture.saved.request.identifiers,
  keepTitles: fixture.choices.keep_titles,
  includeNamingDecisions: fixture.choices.include_naming_decisions,
  retitleLater: fixture.choices.retitle_later,
  reference: fixture.choices.reference,
  requester: fixture.choices.requester,
};

describe("speakerRequestFromPreview", () => {
  it("builds the request the Python SDK builds from the same preview", () => {
    expect(speakerRequestFromPreview(answer, choices)).toEqual(fixture.request);
  });

  it("refuses a kept title the preview does not list", () => {
    expect(() => speakerRequestFromPreview(answer, { ...choices, keepTitles: ["eng/x"] })).toThrow(
      "keep_titles names no title of this preview: eng/x",
    );
  });
});
