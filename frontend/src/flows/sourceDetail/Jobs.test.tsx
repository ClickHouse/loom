/** The Jobs section: a profile change's backfill while it runs or waits on a resume, a chat
 *  source's history imports when it has any, the line for a server that does not report
 *  them, and the empty line only while nothing else shows. */
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import FIXTURE from "../archiveImport.fixture.json";
import { post } from "../../api";
import type { KnowledgeSourceArchiveImport } from "../../lib/archiveImport";
import { ApiError } from "../../lib/errors";
import type { KnowledgeSourceDetail, SourceCaller } from "../../lib/knowledgeSources";
import type { SourceDerivation } from "../../lib/sourceDerivation";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ROLE_NAMESPACE, roleState } from "../../test/renderAsRoles";
import { cleanup, render, screen } from "../../test/rtl";
import { IMPORTS_NOT_REPORTED, Jobs, JOBS_EMPTY } from "./Jobs";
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
const TICKETS = { name: "tickets", kind: "linear", documents: [] } as unknown as KnowledgeSourceDetail;

const PLACE = { org: "dev", namespace: ROLE_NAMESPACE };
const IMPORT_RUNNING = FIXTURE.jobs.running.inspect as KnowledgeSourceArchiveImport;
const SLACK = {
  name: FIXTURE.source,
  kind: "slack",
  documents: [],
  archive_imports: [],
} as unknown as KnowledgeSourceDetail;

function showBackfill(derivation?: SourceDerivation | null, onDerivation = vi.fn()) {
  const view = render(
    <Jobs
      place={{ org: "acme", namespace: "eng" }}
      detail={{ ...TICKETS, derivation }}
      reload={vi.fn()}
      onChanged={vi.fn()}
      onDerivation={onDerivation}
    />,
  );
  return { ...view, onDerivation };
}

const show = (detail: KnowledgeSourceDetail) =>
  render(<Jobs place={PLACE} detail={detail} reload={vi.fn()} onChanged={vi.fn()} onDerivation={vi.fn()} />);

const sent = () => vi.mocked(post).mock.calls.map(([path, body]) => ({ path, body }));

beforeEach(() => {
  vi.mocked(post).mockReset();
  useStore.setState(roleState("admin"));
});
afterEach(() => cleanup());

describe("Jobs: the backfill of a profile change", () => {
  // Fails when an administrator cannot cancel a running backfill, the button does not say
  // what a cancel leaves running, or the cancelled state offers no Resume.
  it("cancels a running backfill, then resumes it", async () => {
    vi.mocked(post)
      .mockResolvedValueOnce({ name: "tickets", derivation: CANCELLED })
      .mockResolvedValueOnce({ name: "tickets", derivation: RUNNING });
    const { onDerivation } = showBackfill(RUNNING);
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
    expect(onDerivation.mock.calls).toEqual([[CANCELLED], [RUNNING]]);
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
    const { onDerivation } = showBackfill(RUNNING);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(onDerivation).not.toHaveBeenCalled();
  });

  // Fails when a server that ignores `derivation` reads as a cancel it took.
  it("shows the not-applied line when the server ignored the change", async () => {
    vi.mocked(post).mockResolvedValueOnce({ name: "tickets", ignored_args: ["derivation"] });
    const { onDerivation } = showBackfill(CANCELLED);
    await userEvent.click(screen.getByRole("button", { name: "Resume" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/derivation/);
    expect(screen.getByText(CANCELLED_LINE)).toBeInTheDocument();
    expect(onDerivation).not.toHaveBeenCalled();
  });

  // Fails when a source with no backfill under way, or an older server's answer, offers a
  // control.
  it("offers nothing while no backfill runs or waits", () => {
    for (const derivation of [undefined, null, { ...RUNNING, state: "current" }, { ...RUNNING, state: "later" }]) {
      showBackfill(derivation);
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
        const { container } = showBackfill(derivation);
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

describe("Jobs: a chat source's history imports", () => {
  // Fails when a chat source with no import job shows anything but the empty line.
  it("says it is empty for a chat source with no import job", () => {
    show(SLACK);
    expect(screen.getByText(JOBS_EMPTY)).toBeInTheDocument();
    expect(screen.queryByRole("group")).toBeNull();
  });

  // Fails when a source's import job sits beside the empty line, or is not shown.
  it("shows a chat source's import job and no empty line", () => {
    show({ ...SLACK, archive_imports: [IMPORT_RUNNING] });
    expect(screen.getByRole("group", { name: `History import of ${FIXTURE.source}` })).toBeInTheDocument();
    expect(screen.queryByText(JOBS_EMPTY)).toBeNull();
  });

  // Fails when a running backfill hides a chat source's import job, or either sits beside
  // the empty line.
  it("shows a running backfill and the import job together", () => {
    show({ ...SLACK, derivation: RUNNING, archive_imports: [IMPORT_RUNNING] });
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: `History import of ${FIXTURE.source}` })).toBeInTheDocument();
    expect(screen.queryByText(JOBS_EMPTY)).toBeNull();
  });

  // Fails when a server that does not report import jobs reads as one with none.
  it("says a server that answers no job list does not report history imports", () => {
    show({ ...SLACK, archive_imports: undefined });
    expect(screen.getByText(IMPORTS_NOT_REPORTED)).toBeInTheDocument();
    expect(screen.queryByText(JOBS_EMPTY)).toBeNull();
  });

  // Fails when a kind that imports no workspace export draws an import part.
  it("draws no import part for another kind", () => {
    show({ ...SLACK, kind: "gdrive", archive_imports: undefined });
    expect(screen.getByText(JOBS_EMPTY)).toBeInTheDocument();
    expect(screen.queryByText(IMPORTS_NOT_REPORTED)).toBeNull();
  });
});
