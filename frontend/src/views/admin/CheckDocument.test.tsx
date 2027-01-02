import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AuditEntry } from "../../api";
import { listDocumentAudit } from "../../api/auditDocument";
import { ApiError } from "../../lib/errors";
import {
  ADDRESS_HELP,
  CheckDocument,
  FIRST_100,
  NONE,
  NOT_YET,
  REFUSED,
  WITHHELD,
  type CheckSource,
} from "./CheckDocument";

vi.mock("../../api/auditDocument", () => ({
  listDocumentAudit: vi.fn(async () => ({ rows: [] })),
}));

const RECORDING: CheckSource[] = [{ name: "board-calls", kind: "recording" }];
const KINDS = { "board-calls": "recording" };

const row = (ts: string, event_type: string, subject: Record<string, unknown>): AuditEntry => ({
  ts,
  event_type,
  actor: "worker:knowledge-source-retention",
  subject: JSON.stringify(subject),
  request_id: "",
});
const removed = (address: string, item_time: string, cause = "store_deleted") =>
  row("2026-12-02T02:00:00Z", "knowledge.document.removed", {
    address_hmac: address,
    item_time,
    item_type: "meeting_transcript",
    cause,
    pass_id: "p_7d1e40b2c9f1",
    source: "board-calls",
  });

function open(sources: CheckSource[] | null = RECORDING) {
  render(
    <CheckDocument open onOpenChange={() => undefined} org="acme" namespace="legal" sources={sources} kinds={KINDS} />,
  );
}

async function checkAddress(value: string) {
  await userEvent.type(screen.getByLabelText("Address or link"), value);
  await userEvent.click(screen.getByRole("button", { name: "Check" }));
}

afterEach(() => {
  cleanup();
  vi.mocked(listDocumentAudit).mockReset();
  vi.mocked(listDocumentAudit).mockResolvedValue({ rows: [] });
});

