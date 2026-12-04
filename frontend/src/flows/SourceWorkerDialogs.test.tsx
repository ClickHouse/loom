/**
 * Source worker setup: an admin approves a profile at the generation they read and a
 * `stale` answer asks for a reload; a member links their account, each answer worded; a
 * writer previews a source, sees what it discloses and confirms with exactly that
 * preview's evidence; a running preview can be cancelled.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  approveWorkerProfile,
  enrollWorkerAccount,
  listWorkerProfiles,
  previewWorkerSource,
  registerWorkerSource,
} from "../api/sourceWorkers";
import {
  ENROLL_WORDS,
  PREVIEW_WORDS,
  PROFILES_WORDS,
  REGISTER_WORDS,
  type WorkerEnrollResult,
  type WorkerPreviewStatus,
  type WorkerProfile,
} from "../lib/sourceWorkers";
import { axeViolations, unlabeledControls } from "../test/axe";
import { AddWorkerSourceDialog, LinkWorkerAccountDialog, WorkerProfilesDialog } from "./SourceWorkerDialogs";

vi.mock("../api/sourceWorkers", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/sourceWorkers")>();
  return {
    ...actual,
    listWorkerProfiles: vi.fn(),
    approveWorkerProfile: vi.fn(),
    enrollWorkerAccount: vi.fn(),
    previewWorkerSource: vi.fn(),
    registerWorkerSource: vi.fn(),
  };
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const PLACE = { org: "o", namespace: "col-docs", label: "Design docs" };
const WORKER = "0f8b2c4e-1a2b-4c3d-8e9f-0123456789ab";
const CONNECTION = "11111111-2222-4333-8444-555555555555";
const DIGEST = "a".repeat(64);
const FINGERPRINT = "f".repeat(64);

const profile = (over: Partial<WorkerProfile> = {}): WorkerProfile => ({
  worker_id: WORKER,
  profile_digest: DIGEST,
  provisioned_modes: ["live"],
  approved_modes: [],
  provisioned_team_access: false,
  approved_team_access: false,
  enrollment_configured: true,
  approval_active: false,
  approval_generation: "0",
  ...over,
});

const type = (label: RegExp | string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe("WorkerProfilesDialog", () => {
  it("approves at the generation it read, and a stale answer asks for a reload", async () => {
    vi.mocked(listWorkerProfiles).mockResolvedValue({
      status: "ok",
      profiles: [profile({ approval_generation: "41" })],
    });
    vi.mocked(approveWorkerProfile).mockResolvedValue({ status: "stale" });
    render(<WorkerProfilesDialog {...PLACE} onClose={() => {}} />);
    const row = await screen.findByRole("listitem", { name: /^Profile/ });
    expect(within(row).getByText("Not approved", { selector: "p" })).toBeInTheDocument();
    const approve = within(row).getByRole("button", { name: "Approve" });
    expect(approve).toBeDisabled();
    fireEvent.click(within(row).getByRole("checkbox", { name: /^Live/ }));
    fireEvent.click(approve);
    await waitFor(() => expect(approveWorkerProfile).toHaveBeenCalledTimes(1));
    expect(vi.mocked(approveWorkerProfile).mock.calls[0]?.slice(1)).toEqual([
      profile({ approval_generation: "41" }),
      { modes: ["live"], team_access: false },
      "41",
    ]);
    expect(await within(row).findByText(/Changed since it was loaded/)).toBeInTheDocument();

    vi.mocked(listWorkerProfiles).mockResolvedValue({
      status: "ok",
      profiles: [profile({ approval_active: true, approved_modes: ["live"], approval_generation: "42" })],
    });
    fireEvent.click(within(row).getByRole("button", { name: "Reload" }));
    expect(await screen.findByText("Approved: Live")).toBeInTheDocument();
    expect(listWorkerProfiles).toHaveBeenCalledTimes(2);
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("revokes with no modes", async () => {
    vi.mocked(listWorkerProfiles).mockResolvedValue({
      status: "ok",
      profiles: [profile({ approval_active: true, approved_modes: ["live"], approval_generation: "7" })],
    });
    vi.mocked(approveWorkerProfile).mockResolvedValue({ status: "ok", approval_generation: "8" });
    render(<WorkerProfilesDialog {...PLACE} onClose={() => {}} />);
    fireEvent.click(await screen.findByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(approveWorkerProfile).toHaveBeenCalledTimes(1));
    expect(await screen.findByText("Not approved", { selector: "p" })).toBeInTheDocument();
    expect(vi.mocked(approveWorkerProfile).mock.calls[0]?.slice(2)).toEqual([{ modes: [], team_access: false }, "7"]);
  });

  it("offers team reads only where the operator allows them", async () => {
    vi.mocked(listWorkerProfiles).mockResolvedValue({
      status: "ok",
      profiles: [profile({ provisioned_team_access: true, profile_digest: "b".repeat(64) }), profile()],
    });
    render(<WorkerProfilesDialog {...PLACE} onClose={() => {}} />);
    await screen.findAllByRole("listitem", { name: /^Profile/ });
    expect(screen.getAllByRole("checkbox", { name: /^Team reads/ })).toHaveLength(1);
  });

  it("an ok approval updates its row in place, keeping the pages Load more read", async () => {
    const second = profile({ profile_digest: "c".repeat(64), approval_generation: "9" });
    vi.mocked(listWorkerProfiles)
      .mockResolvedValueOnce({
        status: "ok",
        profiles: [profile()],
        next_page: { worker_id: WORKER, profile_digest: DIGEST },
      })
      .mockResolvedValueOnce({ status: "ok", profiles: [second], next_page: null });
    vi.mocked(approveWorkerProfile)
      .mockResolvedValueOnce({ status: "ok", approval_generation: "10" })
      .mockResolvedValueOnce({ status: "ok", approval_generation: "11" });
    render(<WorkerProfilesDialog {...PLACE} onClose={() => {}} />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() => expect(screen.getAllByRole("listitem", { name: /^Profile/ })).toHaveLength(2));
    const row = () => screen.getAllByRole("listitem", { name: /^Profile/ })[1]!;
    fireEvent.click(within(row()).getByRole("checkbox", { name: /^Live/ }));
    fireEvent.click(within(row()).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(within(row()).getByText("Approved: Live")).toBeInTheDocument());
    // No read from the first page again: both pages stay.
    expect(listWorkerProfiles).toHaveBeenCalledTimes(2);
    expect(screen.getAllByRole("listitem", { name: /^Profile/ })).toHaveLength(2);
    // The next change names the generation the answer gave.
    fireEvent.click(within(row()).getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(approveWorkerProfile).toHaveBeenCalledTimes(2));
    expect(vi.mocked(approveWorkerProfile).mock.calls[1]?.[3]).toBe("10");
    await waitFor(() => expect(within(row()).getByText("Not approved", { selector: "p" })).toBeInTheDocument());
    expect(listWorkerProfiles).toHaveBeenCalledTimes(2);
  });

  it.each(["denied", "unavailable"] as const)("words a %s list", async (status) => {
    vi.mocked(listWorkerProfiles).mockResolvedValue({ status });
    render(<WorkerProfilesDialog {...PLACE} onClose={() => {}} />);
    expect(await screen.findByText(PROFILES_WORDS[status])).toBeInTheDocument();
  });

  it("pages with Load more from the last cursor", async () => {
    const next = { worker_id: WORKER, profile_digest: DIGEST };
    vi.mocked(listWorkerProfiles)
      .mockResolvedValueOnce({ status: "ok", profiles: [profile()], next_page: next })
      .mockResolvedValueOnce({
        status: "ok",
        profiles: [profile({ profile_digest: "c".repeat(64) })],
        next_page: null,
      });
    render(<WorkerProfilesDialog {...PLACE} onClose={() => {}} />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() => expect(screen.getAllByRole("listitem", { name: /^Profile/ })).toHaveLength(2));
    expect(vi.mocked(listWorkerProfiles).mock.calls[1]?.[1]).toEqual(next);
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });
});

describe("LinkWorkerAccountDialog", () => {
  const fill = () => {
    type("Worker id", WORKER);
    type("Profile digest", DIGEST);
    type("Account id", CONNECTION);
    type("Account generation", "3");
  };

  it("links the account and hands its ids to the next step", async () => {
    vi.mocked(enrollWorkerAccount).mockResolvedValue({
      status: "ok",
      connection_id: CONNECTION,
      connection_generation: "3",
    });
    const onLinked = vi.fn();
    const onClose = vi.fn();
    render(<LinkWorkerAccountDialog {...PLACE} onClose={onClose} onLinked={onLinked} />);
    const link = screen.getByRole("button", { name: "Link account" });
    expect(link).toBeDisabled();
    fill();
    fireEvent.click(link);
    await waitFor(() =>
      expect(onLinked).toHaveBeenCalledWith({ workerId: WORKER, profileDigest: DIGEST, connectionId: CONNECTION }),
    );
    expect(onClose).toHaveBeenCalled();
    expect(vi.mocked(enrollWorkerAccount).mock.calls[0]?.[1]).toEqual({
      workerId: WORKER,
      profileDigest: DIGEST,
      connectionId: CONNECTION,
      connectionGeneration: "3",
    });
  });

  it.each(["denied", "overloaded", "timeout", "unavailable"] as const)("words a %s answer", async (status) => {
    vi.mocked(enrollWorkerAccount).mockResolvedValue({ status } as WorkerEnrollResult);
    const onLinked = vi.fn();
    render(<LinkWorkerAccountDialog {...PLACE} onClose={() => {}} onLinked={onLinked} />);
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Link account" }));
    expect(await screen.findByText(ENROLL_WORDS[status])).toBeInTheDocument();
    expect(onLinked).not.toHaveBeenCalled();
  });
});

describe("AddWorkerSourceDialog", () => {
  const seed = { workerId: WORKER, profileDigest: DIGEST, connectionId: CONNECTION };
  const okPreview = (expiresAt = Math.floor(Date.now() / 1000) + 200) => ({
    status: "ok" as const,
    reader_policy: "owner_only" as const,
    stores_copy: false,
    disclosure: "Reads each resource when asked; keeps nothing.",
    selected: 2,
    fingerprint: FINGERPRINT,
    evidence: "sealed-evidence",
    expires_at: expiresAt,
  });
  const fill = () => {
    type(/^Name/, "design-notes");
    // Click UI's text area reads its value on `input`.
    fireEvent.input(screen.getByLabelText(/^Resource ids/), { target: { value: "doc-1\ndoc-2" } });
  };

  it("previews, shows what the source discloses, and confirms with that preview's evidence", async () => {
    vi.mocked(previewWorkerSource).mockResolvedValue(okPreview());
    vi.mocked(registerWorkerSource).mockResolvedValue({ status: "ok", name: "design-notes", source_id: WORKER });
    const onAdded = vi.fn();
    render(
      <AddWorkerSourceDialog {...PLACE} seed={seed} canListProfiles={false} onClose={() => {}} onAdded={onAdded} />,
    );
    // A member is offered only the mode this build registers, and no choice of it.
    expect(screen.queryAllByRole("radio")).toEqual([]);
    expect(screen.getByText(/^Mode: Live\./)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /Team reads/ })).not.toBeInTheDocument();
    const confirm = screen.getByRole("button", { name: "Confirm and add" });
    expect(confirm).toBeDisabled();
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    const shown = await screen.findByRole("region", { name: "Preview" });
    expect(shown).toHaveTextContent("Only you, through your own account.");
    expect(shown).toHaveTextContent("None: Loom keeps no copy.");
    expect(shown).toHaveTextContent("Reads each resource when asked; keeps nothing.");
    expect(shown).toHaveTextContent(/No refresh needed/);
    expect(shown).toHaveTextContent(/confirm before then/);
    expect(confirm).toBeEnabled();

    // A change after the preview turns Confirm off; undoing it turns it on again.
    type(/^Name/, "design-other");
    expect(confirm).toBeDisabled();
    expect(screen.getByText(/The form changed since the preview/)).toBeInTheDocument();
    type(/^Name/, "design-notes");
    expect(confirm).toBeEnabled();

    fireEvent.click(confirm);
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-notes"));
    const [, setup, fingerprint, evidence] = vi.mocked(registerWorkerSource).mock.calls[0] ?? [];
    expect(setup).toEqual(vi.mocked(previewWorkerSource).mock.calls[0]?.[1]);
    expect(setup).toMatchObject({
      name: "design-notes",
      worker_id: WORKER,
      connection_id: CONNECTION,
      mode: "live",
      selection: [
        { type: "resource", id: "doc-1" },
        { type: "resource", id: "doc-2" },
      ],
    });
    expect([fingerprint, evidence]).toEqual([FINGERPRINT, "sealed-evidence"]);
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it.each(["denied", "name_taken", "overloaded", "timeout", "unavailable"] as const)(
    "words a %s preview and offers no confirm",
    async (status) => {
      vi.mocked(previewWorkerSource).mockResolvedValue({ status: status as WorkerPreviewStatus });
      render(
        <AddWorkerSourceDialog {...PLACE} seed={seed} canListProfiles={false} onClose={() => {}} onAdded={() => {}} />,
      );
      fill();
      fireEvent.click(screen.getByRole("button", { name: "Preview" }));
      expect(await screen.findByText(PREVIEW_WORDS[status])).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Confirm and add" })).toBeDisabled();
    },
  );

  it("a stale confirm drops the preview and asks for another", async () => {
    vi.mocked(previewWorkerSource).mockResolvedValue(okPreview());
    vi.mocked(registerWorkerSource).mockResolvedValue({ status: "stale" });
    const onAdded = vi.fn();
    render(
      <AddWorkerSourceDialog {...PLACE} seed={seed} canListProfiles={false} onClose={() => {}} onAdded={onAdded} />,
    );
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm and add" }, { timeout: 2000 }));
    expect(await screen.findByText(REGISTER_WORDS.stale)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Preview" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Confirm and add" })).toBeDisabled();
    expect(onAdded).not.toHaveBeenCalled();
  });

  it("an expired preview cannot be confirmed", async () => {
    vi.mocked(previewWorkerSource).mockResolvedValue(okPreview(Math.floor(Date.now() / 1000) - 1));
    render(
      <AddWorkerSourceDialog {...PLACE} seed={seed} canListProfiles={false} onClose={() => {}} onAdded={() => {}} />,
    );
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByText("Expired: preview again.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Confirm and add" })).toBeDisabled();
  });

  it("cancels a running preview, and closing the dialog aborts it too", async () => {
    const signals: AbortSignal[] = [];
    vi.mocked(previewWorkerSource).mockImplementation(
      (_id, _setup, opts = {}) =>
        new Promise((_resolve, reject) => {
          const signal = opts.signal as AbortSignal;
          signals.push(signal);
          signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        }),
    );
    const { unmount } = render(
      <AddWorkerSourceDialog {...PLACE} seed={seed} canListProfiles={false} onClose={() => {}} onAdded={() => {}} />,
    );
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel preview" }));
    expect(signals[0]?.aborted).toBe(true);
    expect(await screen.findByText("Preview cancelled. Nothing was added.")).toBeInTheDocument();
    expect(registerWorkerSource).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByRole("button", { name: "Cancel preview" });
    unmount();
    expect(signals[1]?.aborted).toBe(true);
  });

  const both = () =>
    profile({
      approval_active: true,
      provisioned_modes: ["live", "snapshot"],
      approved_modes: ["live", "snapshot"],
      provisioned_team_access: true,
      approved_team_access: true,
      approval_generation: "5",
    });

  it("an admin picks an approved profile; the form offers only live and no team reads", async () => {
    vi.mocked(listWorkerProfiles).mockResolvedValue({
      status: "ok",
      profiles: [both(), profile({ profile_digest: "d".repeat(64) })],
    });
    vi.mocked(previewWorkerSource).mockResolvedValue({ status: "denied" });
    render(<AddWorkerSourceDialog {...PLACE} canListProfiles onClose={() => {}} onAdded={() => {}} />);
    // The one usable profile is picked; the unapproved one is not listed.
    await waitFor(() => expect(screen.queryByLabelText("Worker id")).not.toBeInTheDocument());
    expect(screen.getAllByRole("radiogroup")).toHaveLength(1);
    expect(screen.queryByRole("radio", { name: "Snapshot" })).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /Team reads/ })).not.toBeInTheDocument();
    expect(screen.getByText(/^Mode: Live\./)).toBeInTheDocument();
    type(/^Your linked account id/, CONNECTION);
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByText(PREVIEW_WORDS.denied);
    expect(vi.mocked(previewWorkerSource).mock.calls[0]?.[1]).toMatchObject({
      worker_id: WORKER,
      profile_digest: DIGEST,
      mode: "live",
      team_access: false,
    });
  });

  it("after Another profile, the preview sends what the form shows", async () => {
    vi.mocked(listWorkerProfiles).mockResolvedValue({ status: "ok", profiles: [both()] });
    vi.mocked(previewWorkerSource).mockResolvedValue({ status: "denied" });
    render(<AddWorkerSourceDialog {...PLACE} canListProfiles onClose={() => {}} onAdded={() => {}} />);
    await waitFor(() => expect(screen.queryByLabelText("Worker id")).not.toBeInTheDocument());
    // A form that offered the listed profile's other choices must not carry them past the
    // switch; this one offers none, so there is nothing to choose here.
    const snapshot = screen.queryByRole("radio", { name: "Snapshot" });
    if (snapshot) fireEvent.click(snapshot);
    const team = screen.queryByRole("checkbox", { name: /^Team reads/ });
    if (team) fireEvent.click(team);
    fireEvent.click(screen.getByRole("radio", { name: "Another profile, by its ids" }));
    const shownWorker = (screen.getByLabelText("Worker id") as HTMLInputElement).value;
    const shownDigest = (screen.getByLabelText("Profile digest") as HTMLInputElement).value;
    type(/^Your linked account id/, CONNECTION);
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByText(PREVIEW_WORDS.denied);
    expect(vi.mocked(previewWorkerSource).mock.calls[0]?.[1]).toMatchObject({
      worker_id: shownWorker,
      profile_digest: shownDigest,
      connection_id: CONNECTION,
      // The form shows Live and no team reads, so that is what goes.
      mode: "live",
      team_access: false,
    });
  });

  it("an overloaded confirm keeps the preview, and Confirm sends the same evidence again", async () => {
    vi.mocked(previewWorkerSource).mockResolvedValue(okPreview());
    vi.mocked(registerWorkerSource)
      .mockResolvedValueOnce({ status: "overloaded" })
      .mockResolvedValueOnce({ status: "ok", name: "design-notes" });
    const onAdded = vi.fn();
    render(
      <AddWorkerSourceDialog {...PLACE} seed={seed} canListProfiles={false} onClose={() => {}} onAdded={onAdded} />,
    );
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    const confirm = await screen.findByRole("button", { name: "Confirm and add" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);
    expect(await screen.findByText(REGISTER_WORDS.overloaded)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Preview" })).toBeInTheDocument();
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-notes"));
    const [first, second] = vi.mocked(registerWorkerSource).mock.calls;
    expect(second?.slice(1)).toEqual(first?.slice(1));
    expect(second?.[3]).toBe("sealed-evidence");
  });

  it.each(["denied", "name_taken", "unavailable"] as const)("a %s confirm drops the preview", async (status) => {
    vi.mocked(previewWorkerSource).mockResolvedValue(okPreview());
    vi.mocked(registerWorkerSource).mockResolvedValue({ status });
    render(
      <AddWorkerSourceDialog {...PLACE} seed={seed} canListProfiles={false} onClose={() => {}} onAdded={() => {}} />,
    );
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    const confirm = await screen.findByRole("button", { name: "Confirm and add" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);
    expect(await screen.findByText(REGISTER_WORDS[status])).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Preview" })).not.toBeInTheDocument();
    expect(confirm).toBeDisabled();
  });

  it("keeps the preview's status label still while its counter ticks outside the live region", async () => {
    vi.mocked(previewWorkerSource).mockImplementation(() => new Promise(() => {}));
    render(
      <AddWorkerSourceDialog {...PLACE} seed={seed} canListProfiles={false} onClose={() => {}} onAdded={() => {}} />,
    );
    fill();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    const label = "Checking each resource through your account";
    const live = () => screen.getAllByRole("status").find((el) => el.textContent?.includes("Checking"));
    await waitFor(() => expect(live()?.textContent).toBe(label));
    await waitFor(() => expect(screen.getByText("1 s")).toBeInTheDocument(), { timeout: 3000 });
    expect(live()?.textContent).toBe(label);
    expect(screen.getByText("1 s").closest('[role="status"]')).toBeNull();
    expect(screen.getByText("1 s").closest('[aria-hidden="true"]')).not.toBeNull();
  });
});
