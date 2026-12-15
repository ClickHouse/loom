import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DecisionOrigin, DecisionQuote } from "../api";
import { axeViolations } from "../test/axe";
import { DecisionDate, OriginBadge, QuoteLink, SaidBy, SourceGoneBanner } from "./DecisionTrust";

// Where a decision came from, who said its outcome and when, the link to the words, and the
// banner of a decision whose source document was removed.

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const MEETING: DecisionQuote = {
  text: "We ship the beta on Friday.",
  turn_id: 4,
  speaker: "Ben",
  offset_start_ms: 754_000,
  offset_end_ms: 760_000,
  said_at: "2026-11-03T14:12:00Z",
  permalink: "",
  recording_file: 1,
  recording_files: 1,
  offset_text: "12:34 into the recording",
  link: "https://zoom.us/rec/share/abc",
  link_kind: "recording",
  time_precision: "turn",
  section_window: "",
};

const quote = (over: Partial<DecisionQuote>): DecisionQuote => ({ ...MEETING, ...over });

describe("OriginBadge", () => {
  it.each<[DecisionOrigin, string]>([
    ["meeting", "From a meeting transcript"],
    ["chat", "From Slack"],
    ["document", "From a document"],
    ["recorded", "Recorded"],
  ])("names a %s decision's origin", (origin, words) => {
    render(<OriginBadge origin={origin} />);
    expect(screen.getByText(words)).toBeInTheDocument();
  });

  it("calls a chat decision Slack, never a thread", () => {
    const { container } = render(<OriginBadge origin="chat" />);
    expect(container.textContent).not.toMatch(/thread/i);
  });
});

describe("SaidBy", () => {
  it("says who said a meeting quote, where in the recording and when", () => {
    render(<SaidBy quote={MEETING} origin="meeting" />);
    expect(screen.getByText("Said by Ben · 12:34 into the recording · Nov 3, 2026, 14:12 UTC")).toBeInTheDocument();
  });

  it("prints a later recording file's offset as the server words it", () => {
    const later = quote({
      offset_start_ms: 5_000,
      said_at: "2026-11-03T14:20:00Z",
      recording_file: 2,
      recording_files: 2,
      offset_text: "0:05 into recording 2 of 2",
    });
    render(<SaidBy quote={later} origin="meeting" />);
    expect(screen.getByText("Said by Ben · 0:05 into recording 2 of 2 · Nov 3, 2026, 14:20 UTC")).toBeInTheDocument();
  });

  it("prints a Meet export's marker offset", () => {
    const marker = quote({
      offset_end_ms: null,
      recording_file: 0,
      recording_files: 0,
      offset_text: "12:34 into the meeting",
      time_precision: "marker",
      link: "https://drive.google.com/file/d/x",
      link_kind: "transcript",
    });
    render(<SaidBy quote={marker} origin="meeting" />);
    expect(screen.getByText("Said by Ben · 12:34 into the meeting · Nov 3, 2026, 14:12 UTC")).toBeInTheDocument();
  });

  it("says who wrote a chat quote and when, with no offset", () => {
    const chat = quote({
      speaker: "Ana",
      offset_start_ms: null,
      offset_end_ms: null,
      said_at: "2026-12-03T09:41:00Z",
      permalink: "https://acme.slack.com/archives/C1/p1",
      recording_file: 0,
      recording_files: 0,
      offset_text: "",
      link: "https://acme.slack.com/archives/C1/p1",
      link_kind: "chat",
    });
    render(<SaidBy quote={chat} origin="chat" />);
    expect(screen.getByText("Said by Ana · Dec 3, 2026, 09:41 UTC")).toBeInTheDocument();
  });

  it("names the section of a quote with no turn", () => {
    const unlocated = quote({
      turn_id: null,
      speaker: "",
      offset_start_ms: null,
      offset_end_ms: null,
      said_at: null,
      offset_text: "",
      time_precision: "section",
      section_window: "10:00–15:00",
    });
    render(<SaidBy quote={unlocated} origin="meeting" />);
    expect(screen.getByText("Said between 10:00 and 15:00 into the recording")).toBeInTheDocument();
  });

  it("prints no line for a quote with no turn and no window", () => {
    const unlocated = quote({
      turn_id: null,
      speaker: "",
      offset_start_ms: null,
      said_at: null,
      offset_text: "",
      time_precision: "section",
      section_window: "",
    });
    const { container } = render(<SaidBy quote={unlocated} origin="meeting" />);
    expect(container.textContent).not.toMatch(/Said/);
  });

  it("passes axe", async () => {
    const { container } = render(<SaidBy quote={MEETING} origin="meeting" />);
    expect(await axeViolations(container)).toEqual([]);
  });
});