describe("CheckDocument by address", () => {
  it("prints the newest deletion's sentence, then each row", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: [
        row("2026-12-03T14:12:00Z", "knowledge.document.purged", {
          address_hmac: "h1",
          purge_cause: "store_deleted",
          pass_id: "p_9f2c41d07a3e",
        }),
        removed("h1", "2026-11-04T15:00:00"),
      ],
    });
    open();
    expect(screen.getByText(ADDRESS_HELP)).toBeInTheDocument();
    await checkAddress("https://drive.google.com/file/d/1AbC/view?usp=sharing");
    expect(
      await screen.findByText(/^Deleted for good after deletion at Zoom on Dec 3, 2026.*, pass p_9f2c41d07a3e\.$/),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(listDocumentAudit).toHaveBeenCalledWith(
      { org: "acme", namespace: "legal" },
      expect.objectContaining({ document: "https://drive.google.com/file/d/1AbC/view?usp=sharing", limit: 100 }),
    );
  });

  it("takes each purge's meeting facts from its own document's removal row", async () => {
    // A Slack link names a thread and its channel day; both were removed, then purged.
    const purged = (ts: string, address: string) =>
      row(ts, "knowledge.document.purged", { address_hmac: address, purge_cause: "retention", pass_id: "p_1" });
    const removal = (ts: string, address: string, item_type: string, item_time: string) =>
      row(ts, "knowledge.document.removed", {
        address_hmac: address,
        item_time,
        item_type,
        cause: "retention",
        pass_id: "p_0",
        source: "eng-chat",
      });
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: [
        purged("2026-12-03T14:12:00Z", "kT"),
        purged("2026-12-03T14:11:00Z", "kD"),
        removal("2026-12-02T02:01:00Z", "kD", "slack_channel_day", "2026-11-28T00:00:00"),
        removal("2026-12-02T02:00:00Z", "kT", "slack_thread", "2026-11-28T10:04:00"),
      ],
      document_hmacs: ["kT", "kD"],
      document_sha256s: ["hT", "hD"],
      document_sha256_of: { kT: "hT", kD: "hD" },
    });
    open();
    await checkAddress("https://acme.slack.com/archives/C0123ABCD/p1764324240000100");
    await screen.findByText(/^Deleted for good /);
    const items = screen.getAllByRole("listitem").map((li) => li.textContent ?? "");
    expect(items.map((t) => (t.includes("10:04 UTC") ? "thread" : t.includes("00:00 UTC") ? "day" : t))).toEqual([
      "thread",
      "day",
      "day",
      "thread",
    ]);
  });

  it("words one exclusion call by the list the matched hash is in", async () => {
    const call = {
      ...row("2026-12-03T14:12:00Z", "knowledge.source.exclude", {
        name: "board-calls",
        add: 1,
        remove: 1,
        address_hmacs: ["kX"],
        released_hmacs: ["kY"],
      }),
      actor: "human:ana@acme.com",
    };
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: [call],
      document_hmacs: ["kY"],
      document_sha256s: ["hY"],
    });
    open();
    await checkAddress("https://drive.google.com/file/d/2QrS/view");
    expect(await screen.findByText(/^Let back in on .* by ana@acme\.com\.$/)).toBeInTheDocument();
    // The timeline names the actor as the sentence does.
    expect(screen.getByRole("listitem")).toHaveTextContent(/ · Let back in · ana@acme\.com$/);
  });

  it("words an earlier server's exclusion call by its sha256 lists", async () => {
    const call = {
      ...row("2026-12-03T14:12:00Z", "knowledge.source.exclude", {
        name: "board-calls",
        add: 1,
        remove: 1,
        address_sha256s: ["hX"],
        released_sha256s: ["hY"],
      }),
      actor: "human:ana@acme.com",
    };
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: [call],
      document_hmacs: ["kY"],
      document_sha256s: ["hY"],
    });
    open();
    await checkAddress("https://drive.google.com/file/d/2QrS/view");
    expect(await screen.findByText(/^Let back in on .* by ana@acme\.com\.$/)).toBeInTheDocument();
  });

  it("says when nothing was recorded", async () => {
    open();
    await checkAddress("https://drive.google.com/file/d/1AbC/view");
    expect(await screen.findByText(NONE)).toBeInTheDocument();
  });

  // Fails when a check whose answer left deletion rows out (`documents_withheld`) reads as
  // no deletion recorded: a retirement's row, which the caller's labels may not admit, can
  // be the one that answers.
  it("says deletion rows were left out instead of no deletion", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({ rows: [], documents_withheld: true });
    open();
    await checkAddress("https://drive.google.com/file/d/1AbC/view");
    expect(await screen.findByText(WITHHELD)).toBeInTheDocument();
    expect(screen.queryByText(NONE)).toBeNull();
  });

  it("notes the rows left out under a verdict other rows answer", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: [
        {
          ...row("2026-12-03T14:12:00Z", "knowledge.delete", { namespace: "legal", source_uri: "docs://contract.pdf" }),
          actor: "human:ana@acme.com",
        },
      ],
      documents_withheld: true,
    });
    open();
    await checkAddress("docs://contract.pdf");
    expect(await screen.findByText(/^Deleted on .* by ana@acme\.com/)).toBeInTheDocument();
    expect(screen.getByText(WITHHELD)).toBeInTheDocument();
  });

  it("says the server can't check documents yet when it ignored the field", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({ rows: [removed("h1", "")], ignored_args: ["document"] });
    open();
    await checkAddress("docs://contract.pdf");
    expect(await screen.findByText(NOT_YET)).toBeInTheDocument();
    expect(screen.queryByText(/Deleted for good/)).toBeNull();
  });

  it("says only an admin can check when refused", async () => {
    vi.mocked(listDocumentAudit).mockRejectedValueOnce(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "Needs an admin." }),
    );
    open();
    await checkAddress("docs://contract.pdf");
    expect(await screen.findByText(REFUSED)).toBeInTheDocument();
  });

  it("answers a Zoom link with no rows by pointing to the meeting date", async () => {
    open();
    await checkAddress("https://acme.zoom.us/rec/share/abc");
    expect(await screen.findByText(/Zoom links can't be matched to a stored transcript\./)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Check by meeting date" }));
    expect(screen.getByLabelText("Meeting date (UTC)")).toBeInTheDocument();
  });

  // Fails when rows left out take the place of the meeting-link hint: no row names such a
  // link, so the rows left out could not have answered it.
  it("keeps the meeting-link hint first when deletion rows were left out", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({ rows: [], documents_withheld: true });
    open();
    await checkAddress("https://acme.zoom.us/rec/share/abc");
    const hint = await screen.findByText(/Zoom links can't be matched to a stored transcript\./);
    const note = screen.getByText(WITHHELD);
    expect(hint.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("CheckDocument by meeting date", () => {
  it("is offered only with a recording source", () => {
    open([{ name: "eng-chat", kind: "slack" }]);
    expect(screen.queryByRole("button", { name: "Meeting date" })).toBeNull();
    expect(screen.getByLabelText("Address or link")).toBeInTheDocument();
  });

  it("sends the source and the day, and prints a sentence per transcript", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: [removed("hA", "2026-11-04T15:00:00", "retention"), removed("hB", "2026-11-04T09:30:00", "retention")],
    });
    open();
    await userEvent.click(screen.getByRole("button", { name: "Meeting date" }));
    await userEvent.type(screen.getByLabelText("Meeting date (UTC)"), "2026-11-04");
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    const headings = await screen.findAllByRole("heading", { level: 3 });
    expect(headings.map((h) => h.textContent)).toEqual([
      "Meeting at Nov 4, 2026, 09:30 UTC",
      "Meeting at Nov 4, 2026, 15:00 UTC",
    ]);
    expect(listDocumentAudit).toHaveBeenCalledWith(
      { org: "acme", namespace: "legal" },
      expect.objectContaining({ document_source: "board-calls", document_day: "2026-11-04" }),
    );
  });

  it("joins a transcript's purge row to an earlier server's removal row of it", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: [
        row("2026-12-03T14:12:00Z", "knowledge.document.purged", {
          address_hmac: "kA",
          purge_cause: "retention",
          pass_id: "p_9f2c41d07a3e",
        }),
        row("2026-12-02T02:00:00Z", "knowledge.document.removed", {
          address_sha256: "hA",
          item_time: "2026-11-04T15:00:00",
          item_type: "meeting_transcript",
          cause: "retention",
          pass_id: "p_7d1e40b2c9f1",
          source: "board-calls",
        }),
      ],
      document_hmacs: ["kA"],
      document_sha256s: ["hA"],
      document_sha256_of: { kA: "hA" },
    });
    open();
    await userEvent.click(screen.getByRole("button", { name: "Meeting date" }));
    await userEvent.type(screen.getByLabelText("Meeting date (UTC)"), "2026-11-04");
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    const headings = await screen.findAllByRole("heading", { level: 3 });
    expect(headings.map((h) => h.textContent)).toEqual(["Meeting at Nov 4, 2026, 15:00 UTC"]);
    expect(screen.getByText(/pass p_9f2c41d07a3e\./)).toBeInTheDocument();
  });

  it("says deletion rows were left out instead of no deletion that day", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({ rows: [], documents_withheld: true });
    open();
    await userEvent.click(screen.getByRole("button", { name: "Meeting date" }));
    await userEvent.type(screen.getByLabelText("Meeting date (UTC)"), "2026-11-04");
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(WITHHELD)).toBeInTheDocument();
    expect(screen.queryByText(/No deletion recorded/)).toBeNull();
  });

  it("checks the day before asking", async () => {
    open();
    await userEvent.click(screen.getByRole("button", { name: "Meeting date" }));
    await userEvent.type(screen.getByLabelText("Meeting date (UTC)"), "2026-11-4");
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText("Enter the day as YYYY-MM-DD.")).toBeInTheDocument();
    expect(listDocumentAudit).not.toHaveBeenCalled();
  });

  it("says when it shows the first 100 transcripts", async () => {
    vi.mocked(listDocumentAudit).mockResolvedValueOnce({
      rows: Array.from({ length: 100 }, (_, i) => removed(`h${i}`, "2026-11-04T15:00:00", "retention")),
    });
    open();
    await userEvent.click(screen.getByRole("button", { name: "Meeting date" }));
    await userEvent.type(screen.getByLabelText("Meeting date (UTC)"), "2026-11-04");
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(screen.getByText(FIRST_100)).toBeInTheDocument());
  });
});
