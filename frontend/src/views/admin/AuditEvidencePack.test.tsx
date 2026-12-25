/** Audit log → Evidence pack: Check plans the pack the form names and shows its window and
 *  sizes; Export writes the stream the plan names into the file, chunk by chunk; any change
 *  to the form clears the estimate, and a refusal or a cut stream says what happened. */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  compliancePack,
  compliancePlan,
  type ComplianceExportInput,
  type ComplianceExportOutput,
} from "../../api/compliance";
import { ApiError } from "../../lib/errors";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import { openFileSink, SinkTooLarge, type FileSink } from "../../lib/fileSink";
import { AuditEvidencePack, ESTIMATING, INCOMPLETE, NOT_OPENED } from "./AuditEvidencePack";

vi.mock("../../api/compliance", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/compliance")>()),
  compliancePlan: vi.fn(),
  compliancePack: vi.fn(),
}));

vi.mock("../../lib/fileSink", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../lib/fileSink")>()),
  openFileSink: vi.fn(),
}));

const plan = (body: ComplianceExportInput): ComplianceExportOutput => ({
  org: "acme",
  since: body.since,
  until: body.until,
  role: "org_admin",
  scope: "caller_reach",
  scope_statement: "This pack holds what an org admin's own reads return for the window.",
  sections: [
    { section: "audit", bytes: 4096 },
    { section: "reads_summary", bytes: 2 * 1024 * 1024 },
    { section: "erasures", bytes: 512 },
    { section: "canaries", bytes: 0 },
  ],
  estimated_bytes: 4096 + 2 * 1024 * 1024 + 512,
  max_bytes: 2 * 1024 ** 3,
  key_id: "ak-1",
  stream: { path: "/v1/compliance/pack", body },
});

/** Check answers the plan of what it was sent. */
function answering() {
  vi.mocked(compliancePlan).mockImplementation(async (input) => plan({ ...input }));
}

/** A sink that keeps each chunk it was handed. */
function recordingSink(): { sink: FileSink; chunks: Uint8Array[]; closed: () => boolean; aborted: () => boolean } {
  const chunks: Uint8Array[] = [];
  let written = 0;
  let closed = false;
  let aborted = false;
  const sink: FileSink = {
    get written() {
      return written;
    },
    async write(chunk) {
      chunks.push(chunk);
      written += chunk.byteLength;
    },
    async close() {
      closed = true;
    },
    async abort() {
      aborted = true;
    },
  };
  return { sink, chunks, closed: () => closed, aborted: () => aborted };
}

/** The 22-byte end-of-central-directory record a whole pack ends in. */
const END_RECORD = new Uint8Array([0x50, 0x4b, 0x05, 0x06, ...new Array<number>(18).fill(0)]);

function streamOf(chunks: Uint8Array[], fail = false): Response {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const c of chunks) controller.enqueue(c);
      if (fail) controller.error(new TypeError("network error"));
      else controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "content-type": "application/zip" } });
}

const setDay = (label: "From" | "To", day: string) =>
  fireEvent.change(within(screen.getByRole("group", { name: "Window" })).getByLabelText(label), {
    target: { value: day },
  });

const check = () => userEvent.click(screen.getByRole("button", { name: "Check" }));
const exportButton = () => screen.getByRole("button", { name: "Export evidence pack" });