describe("QuoteLink", () => {
  it("opens the recording, saying where to go in it", async () => {
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    render(<QuoteLink quote={MEETING} />);
    const button = screen.getByRole("button", { name: "Open recording" });
    expect(button).toHaveAccessibleName("Open recording");
    expect(button).toHaveAccessibleDescription("then go to 12:34");
    await userEvent.click(button);
    expect(open).toHaveBeenCalledWith(MEETING.link, "_blank", "noopener,noreferrer");
  });

  it("names the recording file of a meeting recorded in several", () => {
    const later = quote({ offset_start_ms: 5_000, recording_file: 2, recording_files: 2 });
    render(<QuoteLink quote={later} />);
    expect(screen.getByRole("button", { name: "Open recording" })).toHaveAccessibleDescription(
      "then go to 0:05 in recording 2 of 2",
    );
  });

  it("opens a Meet export's transcript, with no place to go", () => {
    const marker = quote({
      recording_file: 0,
      recording_files: 0,
      time_precision: "marker",
      link: "https://drive.google.com/file/d/x",
      link_kind: "transcript",
    });
    const { container } = render(<QuoteLink quote={marker} />);
    const button = screen.getByRole("button", { name: "Open transcript in Drive" });
    expect(button).not.toHaveAttribute("aria-describedby");
    expect(container.textContent).not.toMatch(/then go to/);
  });

  it("opens the transcript of a recording whose link is not kept, with no place to go", () => {
    // A recorded meeting whose recording link is off: the server links the transcript.
    const transcript = quote({ link: "https://drive.google.com/file/d/x", link_kind: "transcript" });
    const { container } = render(<QuoteLink quote={transcript} />);
    expect(screen.getByRole("button", { name: "Open transcript in Drive" })).not.toHaveAttribute("aria-describedby");
    expect(screen.queryByRole("button", { name: "Open recording" })).toBeNull();
    expect(container.textContent).not.toMatch(/then go to/);
  });

  it("opens a chat quote's message in Slack", () => {
    const chat = quote({
      offset_start_ms: null,
      recording_file: 0,
      recording_files: 0,
      link: "https://acme.slack.com/archives/C1/p1",
      link_kind: "chat",
    });
    render(<QuoteLink quote={chat} />);
    expect(screen.getByRole("button", { name: "Open in Slack" })).not.toHaveAttribute("aria-describedby");
  });

  it("shows no button without a link", () => {
    render(<QuoteLink quote={quote({ link: "", link_kind: "" })} />);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("never promises a position in the link's own words", () => {
    const { container } = render(<SaidBy quote={MEETING} origin="meeting" />);
    expect(container.textContent).not.toMatch(/into it/);
  });
});

describe("SourceGoneBanner", () => {
  it("says the source is gone and why the decision stays", async () => {
    const { container } = render(<SourceGoneBanner />);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Source gone: the document this decision was mined from was removed. A person stood behind the decision, so it stays.",
    );
    expect(await axeViolations(container)).toEqual([]);
  });
});

describe("DecisionDate", () => {
  // Fails when a meeting or chat decision reads as decided on the day it was mined, or a
  // recorded one reads as said.
  it.each<[DecisionOrigin | undefined, string]>([
    ["meeting", "Said Nov 3, 2026"],
    ["chat", "Said Nov 3, 2026"],
    ["document", "Decided Nov 3, 2026"],
    ["recorded", "Decided Nov 3, 2026"],
    // A server that predates origin: the date it serves is when the decision was recorded.
    [undefined, "Decided Nov 3, 2026"],
  ])("dates a %s decision as %s", (origin, text) => {
    render(<DecisionDate madeAt="2026-11-03T14:12:00Z" origin={origin} />);
    const time = screen.getByText(text);
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("dateTime", "2026-11-03T14:12:00.000Z");
  });

  it("takes the day in UTC, with the UTC time in its tooltip", async () => {
    render(<DecisionDate madeAt="2026-11-03T23:30:00Z" origin="meeting" />);
    await userEvent.hover(screen.getByText("Said Nov 3, 2026"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Nov 3, 2026, 23:30 UTC");
  });

  it("renders nothing for a time that does not parse", () => {
    const { container } = render(<DecisionDate madeAt="" origin="meeting" />);
    expect(container).toBeEmptyDOMElement();
  });

  it("passes axe", async () => {
    const { container } = render(<DecisionDate madeAt="2026-11-03T14:12:00Z" origin="meeting" />);
    expect(await axeViolations(container)).toEqual([]);
  });
});
