/**
 * Add document with a `.eml` or `.mbox` file: who its threads are for is asked for that
 * file only, the mailbox picked goes as `mailbox` with its `mail_source`, one's own as
 * `own_mail`, and the finished job says how many threads it wrote. Each thread takes its
 * subject, so no title, description or partial box is asked for or sent. Opened from a
 * mail source's Upload, a mail file starts on the first mailbox. A job a server a release
 * behind queued without who the file is for is cancelled. Replace refuses a mail file.
 */
import type { ComponentProps } from "react";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  knowledgeFormats: vi.fn(),
  uploadKnowledgeFile: vi.fn(),
  ingestKnowledge: vi.fn(),
  knowledgeIngestStatus: vi.fn(),
  cancelIngestion: vi.fn(),
  liveRevision: vi.fn(),
  listKnowledge: vi.fn(),
  listCollections: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  listKnowledgeSources: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));
import {
  cancelIngestion,
  ingestKnowledge,
  knowledgeFormats,
  knowledgeIngestStatus,
  liveRevision,
  uploadKnowledgeFile,
} from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ingestClock } from "../lib/fileIngest";
import { axeViolations } from "../test/axe";
import { AddDocumentDialog } from "./AddDocumentDialog";

const realSleep = ingestClock.sleep;

function mount(forMailbox = false, replaceMode?: ComponentProps<typeof AddDocumentDialog>["replaceMode"]) {
  const onAdded = vi.fn();
  render(
    <AddDocumentDialog
      open
      onOpenChange={vi.fn()}
      identity={{ org: "o", namespace: "n" }}
      forMailbox={forMailbox}
      onAdded={onAdded}
      replaceMode={replaceMode}
    />,
  );
  return { dialog: screen.getByRole("dialog"), onAdded };
}

async function pick(dialog: HTMLElement, name: string) {
  await waitFor(() => expect(knowledgeFormats).toHaveBeenCalled());
  const user = userEvent.setup({ applyAccept: false });
  await user.upload(within(dialog).getByLabelText("Choose a file to upload"), new File(["From a@example.com"], name));
  return user;
}

beforeEach(() => {
  ingestClock.sleep = async () => {};
  vi.mocked(knowledgeFormats).mockResolvedValue({
    formats: [
      { format: "text", extensions: ["txt"], media_types: ["text/plain"], available: true },
      {
        format: "mail",
        extensions: ["eml", "mbox"],
        media_types: ["application/mbox", "message/rfc822"],
        available: true,
      },
    ],
    max_upload_bytes: 1_000_000,
    refused_extensions: [],
    default_format: "text",
  });
  vi.mocked(listKnowledgeSources).mockResolvedValue({
    sources: [{ name: "help-mail", mailboxes: [{ address: "help@example.com" }] }],
    enabled: true,
  } as never);
  vi.mocked(uploadKnowledgeFile).mockResolvedValue({
    upload_id: "up-1",
    sha256: "",
    size: 5,
    filename: "help.mbox",
    format: "mail",
    expires_at: "",
  });
  vi.mocked(ingestKnowledge).mockResolvedValue({ ingestion_id: "job-1", state: "pending", source_uri: "help.mbox" });
  vi.mocked(knowledgeIngestStatus).mockResolvedValue({
    found: true,
    ingestion_id: "job-1",
    source_uri: "help.mbox",
    state: "ready",
    stage: "",
    error_code: "",
    error_message: "",
    format: "mail",
    coverage: { unit: "threads", threads: 2, not_own: 0, skipped_automated: 1 },
    warnings: [],
    chunks: 0,
    revision: 0,
  });
  vi.mocked(liveRevision).mockResolvedValue(null);
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  ingestClock.sleep = realSleep;
});