beforeEach(() => answering());
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Evidence pack: Check", () => {
  it("sends no sections for every section, without the read rows, and shows the estimate", async () => {
    render(<AuditEvidencePack org="acme" />);
    setDay("From", "2026-01-01");
    setDay("To", "2026-01-31");
    expect(exportButton()).toBeDisabled();
    await check();
    // The server's default is every section it knows: a replica of an older build, which
    // refuses a section it does not know, answers the default Check as well.
    expect(vi.mocked(compliancePlan).mock.calls[0][0]).toEqual({
      org: "acme",
      since: "2026-01-01T00:00:00.000Z",
      until: "2026-02-01T00:00:00.000Z",
      read_rows: false,
    });
    const estimate = await screen.findByRole("region", { name: "Estimate" });
    expect(estimate).toHaveTextContent("From 1 Jan 2026 00:00 UTC to 1 Feb 2026 00:00 UTC, the end excluded.");
    expect(estimate).toHaveTextContent("Read receipts, summarized by day: about 2.0 MiB");
    expect(estimate).toHaveTextContent("of at most 2.0 GiB");
    expect(exportButton()).toBeEnabled();
  });

  it("shows Estimating while it waits, and Cancel aborts it with no estimate", async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(compliancePlan).mockImplementationOnce(
      (_, s) =>
        new Promise((_, reject) => {
          signal = s;
          s.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        }),
    );
    render(<AuditEvidencePack org="acme" />);
    await check();
    expect(screen.getByText(ESTIMATING)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    expect(exportButton()).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(signal?.aborted).toBe(true);
    expect(screen.queryByText(ESTIMATING)).toBeNull();
    expect(screen.queryByRole("region", { name: "Estimate" })).toBeNull();
    expect(exportButton()).toBeDisabled();
  });

  it("clears the estimate when the window, a section or the read rows change", async () => {
    render(<AuditEvidencePack org="acme" />);
    const changes = [
      () => setDay("From", "2026-01-02"),
      () => userEvent.click(screen.getByRole("checkbox", { name: "Erasures" })),
      () => userEvent.click(screen.getByRole("switch", { name: "Include read-audit rows" })),
    ];
    for (const change of changes) {
      await check();
      await screen.findByRole("region", { name: "Estimate" });
      expect(exportButton()).toBeEnabled();
      await act(async () => {
        await change();
      });
      expect(screen.queryByRole("region", { name: "Estimate" })).toBeNull();
      expect(exportButton()).toBeDisabled();
    }
    await check();
    const last = vi.mocked(compliancePlan).mock.calls.at(-1)?.[0];
    expect(last?.read_rows).toBe(true);
    expect(last?.sections).toEqual([
      "audit",
      "reads_summary",
      "grants",
      "bots",
      "credentials",
      "governance",
      "residency",
      "canaries",
    ]);
  });

  it("shows the upgrade line while the servers roll out", async () => {
    vi.mocked(compliancePlan).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } }),
    );
    render(<AuditEvidencePack org="acme" />);
    await check();
    expect(await screen.findByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
  });

  it("reports a lost connection during Check as a failed read", async () => {
    vi.mocked(compliancePlan).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    render(<AuditEvidencePack org="acme" />);
    await check();
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Lost connection to Loom\.$/);
  });

  it("shows another refusal with its request id", async () => {
    vi.mocked(compliancePlan).mockRejectedValueOnce(
      new ApiError({
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "The audit section could not be read; no pack was exported.",
        requestId: "req-9",
        detail: { reason: "evidence_unavailable", section: "audit" },
      }),
    );
    render(<AuditEvidencePack org="acme" />);
    await check();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Loom didn't answer: The audit section could not be read");
    expect(alert).toHaveTextContent("Request id req-9.");
  });

  it("shows each file's size for a pack too large", async () => {
    vi.mocked(compliancePlan).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "The pack would be about 3.0 GiB, over compliance_export_max_bytes (2.0 GiB).",
        detail: { reason: "pack_too_large", sections: { audit: 3 * 1024 ** 3 }, max_bytes: 2 * 1024 ** 3 },
      }),
    );
    render(<AuditEvidencePack org="acme" />);
    await check();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Audit log: about 3.0 GiB");
    expect(alert).not.toHaveTextContent(String(3 * 1024 ** 3));
  });
});

