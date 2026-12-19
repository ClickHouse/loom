/**
 * Confirming the notice of a Slack source's waiting channels: the notice with Copy notice
 * and the statement, the chosen channels with how to settle one without reading it, and
 * Confirm, which sends the chosen ids in batches of at most 100, one after another, each
 * with the notice's SHA-256. A changed notice stops before the next batch; a channel no
 * longer waiting leaves the selection and the rest stay chosen; Escape waits for a batch
 * in flight.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { updateKnowledgeSource, type KnowledgeSourceUpdateResult } from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { noticeSha256, SETTLE_WITHOUT_READING, type KnowledgeSourceChannel } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { ConfirmChannelsDialog } from "./ConfirmChannelsDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  updateKnowledgeSource: vi.fn(),
}));

const NOTICE = "Loom now reads the public messages of this channel posted from now on.";
const NEW_NOTICE = "Loom now reads the public messages of this channel posted from now on, and keeps them 30 days.";

const waiting = (n: number): KnowledgeSourceChannel => ({
  id: `C${String(n).padStart(8, "0")}`,
  name: `eng-${n}`,
  status: "ok",
  read_from: "",
  follow: "pending_notice",
  pending_since: "2026-12-01T09:00:00+00:00",
});

const answer = (confirmed: string[]): KnowledgeSourceUpdateResult => ({
  name: "eng-slack",
  items: [],
  include: [],
  config: {},
  added: [],
  removed: [],
  probe: { documents: 0, more: false, sample: [] },
  confirmed,
});

function confirmDialog(channels: KnowledgeSourceChannel[]) {
  const onChanged = vi.fn();
  const onClose = vi.fn();
  render(
    <ConfirmChannelsDialog
      org="acme"
      namespace="eng"
      source="eng-slack"
      notice={NOTICE}
      days={0}
      channels={channels}
      onChanged={onChanged}
      onClose={onClose}
    />,
  );
  return { onChanged, onClose };
}

const tick = () => fireEvent.click(screen.getByRole("checkbox", { name: /^I've told the members/ }));
const sent = () => vi.mocked(updateKnowledgeSource).mock.calls.map((call) => call[2]);

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({ sessionExpired: false });
});
afterEach(cleanup);

describe("confirming waiting channels", () => {
  it("sends the chosen ids with the statement and the notice's hash, once ticked", async () => {
    vi.mocked(updateKnowledgeSource).mockImplementation(async (_id, _name, body) =>
      answer(body.confirm_channels ?? []),
    );
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const { onChanged } = confirmDialog([waiting(1), waiting(2)]);
    expect(screen.getByText(SETTLE_WITHOUT_READING)).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy notice" }));
    });
    expect(writeText).toHaveBeenCalledWith(NOTICE);
    const confirm = screen.getByRole("button", { name: "Confirm 2 channels" });
    expect(confirm).toBeDisabled();
    tick();
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(confirm);
    expect(await screen.findByText("Batch 1 of 1: 2 confirmed.")).toBeInTheDocument();
    expect(sent()).toEqual([
      {
        confirm_channels: ["C00000001", "C00000002"],
        members_notified: true,
        expected_notice_sha256: await noticeSha256(NOTICE),
      },
    ]);
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Every chosen channel is confirmed.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
  });

  it("sends 150 channels as batches of 100 and 50, in order, saying each batch", async () => {
    let release: () => void = () => {};
    vi.mocked(updateKnowledgeSource)
      .mockImplementationOnce(
        (_id, _name, body) =>
          new Promise((resolve) => {
            release = () => resolve(answer(body.confirm_channels ?? []));
          }),
      )
      .mockImplementationOnce(async (_id, _name, body) => answer(body.confirm_channels ?? []));
    const channels = Array.from({ length: 150 }, (_, i) => waiting(i + 1));
    const { onClose } = confirmDialog(channels);
    expect(screen.getByText("Page 1 of 3")).toBeInTheDocument();
    tick();
    fireEvent.click(screen.getByRole("button", { name: "Confirm 150 channels" }));
    expect(await screen.findByText("Confirming batch 1 of 2")).toBeInTheDocument();
    // Escape waits for the batch in flight.
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();
    expect(await axeViolations(document.body)).toEqual([]);
    await act(async () => release());
    expect(await screen.findByText("Batch 2 of 2: 50 confirmed.")).toBeInTheDocument();
    expect(screen.getByText("Batch 1 of 2: 100 confirmed.")).toBeInTheDocument();
    expect(sent().map((body) => body.confirm_channels?.length)).toEqual([100, 50]);
    expect(sent()[0]?.confirm_channels?.[0]).toBe("C00000001");
    expect(sent()[1]?.confirm_channels?.[0]).toBe("C00000101");
  });

  it("stops at a changed notice, keeps the batch sent before it, and asks for the tick again", async () => {
    vi.mocked(updateKnowledgeSource)
      .mockImplementationOnce(async (_id, _name, body) => answer(body.confirm_channels ?? []))
      .mockRejectedValueOnce(
        new ApiError({
          status: 400,
          code: "BAD_CONFIG",
          message: "the source's notice changed",
          detail: { reason: "notice_changed", notice: NEW_NOTICE },
        }),
      );
    const { onChanged } = confirmDialog(Array.from({ length: 150 }, (_, i) => waiting(i + 1)));
    tick();
    fireEvent.click(screen.getByRole("button", { name: "Confirm 150 channels" }));
    expect(
      await screen.findByText("Batch 2 of 2: the notice changed. Post the new notice, then confirm the rest."),
    ).toBeInTheDocument();
    expect(sent()).toHaveLength(2);
    expect(screen.getByText(NEW_NOTICE)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /^I've told the members/ })).not.toBeChecked();
    // The 50 of the refused batch still wait.
    expect(screen.getByRole("button", { name: "Confirm 50 channels" })).toBeDisabled();
    expect(onChanged).toHaveBeenCalledTimes(1);
    tick();
    vi.mocked(updateKnowledgeSource).mockImplementationOnce(async (_id, _name, body) =>
      answer(body.confirm_channels ?? []),
    );
    fireEvent.click(screen.getByRole("button", { name: "Confirm 50 channels" }));
    await waitFor(() => expect(sent()).toHaveLength(3));
    expect(sent()[2]?.expected_notice_sha256).toBe(await noticeSha256(NEW_NOTICE));
  });

  it("drops the channels another admin confirmed meanwhile and keeps the rest chosen", async () => {
    vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(
      new ApiError({
        status: 400,
        code: "BAD_CONFIG",
        message: "confirm_channels: 1 of the channels are no longer waiting for their notice",
        detail: { reason: "not_pending", channels: [{ id: "C00000002", name: "eng-2", follow: "reading" }] },
      }),
    );
    const { onChanged } = confirmDialog([waiting(1), waiting(2), waiting(3)]);
    tick();
    fireEvent.click(screen.getByRole("button", { name: "Confirm 3 channels" }));
    expect(
      await screen.findByText("Batch 1 of 1: 1 no longer waits for the notice. Confirm the rest again."),
    ).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("#eng-2 (C00000002)")).toBeNull();
    expect(screen.getByText("#eng-1 (C00000001)")).toBeInTheDocument();
    vi.mocked(updateKnowledgeSource).mockImplementationOnce(async (_id, _name, body) =>
      answer(body.confirm_channels ?? []),
    );
    fireEvent.click(screen.getByRole("button", { name: "Confirm 2 channels" }));
    await waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1]?.confirm_channels).toEqual(["C00000001", "C00000003"]);
  });

  it("moves through Copy notice, the tick and Confirm in order, and closes on Escape when idle", async () => {
    const { onClose } = confirmDialog([waiting(1)]);
    const order = [
      screen.getByRole("button", { name: "Copy notice" }),
      screen.getByRole("checkbox", { name: /^I've told the members/ }),
      screen.getByRole("button", { name: "Cancel" }),
      screen.getByRole("button", { name: "Confirm 1 channel" }),
    ];
    for (let i = 1; i < order.length; i++)
      expect(order[i - 1]!.compareDocumentPosition(order[i]!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    expect(onClose).toHaveBeenCalled();
  });
});