describe("AddDocumentDialog mail files", () => {
  it("asks who a mail file's threads are for, and only for a mail file", async () => {
    const { dialog } = mount();
    const user = await pick(dialog, "help.mbox");
    expect(within(dialog).getByRole("radio", { name: "Your own thread" })).toBeChecked();
    expect(
      within(dialog).getByText("This place's other readers do not see a thread uploaded as your own"),
    ).toBeInTheDocument();
    expect(await within(dialog).findByRole("radio", { name: "For mailbox" })).toBeInTheDocument();
    expect(await axeViolations(dialog)).toEqual([]);
    await user.upload(within(dialog).getByLabelText("Choose a file to upload"), new File(["notes"], "notes.txt"));
    expect(within(dialog).queryByRole("radio", { name: "Your own thread" })).toBeNull();
  });

  it("sends the mailbox picked with its mail source and says how many threads were added", async () => {
    const { dialog, onAdded } = mount();
    const user = await pick(dialog, "help.mbox");
    await user.click(await within(dialog).findByRole("radio", { name: "For mailbox" }));
    await user.click(within(dialog).getByRole("button", { name: "Upload" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(vi.mocked(ingestKnowledge).mock.calls[0][1]).toMatchObject({
      mailbox: "help@example.com",
      mail_source: "help-mail",
    });
    expect(toast).toHaveBeenCalledWith(
      "Added 2 threads from help.mbox (left out: 1 automated or from senders left out)",
      expect.anything(),
    );
  });

  it("asks no title, description or partial box for a mail file, and sends none", async () => {
    const { dialog, onAdded } = mount();
    const user = await pick(dialog, "help-2026.mbox");
    expect(within(dialog).queryByRole("textbox", { name: /^Title/ })).toBeNull();
    expect(within(dialog).queryByRole("textbox", { name: /^Description/ })).toBeNull();
    expect(within(dialog).queryByRole("checkbox", { name: /^Publish what could be read/ })).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Upload" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(vi.mocked(ingestKnowledge).mock.calls[0][1]).toMatchObject({
      title: "",
      description: "",
      allow_partial: false,
    });
  });

  it("starts on the first mailbox when opened from a mail source's Upload", async () => {
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      sources: [
        { name: "sales-mail", mailboxes: [{ address: "sales@example.com" }] },
        { name: "help-mail", mailboxes: [{ address: "help@example.com" }] },
      ],
      enabled: true,
    } as never);
    const { dialog, onAdded } = mount(true);
    const user = await pick(dialog, "help.mbox");
    expect(await within(dialog).findByRole("radio", { name: "For mailbox" })).toBeChecked();
    expect(await axeViolations(dialog)).toEqual([]);
    await user.click(within(dialog).getByRole("button", { name: "Upload" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(vi.mocked(ingestKnowledge).mock.calls[0][1]).toMatchObject({
      mailbox: "help@example.com",
      mail_source: "help-mail",
    });
  });

  // Fails when a server a release behind, which queued the file as one text document every
  // reader of the namespace reads, is followed as a mailbox's threads added.
  it("cancels a job a server queued without the mailbox, and says nothing was stored", async () => {
    vi.mocked(ingestKnowledge).mockResolvedValue({
      ingestion_id: "job-1",
      state: "pending",
      source_uri: "help.mbox",
      ignored_args: ["mailbox", "mail_source"],
    });
    vi.mocked(cancelIngestion).mockResolvedValue({ found: true, state: "cancelled", cancelled: true });
    const { dialog, onAdded } = mount(true);
    const user = await pick(dialog, "help.mbox");
    expect(await within(dialog).findByRole("radio", { name: "For mailbox" })).toBeChecked();
    await user.click(within(dialog).getByRole("button", { name: "Upload" }));
    expect(
      await within(dialog).findByText(
        "Not applied by this server: mailbox and mail source. The upload was cancelled; nothing was stored.",
      ),
    ).toBeInTheDocument();
    expect(cancelIngestion).toHaveBeenCalledWith({ org: "o", namespace: "n" }, "job-1");
    expect(knowledgeIngestStatus).not.toHaveBeenCalled();
    expect(onAdded).not.toHaveBeenCalled();
  });

  it("sends own_mail and no mailbox for the uploader's own threads", async () => {
    const { dialog, onAdded } = mount();
    const user = await pick(dialog, "help.mbox");
    await user.click(within(dialog).getByRole("button", { name: "Upload" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    const sent = vi.mocked(ingestKnowledge).mock.calls[0][1];
    expect(sent.own_mail).toBe(true);
    expect(sent.mailbox).toBeUndefined();
    expect(sent.mail_source).toBeUndefined();
  });

  // Fails when a server a release behind, which queued the file as one text document every
  // reader of the namespace reads, is followed as the uploader's own threads added.
  it("cancels a job a server queued without own_mail, and says nothing was stored", async () => {
    vi.mocked(ingestKnowledge).mockResolvedValue({
      ingestion_id: "job-1",
      state: "pending",
      source_uri: "help.mbox",
      ignored_args: ["own_mail"],
    });
    vi.mocked(cancelIngestion).mockResolvedValue({ found: true, state: "cancelled", cancelled: true });
    const { dialog, onAdded } = mount();
    const user = await pick(dialog, "help.mbox");
    await user.click(within(dialog).getByRole("button", { name: "Upload" }));
    expect(
      await within(dialog).findByText(
        "Not applied by this server: own mail. The upload was cancelled; nothing was stored.",
      ),
    ).toBeInTheDocument();
    expect(cancelIngestion).toHaveBeenCalledWith({ org: "o", namespace: "n" }, "job-1");
    expect(onAdded).not.toHaveBeenCalled();
  });

  // Fails when Replace sends a mail file, which the server threads at addresses of their
  // own, leaving the document it was opened for as it was.
  it("refuses a mail file in Replace, and names no mail among what Replace reads", async () => {
    const live = { revision: 3, ingested_at: "2026-09-20T10:00:00Z", title: "Notes", tags: [] };
    const { dialog } = mount(false, { sourceUri: "kb://notes", listedAt: live.ingested_at, live, title: "Notes" });
    const user = await pick(dialog, "help.mbox");
    expect(
      await within(dialog).findByText(
        "A mail file becomes one document a thread, not the next revision of this one: add it with Add document.",
      ),
    ).toBeInTheDocument();
    expect(within(dialog).getByText(/^The server reads the file \(text \(\.txt\)\);/)).toBeInTheDocument();
    expect(within(dialog).queryByRole("radio", { name: "Your own thread" })).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Save changes" })).toBeDisabled();
    await user.upload(within(dialog).getByLabelText("Choose a file to upload"), new File(["notes"], "notes.txt"));
    expect(within(dialog).getByRole("button", { name: "Save changes" })).toBeEnabled();
    expect(uploadKnowledgeFile).not.toHaveBeenCalled();
  });
});