describe("Evidence pack: Export", () => {
  it("posts the plan's body to the pack route and writes each chunk as it arrives", async () => {
    const { sink, chunks, closed } = recordingSink();
    vi.mocked(openFileSink).mockResolvedValueOnce(sink);
    const parts = [
      new Uint8Array([0x50, 0x4b]),
      new Uint8Array(1000),
      END_RECORD.subarray(0, 10),
      END_RECORD.subarray(10),
    ];
    vi.mocked(compliancePack).mockResolvedValueOnce(streamOf(parts));
    render(<AuditEvidencePack org="acme" />);
    await check();
    await screen.findByRole("region", { name: "Estimate" });
    await userEvent.click(exportButton());
    await waitFor(() => expect(closed()).toBe(true));
    const sent = vi.mocked(compliancePack).mock.calls[0][0];
    expect(sent.stream.path).toBe("/v1/compliance/pack");
    expect(sent.stream.body).toEqual(vi.mocked(compliancePlan).mock.calls[0][0]);
    expect(chunks.map((c) => c.byteLength)).toEqual([2, 1000, 10, 12]);
    expect(vi.mocked(openFileSink).mock.calls[0][0]).toMatch(/^evidence-acme-\d{8}-\d{8}\.zip$/);
    expect(await screen.findByText(/^Wrote evidence-acme-/)).toBeInTheDocument();
  });

  // Fails when an export that lost its connection before the answer reads as a failed read:
  // the export may have started on the server, its audit row written and the org's lease held.
  it("keeps the write warning for an export that lost its connection before the answer", async () => {
    const { sink, closed, aborted } = recordingSink();
    vi.mocked(openFileSink).mockResolvedValueOnce(sink);
    vi.mocked(compliancePack).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    render(<AuditEvidencePack org="acme" />);
    await check();
    await screen.findByRole("region", { name: "Estimate" });
    await userEvent.click(exportButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(/may still have committed/);
    expect(aborted()).toBe(true);
    expect(closed()).toBe(false);
  });

  it("shows an export refusal with its request id", async () => {
    const { sink } = recordingSink();
    vi.mocked(openFileSink).mockResolvedValueOnce(sink);
    vi.mocked(compliancePack).mockRejectedValueOnce(
      new ApiError({
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "The pack could not be built.",
        requestId: "req-7",
      }),
    );
    render(<AuditEvidencePack org="acme" />);
    await check();
    await screen.findByRole("region", { name: "Estimate" });
    await userEvent.click(exportButton());
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The pack could not be built.");
    expect(alert).toHaveTextContent("Request id req-7.");
  });

  it("says a stream cut short left an incomplete file, and discards it", async () => {
    const { sink, closed, aborted } = recordingSink();
    vi.mocked(openFileSink).mockResolvedValueOnce(sink);
    vi.mocked(compliancePack).mockResolvedValueOnce(streamOf([new Uint8Array(10)], true));
    render(<AuditEvidencePack org="acme" />);
    await check();
    await screen.findByRole("region", { name: "Estimate" });
    await userEvent.click(exportButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(INCOMPLETE);
    expect(aborted()).toBe(true);
    expect(closed()).toBe(false);
  });

  it("says a stream that ended cleanly but short left an incomplete file, and discards it", async () => {
    // A proxy may end a cut stream as if it were whole: no error, and no end record.
    const { sink, closed, aborted } = recordingSink();
    vi.mocked(openFileSink).mockResolvedValueOnce(sink);
    vi.mocked(compliancePack).mockResolvedValueOnce(streamOf([new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0, 0])]));
    render(<AuditEvidencePack org="acme" />);
    await check();
    await screen.findByRole("region", { name: "Estimate" });
    await userEvent.click(exportButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(INCOMPLETE);
    expect(aborted()).toBe(true);
    expect(closed()).toBe(false);
    expect(screen.queryByText(/^Wrote /)).toBeNull();
  });

  it("ends the request when the file cannot take the pack, and names the CLI command", async () => {
    // Without a save picker the buffer stops at its limit; the server is still sending.
    const { sink, aborted } = recordingSink();
    sink.write = async () => {
      throw new SinkTooLarge("loom compliance export --org acme --from 2026-01-01 --to 2026-01-31");
    };
    vi.mocked(openFileSink).mockResolvedValueOnce(sink);
    let signal: AbortSignal | undefined;
    vi.mocked(compliancePack).mockImplementationOnce(async (_, s) => {
      signal = s;
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new Uint8Array(10));
        },
      });
      return new Response(body, { status: 200, headers: { "content-type": "application/zip" } });
    });
    render(<AuditEvidencePack org="acme" />);
    setDay("From", "2026-01-01");
    setDay("To", "2026-01-31");
    await check();
    await screen.findByRole("region", { name: "Estimate" });
    await userEvent.click(exportButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "run loom compliance export --org acme --from 2026-01-01 --to 2026-01-31",
    );
    expect(signal?.aborted).toBe(true);
    expect(aborted()).toBe(true);
  });

  it("says a file that cannot be opened was not written, and sends nothing", async () => {
    // A save picker's file can refuse a writer, as a file another program locked does.
    vi.mocked(openFileSink).mockRejectedValueOnce(new DOMException("locked", "NoModificationAllowedError"));
    render(<AuditEvidencePack org="acme" />);
    setDay("From", "2026-01-01");
    setDay("To", "2026-01-31");
    await check();
    await screen.findByRole("region", { name: "Estimate" });
    await userEvent.click(exportButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      `${NOT_OPENED} Choose another file, or run loom compliance export --org acme --from 2026-01-01 --to 2026-01-31`,
    );
    expect(compliancePack).not.toHaveBeenCalled();
    expect(exportButton()).toBeEnabled();
  });

  it("names the org, the sections left out and the read rows in the CLI command", async () => {
    // A platform admin exporting another org: the command must not fall back to the token's org.
    vi.mocked(openFileSink).mockRejectedValueOnce(new DOMException("locked", "NoModificationAllowedError"));
    vi.mocked(compliancePlan).mockImplementationOnce(async (input) => ({
      ...plan({ ...input }),
      org: "globex",
      sections: [
        { section: "audit", bytes: 4096 },
        { section: "reads", bytes: 8192 },
      ],
    }));
    render(<AuditEvidencePack org="globex" />);
    setDay("From", "2026-01-01");
    setDay("To", "2026-01-31");
    await userEvent.click(screen.getByRole("checkbox", { name: "Read receipts, summarized by day" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Erasures" }));
    for (const name of [
      "Grants",
      "Bots and delegations",
      "Credentials",
      "Sources, retention and legal holds",
      "Where the data is kept",
      "Security canary checks",
    ]) {
      await userEvent.click(screen.getByRole("checkbox", { name }));
    }
    await userEvent.click(screen.getByRole("switch", { name: "Include read-audit rows" }));
    await check();
    const estimate = await screen.findByRole("region", { name: "Estimate" });
    expect(estimate).toHaveTextContent("Audit log: about 4 KiB");
    expect(estimate).toHaveTextContent("Read receipts, one per line: about 8 KiB");
    await userEvent.click(exportButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "run loom compliance export --org globex --from 2026-01-01 --to 2026-01-31 --sections audit --read-rows",
    );
  });

  it("keeps the window fixed while a download runs", async () => {
    const { sink } = recordingSink();
    vi.mocked(openFileSink).mockResolvedValueOnce(sink);
    vi.mocked(compliancePack).mockImplementationOnce(
      (_, s) =>
        new Promise((_, reject) => {
          s.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        }),
    );
    render(<AuditEvidencePack org="acme" />);
    await check();
    await screen.findByRole("region", { name: "Estimate" });
    await userEvent.click(exportButton());
    const cancel = await screen.findByRole("button", { name: "Cancel" });
    const range = within(screen.getByRole("group", { name: "Window" }));
    expect(range.getByLabelText("From")).toBeDisabled();
    expect(range.getByLabelText("To")).toBeDisabled();
    // The estimate and Cancel stay: the form still names the window being written.
    expect(screen.getByRole("region", { name: "Estimate" })).toBeInTheDocument();
    await userEvent.click(cancel);
    await waitFor(() => expect(range.getByLabelText("From")).toBeEnabled());
  });

  it("Cancel aborts the download", async () => {
    const { sink, aborted } = recordingSink();
    vi.mocked(openFileSink).mockResolvedValueOnce(sink);
    let signal: AbortSignal | undefined;
    vi.mocked(compliancePack).mockImplementationOnce(
      (_, s) =>
        new Promise((_, reject) => {
          signal = s;
          s.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        }),
    );
    render(<AuditEvidencePack org="acme" />);
    await check();
    await screen.findByRole("region", { name: "Estimate" });
    await userEvent.click(exportButton());
    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(signal?.aborted).toBe(true);
    await waitFor(() => expect(aborted()).toBe(true));
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
