import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { post } from "../../api";
import { ApiError } from "../../lib/errors";
import type { SourceCaller } from "../../lib/knowledgeSources";
import type { SourceDerivation } from "../../lib/sourceDerivation";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { JOBS_EMPTY, Jobs } from "./Jobs";
import { sectionShown } from "./sections";

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  post: vi.fn(),
}));

const READER: SourceCaller = { subject: "rae", admin: false, writer: false, platformAdmin: false, closed: false };
const RUNNING: SourceDerivation = { profile_version: 3, state: "backfill", done: 1200, total: 5000, unprocessed: {} };
const CANCELLED: SourceDerivation = { ...RUNNING, state: "cancelled" };
const CANCEL_HELP = "Stops the backfill. Items the sync reads again still re-derive.";
const CANCELLED_LINE = "Cancelled at 1,200 / 5,000: the backfill stops; items the sync reads again still re-derive";

function show(derivation?: SourceDerivation | null, onChanged = vi.fn()) {
  const view = render(<Jobs org="acme" namespace="eng" name="tickets" derivation={derivation} onChanged={onChanged} />);
  return { ...view, onChanged };
}

const sent = () => vi.mocked(post).mock.calls.map(([path, body]) => ({ path, body }));

beforeEach(() => {
  vi.mocked(post).mockReset();
});
afterEach(() => cleanup());

describe("Jobs: the backfill of a profile change", () => {
  // Fails when an administrator cannot cancel a running backfill, the button does not say
  // what a cancel leaves running, or the cancelled state offers no Resume.
  it("cancels a running backfill, then resumes it", async () => {
    vi.mocked(post)
      .mockResolvedValueOnce({ name: "tickets", derivation: CANCELLED })
      .mockResolvedValueOnce({ name: "tickets", derivation: RUNNING });
    const { onChanged } = show(RUNNING);
    expect(screen.getByText("Backfill to profile version 3: 1,200 / 5,000 items examined")).toBeInTheDocument();
    const cancel = screen.getByRole("button", { name: "Cancel" });
    expect(cancel).toHaveAccessibleDescription(CANCEL_HELP);
    await userEvent.click(cancel);
    expect(await screen.findByText(CANCELLED_LINE)).toBeInTheDocument();
    expect(screen.queryByText(CANCEL_HELP)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Resume" }));
    expect(await screen.findByRole("button", { name: "Cancel" })).toBeInTheDocument();
    const scope = { org: "acme", namespace: "eng", name: "tickets" };
    expect(sent()).toEqual([
      { path: "/v1/knowledge.source.update", body: { ...scope, derivation: "cancel" } },
      { path: "/v1/knowledge.source.update", body: { ...scope, derivation: "resume" } },
    ]);
    expect(onChanged.mock.calls).toEqual([[CANCELLED], [RUNNING]]);
  });

  // Fails when a refusal of the server is not shown in its words.
  it("shows a 409's text", async () => {
    const message = "the source has no re-derivation to cancel";
    vi.mocked(post).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message,
        detail: { code: "PRECONDITION_FAILED", message, reason: "derivation_not_running" },
      }),
    );
    const { onChanged } = show(RUNNING);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(onChanged).not.toHaveBeenCalled();
  });

  // Fails when a server that ignores `derivation` reads as a cancel it took.
  it("shows the not-applied line when the server ignored the change", async () => {
    vi.mocked(post).mockResolvedValueOnce({ name: "tickets", ignored_args: ["derivation"] });
    const { onChanged } = show(CANCELLED);
    await userEvent.click(screen.getByRole("button", { name: "Resume" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/derivation/);
    expect(screen.getByText(CANCELLED_LINE)).toBeInTheDocument();
    expect(onChanged).not.toHaveBeenCalled();
  });

  // Fails when a source with no backfill under way, or an older server's answer, offers a
  // control.
  it("offers nothing while no backfill runs or waits", () => {
    for (const derivation of [undefined, null, { ...RUNNING, state: "current" }, { ...RUNNING, state: "later" }]) {
      show(derivation);
      expect(screen.getByText(JOBS_EMPTY)).toBeInTheDocument();
      expect(screen.queryByRole("button")).toBeNull();
      cleanup();
    }
  });

  // Fails when the section that cancels a backfill shows to a reader of the place.
  it("is the place's administrator's alone", () => {
    expect(sectionShown("jobs", READER)).toBe(false);
    expect(sectionShown("jobs", { ...READER, admin: true, writer: true })).toBe(true);
  });

  it("passes axe at desktop and phone width", async () => {
    const width = window.innerWidth;
    try {
      for (const derivation of [RUNNING, CANCELLED]) {
        const { container } = show(derivation);
        for (const w of [1280, 390]) {
          window.innerWidth = w;
          window.dispatchEvent(new Event("resize"));
          expect(await axeViolations(container)).toEqual([]);
        }
        cleanup();
      }
    } finally {
      window.innerWidth = width;
    }
  });
});
