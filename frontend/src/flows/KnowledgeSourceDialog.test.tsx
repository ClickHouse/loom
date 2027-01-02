/**
 * Adding a document source checks first — `knowledge.source.add(dry_run)`, nothing
 * stored — and Add sends exactly the form that passed, each kind with its own config.
 * A key is typed into a password field, and no toast, error or text on the page ever
 * carries it. Check probes on open and stops when the dialog closes; Sync now records a
 * request; Retire needs the typed name and keeps the documents unless asked.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  addKnowledgeSource,
  checkKnowledgeSource,
  inspectKnowledgeSource,
  removeKnowledgeSource,
  rotateKnowledgeSource,
  syncKnowledgeSourceNow,
  updateKnowledgeSource,
} from "../api/knowledgeSources";
import type { CodeRepoSummary } from "../api/code";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { listTimeTitle } from "../lib/format";
import { sharedCodeRepos } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import {
  ATTENDEES_ONLY_TEXT,
  PER_ITEM_MINING_LINE,
  ROLLING_NOT_MINED,
  notRemovedForGoodMessage,
  PRIVACY_WORDS,
  RECORDING_PER_ITEM_LINE,
  REMOVAL_WORDS,
  sourceAddBody,
  type AccessRule,
  type KnowledgeSource,
  type KnowledgeSourceSyncNowResult,
  type KnowledgeSourceTranscription,
  type SourceForm,
  type WorkerKind,
} from "../lib/knowledgeSources";
import { DUPLICATE_REASON_LABEL } from "../lib/sourceCovering";
import { axeViolations, unlabeledControls } from "../test/axe";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";
import {
  AddSourceDialog,
  CheckSourceDialog,
  RetireSourceDialog,
  ROLLING_RETIRE_DESCRIPTION,
  RotateSourceDialog,
  SyncNowDialog,
} from "./KnowledgeSourceDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/knowledgeSources")>();
  return {
    ...actual,
    addKnowledgeSource: vi.fn(),
    checkKnowledgeSource: vi.fn(),
    inspectKnowledgeSource: vi.fn(async () => {
      throw new Error("unread");
    }),
    removeKnowledgeSource: vi.fn(),
    rotateKnowledgeSource: vi.fn(),
    syncKnowledgeSourceNow: vi.fn(),
    updateKnowledgeSource: vi.fn(),
  };
});
vi.mock("../components/Toast", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../components/Toast")>();
  return { ...actual, toast: vi.fn() };
});
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const SECRET = "secret-value-7f3a";
const KEY = `{"type": "service_account", "private_key": "${SECRET}"}`;
const ZOOM_KEY = JSON.stringify({ account_id: "account", client_id: "client", client_secret: SECRET });
const FOLDER = "1AbCdEfGhIjKlMnOp";
const NS = { org: "o", namespace: "code-x" };

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const refused = () =>
  new ApiError({ status: 400, code: "CREDENTIAL_REFUSED", message: "the source refused the credential: http_401" });
const selfServiceOff = () =>
  new ApiError({
    status: 422,
    code: "SELF_SERVICE_OFF",
    message:
      "adding a document source or rotating its credential is off on this deployment " +
      "(LOOM_KNOWLEDGE_SOURCE_SELF_SERVICE_ENABLED); ask the operator",
  });

/** Nothing the page shows — its text, a field's value outside the password input, a
 *  toast — carries the key. */
function expectKeyNowhere() {
  expect(document.body.textContent ?? "").not.toContain(SECRET);
  for (const el of document.querySelectorAll("input, textarea")) {
    if ((el as HTMLInputElement).type !== "password") expect((el as HTMLInputElement).value).not.toContain(SECRET);
  }
  for (const call of vi.mocked(toast).mock.calls) expect(String(call[0])).not.toContain(SECRET);
}

async function fill() {
  const user = userEvent.setup();
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "design-docs" } });
  await user.click(screen.getByLabelText(/^Folders/));
  await user.paste(FOLDER);
  fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: KEY } });
}

/** A page store's source, which is mined unless its switch is turned off. */
async function fillPages() {
  fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "wiki" } });
  const user = userEvent.setup();
  await user.click(screen.getByRole("textbox", { name: /^Pages/ }));
  await user.paste(`https://www.notion.so/team/Home-${PAGE}`);
  fireEvent.change(screen.getByLabelText(/^Integration token/), { target: { value: SECRET } });
}

/** A shared-credential source's rule, as the server states it on a dry run. */
const SHARED_RULE: AccessRule = {
  reader_policy: "collection_wide",
  reason: "",
  stores_copy: true,
  later_matches: true,
  limits: [],
};

/** An add answer; `stated` replaces the rule it carries, and `{}` is a server that sends none. */
const addResult = (dryRun: boolean, stated: { access_rule?: AccessRule | null } = { access_rule: SHARED_RULE }) => ({
  name: "design-docs",
  kind: "gdrive",
  namespace: "code-x",
  config: {},
  probe: { documents: 12, more: false, sample: ["Storage design"] },
  dry_run: dryRun,
  ...stated,
});

const codeRepo = (name: string, over: Partial<CodeRepoSummary> = {}) =>
  ({
    namespace: `code-${name}`,
    repo: `acme/${name}`,
    repo_key: `github.com/acme/${name}`,
    ...over,
  }) as CodeRepoSummary;

/** Every type a Drive source reads, as All file types writes them, and the keys they send. */
const ALL_PATTERNS =
  "*.gdoc, *.gslides, *.pdf, *.pptx, *.docx, *.gsheet, *.xlsx, *.md, *.txt, *.csv, *.html, *.mp3, *.mp4";
const ALL_KINDS = [
  "docs",
  "slides",
  "pdf",
  "pptx",
  "docx",
  "sheets",
  "xlsx",
  "md",
  "txt",
  "csv",
  "html",
  "audio",
  "video",
];

/** A Drive source's projection past its quota: 30 hours a 28-day window, an hour a day. */
const TRANSCRIPTION: KnowledgeSourceTranscription = {
  audio_hours_per_window: 30,
  window_days: 28,
  daily_quota_hours: 1,
  fits: false,
  files_counted: 30,
  estimated: false,
  cut: false,
  backfill_hours: 30,
  backfill_days: null,
  backfill_days_at_quota: 30,
  cost_usd_per_window: null,
  backfill_cost_usd: null,
  route: "local",
};

/** The dialog after an add an older server stored without a field: Close only, no success
 *  toast, no line offers a retry or shows a wire name, and `onAdded` was told the add is
 *  not complete, so the page toasts no success either. */
function expectAddedWithout(onAdded: ReturnType<typeof vi.fn>) {
  const dialog = screen.getByRole("dialog");
  // The footer's Close, beside the frame's own close button.
  expect(
    within(dialog)
      .getAllByRole("button", { name: "Close" })
      .map((b) => b.textContent),
  ).toContain("Close");
  expect(within(dialog).queryByRole("button", { name: "Add source" })).toBeNull();
  expect(dialog.textContent).not.toMatch(/Try again|_/);
  expect(toast).not.toHaveBeenCalledWith(expect.anything(), "ok");
  expect(onAdded).toHaveBeenCalledTimes(1);
  expect(onAdded.mock.lastCall?.[3]).toBe(false);
}

function renderAdd(onAdded = vi.fn()) {
  render(<AddSourceDialog open onOpenChange={() => {}} {...NS} label="Acme/x" noun="repository" onAdded={onAdded} />);
  return onAdded;
}

const NO_RULE =
  "This server did not say who can read the copies, so the source cannot be added yet. Check again in a moment.";
const FORM_CHANGED = "The account or form changed since the check: check again.";

describe("AddSourceDialog", () => {
  it("checks before it adds, and adds only the form that passed", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    const onAdded = renderAdd();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    await fill();
    expect(screen.getByLabelText(/^Service account key/)).toHaveAttribute("type", "password");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(/lists 12 documents/)).toBeInTheDocument();
    expect(screen.getByText("Storage design")).toBeInTheDocument();
    expect(vi.mocked(addKnowledgeSource).mock.calls[0]?.[2]).toBe(true);
    expect(add).toBeEnabled();

    // A change after the check turns Add off again; undoing it turns Add back on.
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "design-notes" } });
    expect(add).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "design-docs" } });
    expect(add).toBeEnabled();
    fireEvent.click(add);
    // The stored source's answer says everyone who can see the place reads the copies.
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-docs", undefined, true, true, ""));
    expect(vi.mocked(addKnowledgeSource).mock.calls[1]?.[2]).toBe(false);
    expectKeyNowhere();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a check of an upstream another source already reads does not say so, when
  // typing the reason for keeping both throws the check away, or when Add does not send it.
  it("warns of an upstream already registered and sends the reason for keeping both", async () => {
    const warning = {
      code: "already_registered",
      message: "this upstream is already registered as eng/wiki",
      registrations: [{ namespace: "eng", name: "wiki" }],
      hidden: 0,
    };
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      warnings: [warning],
    }));
    renderAdd();
    await fill();
    expect(screen.queryByLabelText(DUPLICATE_REASON_LABEL)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(warning.message)).toBeInTheDocument();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeEnabled();
    fireEvent.change(screen.getByLabelText(DUPLICATE_REASON_LABEL), { target: { value: " a second path " } });
    expect(add).toBeEnabled();
    fireEvent.click(add);
    await waitFor(() => expect(vi.mocked(addKnowledgeSource)).toHaveBeenCalledTimes(2));
    const sent = vi.mocked(addKnowledgeSource).mock.calls[1]?.[1];
    expect(sent && sourceAddBody("acme", "x", sent, false)).toMatchObject({ duplicate_reason: "a second path" });
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when an older server's add that dropped the reason for keeping both reads as
  // stored, or names the field in words other than the dialog's own.
  it("says the source was added without the reason for keeping both", async () => {
    const warning = { code: "already_registered", message: "this upstream is already registered", registrations: [] };
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      warnings: [warning],
      ...(dryRun ? {} : { ignored_args: ["duplicate_reason"] }),
    }));
    const onAdded = renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    fireEvent.change(await screen.findByLabelText(DUPLICATE_REASON_LABEL), { target: { value: "a second path" } });
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    const line = await screen.findByText("Added without the reason for keeping both.");
    expect(line.closest('[role="status"]')).not.toBeNull();
    expect(sentBody(1)).toMatchObject({ duplicate_reason: "a second path", dry_run: false });
    expectAddedWithout(onAdded);
  });

  // Fails when the check of a source with audio or video hides what transcribing it would
  // take, or shows a quota the window passes as anything but a warning.
  it("shows what transcribing the source's media would take on its check", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      transcription: dryRun ? TRANSCRIPTION : null,
    }));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(/lists 12 documents/)).toBeInTheDocument();
    const window = "About 30.0 h of audio to transcribe every 28 days; this namespace transcribes up to 1.0 h a day.";
    expect(screen.getByText(window).tagName).toBe("P");
    expect(screen.getByText(window).closest("[data-testid='click-alert']")).toBeNull();
    expect(
      screen.getByText("First sync: about 30.0 h of audio, about 30 days at the daily quota."),
    ).toBeInTheDocument();
    const warning = screen.getByText(/^That is more than the daily quota transcribes in 28 days/);
    expect(warning).toHaveTextContent("copies expire before");
    expect(warning.closest("[data-testid='click-alert']")).not.toBeNull();
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("a repository card keeps its fixed destination and title", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    // No destinations are passed: the place is the card's, said in the title and as a fixed line.
    expect(screen.getByRole("dialog", { name: "Add a document source · Acme/x" })).toBeInTheDocument();
    expect(screen.getByText("Acme/x", { selector: "strong" }).parentElement).toHaveTextContent("Destination: Acme/x");
    expect(
      screen.getByText(
        "The source is added here. To add it somewhere else, close this dialog and open Add a source from that place.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Destination/ })).toBeNull();
    for (const radio of screen.getAllByRole("radio")) expect(radio).toBeEnabled();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const probe = await screen.findByText(/lists 12 documents/);
    // The review names no destination of its own, and every call goes to the card's namespace.
    expect(probe.closest('[role="status"]')).not.toHaveTextContent("Of the people who can see");
    expect(vi.mocked(addKnowledgeSource).mock.calls.map(([id]) => id)).toEqual([NS]);
  });

  it("file types retyped in another order leave the checked form, so Add stays on", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    const add = screen.getByRole("button", { name: "Add source" });
    const field = screen.getByRole("textbox", { name: "File types to pull" });
    expect(field).toHaveValue("*.gdoc, *.gslides, *.pdf, *.pptx");
    fireEvent.change(field, { target: { value: "*.gdoc, *.gslides, *.pdf" } });
    expect(add).toBeDisabled();
    fireEvent.change(field, { target: { value: "PPTX .pdf *.GSLIDES *.gdoc" } });
    expect(add).toBeEnabled();
  });

  // Fails when a pattern the form refuses, which adds no key to the body the check read,
  // leaves Add on beside the field's error.
  it.each([
    "*.gdoc, *.gslides, *.pdf, *.pptx, *.zip",
    "*.gdoc, *.gslides, *.pdf, *.pptx *",
    "*.gdoc; *.gslides; *.pdf; *.pptx; report.pdf",
  ])("a passed check does not leave Add on once the file types read %s", async (typed) => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeEnabled();
    const field = screen.getByRole("textbox", { name: "File types to pull" });
    fireEvent.change(field, { target: { value: typed } });
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(add).toBeDisabled();
    fireEvent.click(add);
    expect(vi.mocked(addKnowledgeSource)).toHaveBeenCalledTimes(1);
    // Taking the refused pattern out gives the checked form back.
    fireEvent.change(field, { target: { value: "*.gdoc, *.gslides, *.pdf, *.pptx" } });
    expect(add).toBeEnabled();
  });

  it("names a file type Loom can't read under the field, and keeps Check off until it is gone", async () => {
    renderAdd();
    await fill();
    const check = screen.getByRole("button", { name: "Check" });
    const field = screen.getByRole("textbox", { name: "File types to pull" });
    expect(check).toBeEnabled();
    expect(field).not.toHaveAttribute("aria-invalid");

    fireEvent.change(field, { target: { value: "*.pdf, *.zip" } });
    const supported =
      "Use *.gdoc, *.gslides, *.pdf, *.pptx, *.docx, *.gsheet, *.xlsx, *.md, *.txt, *.csv, *.html, *.mp3 or *.mp4.";
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(field).toHaveAccessibleDescription(
      `Separate them with commas, semicolons or spaces. Each names a type as Drive lists it: Google Docs, Slides and Sheets files are *.gdoc, *.gslides and *.gsheet. Loom can't read .zip files from Drive. ${supported}`,
    );
    expect(check).toBeDisabled();
    // The list under the form names the refusal once, without the types the field lists.
    expect(within(screen.getByRole("list", { name: "Before checking" })).getByRole("listitem")).toHaveTextContent(
      /^Loom can't read \.zip files from Drive\.$/,
    );

    fireEvent.change(field, { target: { value: "**/*.pdf" } });
    expect(field).toHaveAccessibleDescription(
      expect.stringContaining(
        `**/*.pdf is not a file type: name each file type, such as *.pdf, not a file name, a path or a wildcard. ${supported}`,
      ),
    );
    expect(check).toBeDisabled();

    fireEvent.change(field, { target: { value: "" } });
    expect(field).toHaveAccessibleDescription(expect.stringMatching(/Name at least one file type\.$/));
    expect(check).toBeDisabled();

    fireEvent.change(field, { target: { value: "*.markdown .HTM" } });
    expect(field).not.toHaveAttribute("aria-invalid");
    expect(check).toBeEnabled();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when one audio extension turns on the transcription of every audio file in the
  // folders with nothing under the field to say so.
  it("says under the field that an audio extension transcribes every audio file", async () => {
    renderAdd();
    await fill();
    const field = screen.getByRole("textbox", { name: "File types to pull" });
    const notice = /^Every audio file is pulled, whatever its extension, and transcribed/;
    expect(screen.queryByText(notice)).toBeNull();
    fireEvent.change(field, { target: { value: "*.pdf, *.wav" } });
    expect(screen.getByText(notice)).toBeInTheDocument();
    expect(field).toHaveAccessibleDescription(expect.stringContaining("Every audio file is pulled"));
    fireEvent.change(field, { target: { value: "*.pdf" } });
    expect(screen.queryByText(notice)).toBeNull();
  });

  it("a type's chip adds its pattern, and Use the default file types puts them back", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    const field = screen.getByRole("textbox", { name: "File types to pull" });
    const chips = within(screen.getByRole("group", { name: "Add a file type" }));
    // The types the field names already are off.
    expect(chips.getByRole("button", { name: "Add *.gdoc" })).toBeDisabled();
    expect(chips.getByRole("button", { name: "Add *.gsheet" })).toBeEnabled();

    fireEvent.change(field, { target: { value: "*.pdf" } });
    fireEvent.click(chips.getByRole("button", { name: "Add *.gsheet" }));
    expect(field).toHaveValue("*.pdf, *.gsheet");
    expect(chips.getByRole("button", { name: "Add *.gsheet" })).toBeDisabled();
    fireEvent.click(chips.getByRole("button", { name: "Add *.md" }));
    expect(field).toHaveValue("*.pdf, *.gsheet, *.md");

    // The check sends the keys the patterns name, in the server's order.
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    const sent = vi.mocked(addKnowledgeSource).mock.calls[0]?.[1] as SourceForm;
    expect(sourceAddBody("o", "code-x", sent, true)).toMatchObject({
      config: { folder_ids: [FOLDER], include: ["pdf", "sheets", "md"] },
    });

    // An empty field shows an example, not the defaults it would seem to hold.
    fireEvent.change(field, { target: { value: "" } });
    expect(field).toHaveAttribute("placeholder", "*.pdf, *.gdoc");
    // The action that puts the defaults back is no chip: it adds no type.
    expect(chips.queryByRole("button", { name: /default/i })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Use the default file types" }));
    expect(field).toHaveValue("*.gdoc, *.gslides, *.pdf, *.pptx");
  });

  // Fails when a chip pressed from the keyboard, which turns off with its pattern added,
  // drops the focus to the page.
  it("a chip pressed from the keyboard hands the focus to the field it added to", async () => {
    const user = userEvent.setup();
    renderAdd();
    await fill();
    const field = screen.getByRole("textbox", { name: "File types to pull" });
    const chip = within(screen.getByRole("group", { name: "Add a file type" })).getByRole("button", {
      name: "Add *.csv",
    });
    chip.focus();
    await user.keyboard("{Enter}");
    expect(field).toHaveValue("*.gdoc, *.gslides, *.pdf, *.pptx, *.csv");
    expect(chip).toBeDisabled();
    expect(document.activeElement).toBe(field);
  });

  // Fails when All file types leaves out a type the server reads or sends one out of its
  // order, stops reflecting the field, or hides what Check says about transcribing the
  // audio and video it names: no transcriber on this deployment is a flag, not a refusal.
  it("All file types names every type, sends them all, and Check flags a deployment with no transcriber", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, f, dryRun) => ({
      ...addResult(dryRun),
      transcription: dryRun && /\*\.mp3/.test(f.fileTypes) ? { ...TRANSCRIPTION, route: "none" as const } : null,
    }));
    renderAdd();
    await fill();
    const field = screen.getByRole("textbox", { name: "File types to pull" });
    const all = screen.getByRole("checkbox", { name: "All file types" });
    const chips = within(screen.getByRole("group", { name: "Add a file type" }));
    expect(all).toHaveAccessibleDescription(
      "Every type Loom reads from Drive, audio and video included. Any other file, such as an image or an archive, is skipped.",
    );
    // The four defaults are some of the types.
    expect(all).toBePartiallyChecked();

    fireEvent.click(all);
    expect(field).toHaveValue(ALL_PATTERNS);
    expect(all).toBeChecked();
    for (const chip of chips.getAllByRole("button")) expect(chip).toBeDisabled();
    // What transcribing them takes is the field's own line, said once, not the checkbox's.
    expect(field).toHaveAccessibleDescription(
      expect.stringContaining(
        "Every audio and video file is pulled, whatever its extension, and transcribed where this deployment has a speech-to-text service it can run or pay for and a daily quota above 0 for this namespace; Check warns when it has none.",
      ),
    );
    expect(document.body.textContent?.match(/transcribed/g)).toHaveLength(1);

    // The check sends each type by name, in the server's order, and says that nothing would
    // be transcribed here; Add stays on.
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    const sent = vi.mocked(addKnowledgeSource).mock.calls[0]?.[1] as SourceForm;
    expect(sourceAddBody("o", "code-x", sent, true)).toMatchObject({
      config: { folder_ids: [FOLDER], include: ALL_KINDS },
    });
    const warning = screen.getByText(/^No transcriber serves audio or video on this deployment/);
    expect(warning.closest("[data-testid='click-alert']")).not.toBeNull();
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();

    // Unticked, the field holds what it held at the tick: here the defaults.
    fireEvent.click(all);
    expect(field).toHaveValue("*.gdoc, *.gslides, *.pdf, *.pptx");
    expect(field).not.toHaveAttribute("aria-invalid");
    expect(all).toBePartiallyChecked();

    // The checkbox follows what the field names, however it was typed.
    fireEvent.change(field, { target: { value: "" } });
    expect(all).not.toBeChecked();
    expect(all).not.toBePartiallyChecked();
    fireEvent.change(field, { target: { value: "WAV mov html csv txt md xlsx gsheet docx pptx pdf gslides gdoc" } });
    expect(all).toBeChecked();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a server whose replicas do not all read the newer types yet refuses the add
  // and the dialog drops the form or hides why.
  it("an add of All file types refused until every server is upgraded says so and keeps the form", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => {
      if (dryRun) return addResult(dryRun);
      throw new ApiError({
        status: 503,
        code: "OVERLOADED",
        message: "not every Loom server runs this version yet; try again in a minute",
        detail: { reason: "rollout_incomplete", retry_after_s: 30 },
      });
    });
    const onAdded = renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("checkbox", { name: "All file types" }));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    expect(
      await screen.findByText("Loom is finishing an upgrade on its servers; try again in a minute."),
    ).toBeVisible();
    expect(onAdded).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox", { name: "File types to pull" })).toHaveValue(ALL_PATTERNS);
  });

  // Fails when unticking drops the types the admin named before the tick, or puts back an
  // earlier field after the field stopped naming every type.
  it("unticked, All file types puts back the admin's own types while the tick holds", async () => {
    renderAdd();
    await fill();
    const field = screen.getByRole("textbox", { name: "File types to pull" });
    const all = screen.getByRole("checkbox", { name: "All file types" });
    const chips = within(screen.getByRole("group", { name: "Add a file type" }));
    fireEvent.change(field, { target: { value: "*.pdf, *.wav" } });
    fireEvent.click(all);
    expect(field).toHaveValue(ALL_PATTERNS);
    fireEvent.click(all);
    expect(field).toHaveValue("*.pdf, *.wav");

    // Once the field stops naming every type, the earlier field is gone: a later untick
    // gives the defaults.
    fireEvent.click(all);
    fireEvent.change(field, { target: { value: ALL_PATTERNS.replace(", *.html", "") } });
    expect(all).toBePartiallyChecked();
    fireEvent.click(chips.getByRole("button", { name: "Add *.html" }));
    expect(all).toBeChecked();
    fireEvent.click(all);
    expect(field).toHaveValue("*.gdoc, *.gslides, *.pdf, *.pptx");
  });

  // Fails when the text saved at the tick lives in a part of the form that a switch between
  // Enter IDs and Paste links mounts again, so the untick gives the defaults.
  it("unticked after a switch to Paste links, All file types still puts back the earlier types", async () => {
    renderAdd();
    await fill();
    fireEvent.change(screen.getByRole("textbox", { name: "File types to pull" }), {
      target: { value: "*.pdf, *.wav" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "All file types" }));
    fireEvent.click(screen.getByRole("radio", { name: "Paste links" }));
    expect(screen.getByRole("textbox", { name: "File types to pull" })).toHaveValue(ALL_PATTERNS);
    fireEvent.click(screen.getByRole("checkbox", { name: "All file types" }));
    expect(screen.getByRole("textbox", { name: "File types to pull" })).toHaveValue("*.pdf, *.wav");
  });

  // Fails when a pattern Loom can't read unticks the box, or when the defaults put back
  // while it is ticked leave the earlier text for a later untick.
  it("All file types stays ticked beside a refused pattern, and the defaults put back drop the earlier text", async () => {
    renderAdd();
    await fill();
    const field = screen.getByRole("textbox", { name: "File types to pull" });
    const all = screen.getByRole("checkbox", { name: "All file types" });
    fireEvent.change(field, { target: { value: `${ALL_PATTERNS}, *.zip` } });
    expect(all).toBeChecked();
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(field).toHaveAccessibleDescription(expect.stringContaining("Loom can't read .zip files from Drive."));
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();

    fireEvent.change(field, { target: { value: "*.pdf" } });
    fireEvent.click(all);
    fireEvent.click(screen.getByRole("button", { name: "Use the default file types" }));
    expect(field).toHaveValue("*.gdoc, *.gslides, *.pdf, *.pptx");
    expect(all).toBePartiallyChecked();
    // Every type named again by hand is no tick: unticking gives the defaults, not *.pdf.
    fireEvent.change(field, { target: { value: ALL_PATTERNS } });
    expect(all).toBeChecked();
    fireEvent.click(all);
    expect(field).toHaveValue("*.gdoc, *.gslides, *.pdf, *.pptx");
  });

  it("shows All file types beside pasted Drive links too", () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Paste links" }));
    expect(screen.getByRole("textbox", { name: "Content links (one per line)" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "All file types" }));
    expect(screen.getByRole("textbox", { name: "File types to pull" })).toHaveValue(ALL_PATTERNS);
  });

  it("shows a refused check, keeps Add off, and the key appears nowhere", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(refused());
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("refused the credential");
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expectKeyNowhere();
  });

  it("words a self-service refusal by the document source it refused, not repositories", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(selfServiceOff());
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The operator turned this off");
    expect(alert).toHaveTextContent("adding a document source");
    expect(alert).not.toHaveTextContent(/repositor/i);
    expectKeyNowhere();
  });

  it("a refused add keeps the passed check, so Add can be tried again", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => {
      if (dryRun) return addResult(true);
      throw new ApiError({ status: 503, code: "OVERLOADED", message: "the namespace's sources are busy" });
    });
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    const add = screen.getByRole("button", { name: "Add source" });
    fireEvent.click(add);
    expect(await screen.findByRole("alert")).toHaveTextContent("busy");
    expect(add).toBeEnabled();
    expect(screen.getByText(/lists 12 documents/)).toBeInTheDocument();
    expectKeyNowhere();
  });

  it("shows the rule the check answered", async () => {
    const access_rule: AccessRule = {
      reader_policy: "source_permission_checked",
      reason: "",
      stores_copy: true,
      later_matches: false,
      limits: ["groups_not_expanded", "link_shares_not_read"],
    };
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, { access_rule }));
    renderAdd();
    await fill();
    // Before a check the dialog states no rule of its own for the answer to contradict.
    expect(screen.queryByText(/Someone reads a copy only if/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const probe = await screen.findByText(/lists 12 documents/);
    const review = probe.closest('[role="status"]');
    expect([...(review?.querySelectorAll("p") ?? [])].map((line) => line.textContent)).toEqual([
      "The key reads the folders: design-docs lists 12 documents.",
      "Someone reads a copy only if they can see this repository and the provider's permissions, as Loom last listed them, also admit them.",
      "A file shared only with a group is shown to no one through that group.",
      "A file shared only by link is shown to no one through the link.",
      "Only the files selected are imported.",
    ]);
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
    expect(screen.queryByText(NO_RULE)).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("a rule that says nobody reads the copies for now still lets the source be added", async () => {
    const access_rule: AccessRule = { reader_policy: "unavailable", reason: "auth_off", stores_copy: true, limits: [] };
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, { access_rule }));
    const onAdded = renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(
      await screen.findByText("Nobody can read the copies while sign-in is off on this deployment."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-docs", undefined, false, true, ""));
  });

  it.each<[string, { access_rule?: AccessRule | null }]>([
    // A server one release behind sends no such field.
    ["no rule", {}],
    ["a null rule", { access_rule: null }],
    [
      "a rule it does not state",
      { access_rule: { reader_policy: "not_stated", reason: "", stores_copy: null, limits: [] } },
    ],
  ])("a server that states %s keeps Add off and says so", async (_name, stated) => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, stated));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    // The probe passed and is shown; only the rule is missing, and none is worded for it.
    const probe = await screen.findByText(/lists 12 documents/);
    expect(probe.closest('[role="status"]')?.querySelectorAll("p")).toHaveLength(1);
    expect(screen.getByText(NO_RULE)).toHaveAttribute("role", "status");
    expect(screen.queryByText(FORM_CHANGED)).toBeNull();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    fireEvent.click(add);
    expect(addKnowledgeSource).toHaveBeenCalledTimes(1);

    // The same form checked again by a server that states the rule can be added.
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(add).toBeEnabled());
    expect(screen.queryByText(NO_RULE)).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("an unknown policy keeps Add off", async () => {
    const access_rule: AccessRule = { reader_policy: "a_later_policy", reason: "", stores_copy: true, limits: [] };
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, { access_rule }));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(NO_RULE)).toHaveAttribute("role", "status");
    expect(screen.queryByText(FORM_CHANGED)).toBeNull();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    fireEvent.click(add);
    expect(addKnowledgeSource).toHaveBeenCalledTimes(1);
  });

  // A shared source's documents describe a repository the person reads: each is tagged with
  // it, so the names it writes as code become anchors there (FR-1).
  it("sends the repository a shared source's documents describe, and none by default", async () => {
    vi.mocked(sharedCodeRepos).mockResolvedValue([codeRepo("api"), codeRepo("secret", { readable: false })]);
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    const select = await screen.findByLabelText("Repository its documents describe");
    expect(select).toHaveTextContent("None");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(sentBody(0)).not.toHaveProperty("repo");
    await userEvent.click(select);
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    expect(within(options).queryByText("acme/secret")).toBeNull();
    await userEvent.click(within(options).getByText("acme/api"));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ repo: "github.com/acme/api", dry_run: true });
    expect(await axeViolations(document.body)).toEqual([]);
    // A connected account's source takes no repository here.
    fireEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    expect(screen.queryByLabelText("Repository its documents describe")).toBeNull();
  });

  // Fails when a tier of the source's own is not sent, the reason field shows before the
  // deployment's tier is known, a tier refusal shows the server's words in place of the
  // alert composed from its tiers, or the check sent again leaves the reason out.
  it("asks for an override reason once a refused check names the deployment's tier", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, f, dryRun) => {
      if (f.tier === "staging" && !f.tierReason.trim())
        throw new ApiError({
          status: 422,
          code: "VALIDATION_FAILED",
          message: "the server's own words",
          detail: { reason: "tier_mismatch", tier: "staging", deployment_tier: "production" },
        });
      return addResult(dryRun);
    });
    renderAdd();
    await fill();
    const select = await screen.findByLabelText("Environment tier");
    expect(select).toHaveTextContent("This deployment's tier");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(sentBody(0)).not.toHaveProperty("tier");
    await pickTier("Staging");
    expect(screen.queryByLabelText(/^Override reason/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(
      await screen.findByText(
        "This source's tier is staging and this deployment's tier is production. Choose tier production, or record why it belongs here.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/the server's own words/)).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.change(screen.getByLabelText(/^Override reason/), { target: { value: "kept for a drill" } });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(3));
    expect(sentBody(2)).toMatchObject({ tier: "staging", tier_override_reason: "kept for a drill", dry_run: true });
  });

  // Fails when a check's answer, which names the deployment's tier, leaves the reason field
  // hidden for a tier that differs from it, or shows it for the deployment's own tier.
  it("shows the reason field for a tier other than the one a check named", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      tier_check: { state: "inherited", tier: "production", deployment_tier: "production" },
    }));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    await pickTier("Development");
    expect(screen.getByLabelText(/^Override reason/)).toBeInTheDocument();
    await pickTier("Production");
    expect(screen.queryByLabelText(/^Override reason/)).toBeNull();
  });

  it("says the source was added without the repository, as a warning with Close", async () => {
    vi.mocked(sharedCodeRepos).mockResolvedValue([codeRepo("api")]);
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      ...(dryRun ? {} : { ignored_args: ["repo"] }),
    }));
    const onAdded = renderAdd();
    await fill();
    await userEvent.click(await screen.findByLabelText("Repository its documents describe"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText("acme/api"));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-docs", undefined, true, false, ""));
    expect(sentBody(1)).toMatchObject({ repo: "github.com/acme/api", dry_run: false });
    expect(await screen.findByRole("status", { name: "" })).toHaveTextContent("Added without the repository.");
    expectAddedWithout(onAdded);
  });

  async function chooseMining(label: string) {
    await userEvent.click(await screen.findByLabelText("Mine decisions from these documents"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText(label));
  }

  // Fails when a field the add sent outside a fixed list reads as stored, or its line
  // offers a step no control takes.
  it("says the source was added without the mining switch it sent", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      ...(dryRun ? {} : { ignored_args: ["mine_decisions"] }),
    }));
    const onAdded = renderAdd();
    await fillPages();
    await chooseMining("Off");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    const line = await screen.findByText("Added without Mine decisions from these documents.");
    expect(line.closest('[role="status"]')).not.toBeNull();
    expect(sentBody(1)).toMatchObject({ mine_decisions: false, dry_run: false });
    expectAddedWithout(onAdded);
  });

  // Fails when the add's confirmation leaves out the switch the server chose by default,
  // or names one the form sent.
  it("passes the default the server took for the mining switch to the confirmation", async () => {
    const applied = [
      {
        field: "mine_decisions",
        requested: null,
        served: false,
        setting: "knowledge_mine_decisions_default_origins",
        reason: "default",
      },
    ];
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      ...(dryRun ? {} : { applied, mining_origin: "document" }),
    }));
    const onAdded = renderAdd();
    await fillPages();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() =>
      expect(onAdded).toHaveBeenCalledWith(
        "design-docs",
        undefined,
        true,
        true,
        "Decision mining: off by default for document sources until their decision quality check passes",
      ),
    );
    expect(sentBody(1)).not.toHaveProperty("mine_decisions");
  });

  it("keeps the form-changed line for a form that changed, not for a missing rule", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, {}));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(NO_RULE);
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "design-notes" } });
    expect(screen.getByText(FORM_CHANGED)).toBeInTheDocument();
    expect(screen.queryByText(NO_RULE)).toBeNull();
  });

  // The form cannot know the origin's default: a choice it did not make is never sent, one
  // it made is sent as made, and a source that is never mined offers none.
  it("sends no mining switch by default, true or false once chosen, and none for a source never mined", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    // A Drive source is rolling, mined only once turned on: its switch starts off, and
    // says what turning it on purges and the shortest window it needs.
    await fill();
    const drive = screen.getByRole("switch", { name: MINING });
    expect(drive).not.toBeChecked();
    expect(drive).toBeEnabled();
    expect(
      screen.getByText(
        /^On: decisions and what is derived from them are purged with the window, even when confirmed\. Needs a window of at least 4 days\.$/,
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(sentBody(0)).not.toHaveProperty("mine_decisions");
    await userEvent.click(drive);
    expect(drive).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ mine_decisions: true, dry_run: true });
    cleanup();
    vi.mocked(addKnowledgeSource).mockClear();

    renderAdd();
    await fillPages();
    expect(screen.getByText("Default for this kind of source")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(sentBody(0)).not.toHaveProperty("mine_decisions");
    await chooseMining("On");
    // The check answered for the form with the default.
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled());
    expect(sentBody(1)).toMatchObject({ mine_decisions: true, dry_run: true });
    await chooseMining("Off");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(4));
    expect(sentBody(3)).toMatchObject({ mine_decisions: false, dry_run: false });
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
    cleanup();

    // A connected account's copies are mirrored and never mined: no control.
    renderAdd();
    await fillPages();
    fireEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    expect(screen.queryByLabelText(MINING)).toBeNull();
  });

  async function chooseAuthorTags(label: string) {
    await userEvent.click(await screen.findByLabelText("Author tags"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText(label));
  }

  // An option the request dropped would leave the kind's default; one sent for the kind's
  // default would store a value the person never chose; one shown for a connected account's
  // source would offer a choice the server refuses.
  it("the author tags are sent only once chosen, on add and on edit", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(sentBody(0)).not.toHaveProperty("kind_options");
    await chooseAuthorTags("On");
    // The check did not read the option: the add stays on.
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ kind_options: { author_tags: true }, dry_run: false });
    expect(unlabeledControls(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    expect(screen.queryByLabelText("Author tags")).toBeNull();
    cleanup();

    vi.mocked(updateKnowledgeSource).mockResolvedValue({
      ...addResult(false),
      items: [],
      include: [],
      added: [],
      removed: [],
    });
    const edit = (source: KnowledgeSource) =>
      render(<EditSourceItemsDialog {...NS} source={source} canManage onClose={() => {}} onUpdated={() => {}} />);
    edit({ ...EDITED, kind_options: { author_tags: null }, author_tag_types: [] });
    await chooseAuthorTags("Off");
    await userEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(await screen.findByText(/author tags turned off\./)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "decks", {
      kind_options: { author_tags: false },
    });
    cleanup();
    // A stored value is not offered back to the kind's default, which an update cannot send.
    edit({ ...EDITED, kind_options: { author_tags: true }, author_tag_types: ["", "meeting_transcript"] });
    await userEvent.click(await screen.findByLabelText("Author tags"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    expect(within(options).queryByText("Kind default")).toBeNull();
    cleanup();
    // A source that takes no options, and an older server's answer, have no select.
    edit({ ...EDITED, kind_options: null });
    expect(screen.queryByLabelText("Author tags")).toBeNull();
    cleanup();
    edit(EDITED);
    expect(screen.queryByLabelText("Author tags")).toBeNull();
  });

  // A first sync without the comments asked for would wait for each file's next change to
  // add them; a box shown for a connected account's source would offer what is refused.
  it("sends the comments choice on a shared Drive add only when ticked", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    const box = screen.getByRole("checkbox", { name: "Comments" });
    expect(box).not.toBeChecked();
    expect(screen.getByText(/ends with its comments and their replies, at most 500/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(sentBody(0)).not.toHaveProperty("kind_options");
    await userEvent.click(box);
    // The check did not read the option: the add stays on.
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ kind_options: { include_comments: true }, dry_run: false });
    expect(unlabeledControls(document.body)).toEqual([]);
    cleanup();

    vi.mocked(addKnowledgeSource).mockClear();
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).not.toHaveProperty("kind_options");
    fireEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    expect(screen.queryByRole("checkbox", { name: "Comments" })).toBeNull();
  });
});

const MINING = "Mine decisions from these documents";
/** A source as the list answers it, for the item editor. */
const EDITED: KnowledgeSource = {
  name: "decks",
  kind: "gdrive",
  credential_mode: "shared",
  access: "namespace",
  items: [{ type: "folder", id: FOLDER, recursive: true }],
  include: ["docs"],
  config: {},
  created_by: "",
  created_at: "",
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
};

/** The request body the dialog's `n`th add call sends. */
/** Picks `label` in the add form's environment tier select. */
async function pickTier(label: string) {
  await userEvent.click(screen.getByLabelText("Environment tier"));
  const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await userEvent.click(within(options).getByText(label));
}

function sentBody(n: number) {
  const call = vi.mocked(addKnowledgeSource).mock.calls[n];
  if (!call) throw new Error(`no add call ${n}`);
  return sourceAddBody(call[0].org, call[0].namespace, call[1] as SourceForm, call[2]);
}

const PROJECT = "0f8b2c4e-1a2b-4c3d-8e9f-0123456789ab";
const PAGE = "1a2b3c4d5e6f708192a3b4c5d6e7f809";
const DATABASE = "abcdefabcdefabcdefabcdefabcdef01";

describe("AddSourceDialog's kinds", () => {
  async function typeInto(name: RegExp, text: string) {
    const user = userEvent.setup();
    await user.click(screen.getByRole("textbox", { name }));
    await user.paste(text);
  }

  async function checkAndAdd(lead: RegExp) {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(lead)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toEqual({ ...sentBody(0), dry_run: false });
  }

  it("offers each kind, Google Drive first", () => {
    renderAdd();
    const kinds = within(screen.getByRole("radiogroup", { name: "Kind" }))
      .getAllByRole("radio")
      .map((r) => r.getAttribute("aria-label"));
    expect(kinds).toEqual(["Google Drive", "GitHub issues", "Linear", "Notion", "Zoom transcripts", "Slack channels"]);
    expect(screen.getByRole("radio", { name: "Google Drive" })).toHaveAttribute("aria-checked", "true");
  });

  it("adds a project tracker's projects with a read-only API key", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
    expect(screen.queryByLabelText(/^Folders/)).toBeNull();
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "roadmap" } });
    await typeInto(/^Projects/, PROJECT);
    const key = screen.getByLabelText(/^Read-only API key/);
    expect(key).toHaveAttribute("type", "password");
    fireEvent.change(key, { target: { value: SECRET } });
    await checkAndAdd(/The credential reads the projects: roadmap lists 12 documents/);
    expect(sentBody(0)).toEqual({
      org: "o",
      namespace: "code-x",
      name: "roadmap",
      kind: "linear",
      config: { project_ids: [PROJECT] },
      credential: SECRET,
      dry_run: true,
    });
    expectKeyNowhere();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("adds a page store's pages and databases with an integration token", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "wiki" } });
    await typeInto(/^Pages/, `https://www.notion.so/team/Home-${PAGE}`);
    await typeInto(/^Databases/, DATABASE);
    const token = screen.getByLabelText(/^Integration token/);
    expect(token).toHaveAttribute("type", "password");
    fireEvent.change(token, { target: { value: SECRET } });
    await checkAndAdd(/The token reads the pages and databases: wiki lists 12 documents/);
    expect(sentBody(0)).toMatchObject({
      kind: "notion",
      config: { page_ids: [PAGE], database_ids: [DATABASE] },
      credential: SECRET,
    });
    expectKeyNowhere();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("adds Zoom meetings without a provider choice", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    expect(screen.queryByRole("radio", { name: "meet" })).toBeNull();
    expect(screen.queryByRole("radio", { name: "zoom" })).toBeNull();
    expect(screen.queryByLabelText(/^Meeting spaces/)).toBeNull();
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "abc-DEF_1");
    const credential = screen.getByLabelText(/^Read-only credential/);
    expect(credential).toHaveAttribute("type", "password");
    fireEvent.change(credential, { target: { value: ZOOM_KEY } });
    // Space ids are refused before anything is sent.
    expect(screen.getByText(/Not a meeting id \(9-12 digits\): abc-DEF_1/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    await userEvent.setup().clear(screen.getByRole("textbox", { name: /^Meetings/ }));
    await typeInto(/^Meetings/, "81234567890");
    await checkAndAdd(/The credential reads the meetings: standups lists 12 documents/);
    expect(sentBody(0)).toMatchObject({
      kind: "recording",
      config: { provider: "zoom", ids: ["81234567890"] },
      credential: ZOOM_KEY,
    });
    expectKeyNowhere();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  async function choose(label: string, option: string) {
    await userEvent.click(await screen.findByLabelText(label));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText(option));
  }

  /** The recording add's one Who reads control, which is its audience. */
  const whoReads = () => screen.getByRole("radiogroup", { name: "Who reads" });
  const GROUPS = /^Groups on every copy's list/;

  // Fails when a recording add shows an audience select beside Who reads, names its paths
  // otherwise than the Library column, gives Per item another line than a meeting's, starts
  // a scope that reads people on a choice, or says anything of a sharing list.
  it("offers one Who reads for a recording add, which sets its audience", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    const radios = within(whoReads()).getAllByRole("radio");
    expect(radios.map((r) => r.getAttribute("aria-label"))).toEqual(["Collection-wide", "Per item"]);
    expect(radios.map((r) => (r as HTMLInputElement).value)).toEqual(["namespace", "participants"]);
    // Listed meetings start read by the namespace, with Per item offered.
    expect(screen.getByRole("radio", { name: "Collection-wide" })).toBeChecked();
    const perItem = screen.getByRole("radio", { name: "Per item" });
    expect(document.getElementById(perItem.getAttribute("aria-describedby") ?? "")).toHaveTextContent(
      RECORDING_PER_ITEM_LINE,
    );
    expect(screen.queryByRole("combobox", { name: "Who reads the copies" })).toBeNull();
    expect(screen.queryByText("Press Check to see who can read this source.")).toBeNull();
    expect(screen.queryByRole("textbox", { name: GROUPS })).toBeNull();
    await choose("Reads", "Whole account");
    for (const radio of within(whoReads()).getAllByRole("radio")) expect(radio).not.toBeChecked();
    expect(document.body.textContent).not.toMatch(/sharing list/i);
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a collection-wide recording add sends `access`, another audience, or asks
  // for an acknowledgement, or when an older server's offers show a second Who reads.
  it("adds a recording source read collection-wide with no access and no acknowledgement", async () => {
    const offers = [
      { access: "mirrored", needs_ack: false, word: "" },
      { access: "namespace", needs_ack: true, word: "" },
    ];
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      kind: "recording",
      notice: "Meetings recorded in the meeting store are copied.",
      ...(dryRun ? { paths: offers } : {}),
    }));
    const onAdded = renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "calls" } });
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    await choose("Reads", "Whole account");
    fireEvent.click(screen.getByRole("radio", { name: "Collection-wide" }));
    expect(screen.queryByText(ATTENDEES_ONLY_TEXT)).toBeNull();
    expect(screen.queryByRole("textbox", { name: GROUPS })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(screen.getAllByRole("radiogroup", { name: "Who reads" })).toHaveLength(1);
    expect(screen.queryByRole("checkbox", { name: /I acknowledge/ })).toBeNull();
    // The account's people are given the notice whoever reads the copies.
    fireEvent.click(screen.getByRole("checkbox", { name: "I gave this notice to the people whose meetings it reads" }));
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(sentBody(1)).toMatchObject({
      config: { scope: "account", audience: "namespace", participants_notified: true },
      dry_run: false,
    });
    expect(sentBody(0)).not.toHaveProperty("access");
    expect(sentBody(1)).not.toHaveProperty("access");
    expect(vi.mocked(addKnowledgeSource).mock.calls[1]?.[3]).toBeUndefined();
  });

  // Fails when an account is checked before its audience is chosen, when Per item keeps
  // the recording links or the retention fields on, shows another sentence or no groups,
  // or sends `access`, or when Add goes on before the notice is ticked or without the
  // statement in config.
  it("adds a whole account for its attendees once the notice was given", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "calls" } });
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    await choose("Reads", "Whole account");
    expect(screen.queryByRole("textbox", { name: /^Meetings/ })).toBeNull();
    expect(screen.getByText("Choose who reads the copies.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    fireEvent.click(screen.getByRole("radio", { name: "Per item" }));
    expect(screen.getByText(ATTENDEES_ONLY_TEXT)).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: GROUPS })).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Recording links" })).toBeDisabled();
    expect(screen.getByRole("switch", { name: PRIVACY_WORDS.deleteAutomatically })).toBeDisabled();
    const notice = "Meetings recorded or transcribed in the meeting store by everyone in the account are copied.";
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      kind: "recording",
      notice,
      probe: { documents: 12, more: false, sample: [], users: 9000, users_estimated: true },
    }));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(/reads the meetings of about 9000 people/)).toBeInTheDocument();
    expect(screen.getByText(notice)).toBeInTheDocument();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: "I gave this notice to the people whose meetings it reads" }));
    expect(add).toBeEnabled();
    fireEvent.click(add);
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({
      config: { scope: "account", audience: "participants", participants_notified: true },
      dry_run: false,
    });
    expect(sentBody(1)).not.toHaveProperty("recording_links");
    expect(sentBody(1)).not.toHaveProperty("access");
    expect(sentBody(0)).not.toHaveProperty(["config", "participants_notified"]);
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when changing who reads leaves the notice ticked for the check it was given for.
  it("clears the notice's tick when who reads changes", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      kind: "recording",
      notice: "Meetings recorded in the meeting store are copied.",
    }));
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "calls" } });
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    await choose("Reads", "Whole account");
    fireEvent.click(screen.getByRole("radio", { name: "Per item" }));
    const notified = () =>
      screen.getByRole("checkbox", { name: "I gave this notice to the people whose meetings it reads" });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /I gave this notice/ }));
    expect(notified()).toBeChecked();
    fireEvent.click(screen.getByRole("radio", { name: "Collection-wide" }));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("checkbox", { name: /I gave this notice/ })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });

  // Fails when choosing the namespace's readers turns recording links back on or drops
  // a retention the person set, or when Per item leaves either on.
  it("keeps the links and retention a person set until Per item is chosen", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    await choose("Reads", "Whole account");
    const links = () => screen.getByRole("switch", { name: "Recording links" });
    const retention = () => screen.getByRole("switch", { name: PRIVACY_WORDS.deleteAutomatically });
    fireEvent.click(links());
    fireEvent.click(retention());
    fireEvent.click(screen.getByRole("radio", { name: "Collection-wide" }));
    expect(links()).not.toBeChecked();
    expect(retention()).toBeChecked();
    fireEvent.click(screen.getByRole("radio", { name: "Per item" }));
    expect(links()).toBeDisabled();
    expect(retention()).toBeDisabled();
    fireEvent.click(screen.getByRole("radio", { name: "Collection-wide" }));
    expect(links()).toBeEnabled();
    expect(links()).not.toBeChecked();
    expect(retention()).toBeEnabled();
    expect(retention()).not.toBeChecked();
  });

  // Fails when a source kept for each meeting's attendees hides the mining control, does
  // not say who reads its decisions, or drops the choice made.
  it("offers the mining control for a source kept for its attendees, saying who reads its decisions", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "calls" } });
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    await choose("Reads", "Whole account");
    fireEvent.click(screen.getByRole("radio", { name: "Collection-wide" }));
    expect(screen.queryByText(PER_ITEM_MINING_LINE, { exact: false })).toBeNull();
    await choose(MINING, "On");
    fireEvent.click(screen.getByRole("radio", { name: "Per item" }));
    expect(screen.getByLabelText(MINING)).toBeInTheDocument();
    expect(screen.getByText(PER_ITEM_MINING_LINE, { exact: false })).toBeInTheDocument();
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(1));
    expect(sentBody(0)).toMatchObject({ config: { audience: "participants" }, mine_decisions: true });
  });

  it("sends a Zoom source's recording links, on unless turned off, and fails when they were not added", async () => {
    const onAdded = renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    const links = screen.getByRole("switch", { name: "Recording links" });
    expect(links).toBeChecked();
    expect(
      screen.getByText(/People outside your Zoom account may be asked for the recording's passcode/),
    ).toBeInTheDocument();
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? addResult(true) : { ...addResult(false), ignored_args: ["recording_links"] },
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ kind: "recording", recording_links: true, dry_run: false });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Added without recording links. Turn recording links on once every replica runs this build.",
    );
    expectAddedWithout(onAdded);
  });

  it("adds a Zoom source with its links off and warns of nothing an older server ignored", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("switch", { name: "Recording links" }));
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? addResult(true) : { ...addResult(false), ignored_args: ["recording_links"] },
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ recording_links: false });
    expect(screen.queryByText(/Added without/)).toBeNull();
  });

  // Fails when a retention switched on is not sent, sent off, or when a server that
  // ignored it is not reported while the source keeps every document.
  it("sends a retention switched on, and fails when the server did not apply it", async () => {
    const onAdded = renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    const retention = screen.getByRole("switch", { name: "Delete automatically" });
    expect(retention).not.toBeChecked();
    expect(screen.getByText("Transcripts are kept until someone deletes them in Loom.")).toBeInTheDocument();
    fireEvent.click(retention);
    expect(screen.getByRole("spinbutton", { name: /days after the meeting/ })).toHaveValue(30);
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? addResult(true) : { ...addResult(false), ignored_args: ["retention"] },
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(0)).toMatchObject({ retention: { retention_days: 30 }, dry_run: true });
    expect(sentBody(1)).toMatchObject({ retention: { retention_days: 30 }, dry_run: false });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Added without retention. Open Privacy and retention… after the upgrade.",
    );
    expectAddedWithout(onAdded);
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("Retention 30 days"), expect.anything());
  });

  // Fails when one line per field, a repeated next step or a retry is shown for an add an
  // older server stored without both its retention and its links.
  it("says once what an add stored without two fields, each next step once", async () => {
    const onAdded = renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("switch", { name: "Delete automatically" }));
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? addResult(true) : { ...addResult(false), ignored_args: ["recording_links", "retention"] },
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Added without retention and recording links. Open Privacy and retention… after the upgrade. Turn recording links on once every replica runs this build.",
    );
    expectAddedWithout(onAdded);
  });

  // Fails when a Zoom add drops `follow_store`, keeps saying the transcripts stay until
  // someone deletes them, or misreports the reloaded source: an older server drops the
  // nested field without naming it, so only the read-back says it was not applied.
  it.each([
    [false, true],
    [true, false],
  ])("sends follow_store on a Zoom add; the source read back follows: %s, noted: %s", async (following, noted) => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    expect(screen.getByText("Transcripts are kept until someone deletes them in Loom.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("switch", { name: "Delete transcripts Zoom has deleted" }));
    expect(screen.getByText("Transcripts are kept while Zoom has them.")).toBeInTheDocument();
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    vi.mocked(inspectKnowledgeSource).mockResolvedValueOnce({ follow_store: following } as Awaited<
      ReturnType<typeof inspectKnowledgeSource>
    >);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(0)).toMatchObject({ retention: { follow_store: true }, dry_run: true });
    expect(sentBody(1)).toMatchObject({ retention: { follow_store: true }, dry_run: false });
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs"));
    await act(async () => {
      await vi.mocked(inspectKnowledgeSource).mock.results[0]?.value;
    });
    const note =
      "This server can't apply follow-the-store yet. Turn it on in Privacy and retention… after the upgrade.";
    if (noted) expect(toast).toHaveBeenCalledWith(note, "info");
    else expect(toast).not.toHaveBeenCalledWith(note, expect.anything());
  });

  it("adds a source without retention and warns of nothing", async () => {
    renderAdd();
    await fill();
    await checkAndAdd(/The key reads the folders/);
    expect(sentBody(1)).not.toHaveProperty("retention");
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("can't apply retention"), "info");
  });

  // Fails when a Notion source's retention leaves out `all`, or a Slack source can turn on a
  // retention this build does not apply.
  it("names every document on a Notion source and offers a Slack source's retention", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
    fireEvent.click(screen.getByRole("switch", { name: "Delete automatically" }));
    expect(
      screen.getByText(
        "Every document. This source holds no meeting transcripts, so retention applies to every document.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "Slack channels" }));
    expect(screen.getByRole("switch", { name: "Delete automatically" })).toBeEnabled();
    expect(screen.queryByText(/does not apply retention or exclusion rules/)).toBeNull();
  });

  it("routes Meet notes and transcripts through the shared folder form", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    expect(screen.getByText(/For Meet notes and transcripts, choose Google Drive/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("radio", { name: "Google Drive" }));
    expect(screen.getByText(/including Meet notes and transcripts saved as documents/)).toBeInTheDocument();
    expect(screen.getByLabelText(/^Service account key/)).toHaveValue("");
    expect(screen.getByRole("textbox", { name: "File types to pull" })).toHaveValue("*.gdoc, *.gslides, *.pdf, *.pptx");
    await fill();
    await checkAndAdd(/The key reads the folders: design-docs lists 12 documents/);
    expect(sentBody(0)).toMatchObject({
      kind: "gdrive",
      config: { folder_ids: [FOLDER], include: ["docs", "slides", "pdf", "pptx"] },
      credential: KEY,
    });
    expectKeyNowhere();
  });

  it("a check of one kind does not pass the form once the kind changes", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeEnabled();
    fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
    expect(add).toBeDisabled();
    // The key was typed for the shared folder: another kind never sends it.
    expect(screen.getByLabelText(/^Read-only API key/)).toHaveValue("");
    // Back to the shared folder: the folders typed are still there; the key is asked
    // for again, and the same key gives the form that passed.
    fireEvent.click(screen.getByRole("radio", { name: "Google Drive" }));
    expect(screen.getByLabelText(/^Folders/)).toHaveValue(FOLDER);
    expect(screen.getByLabelText(/^Service account key/)).toHaveValue("");
    fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: KEY } });
    expect(add).toBeEnabled();
  });

  it("locks the kind while a Zoom check runs", async () => {
    let answer: (v: ReturnType<typeof addResult>) => void = () => {};
    vi.mocked(addKnowledgeSource).mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(screen.getByRole("radio", { name: "Notion" })).toBeDisabled();
    expect(screen.queryByRole("radio", { name: "meet" })).toBeNull();
    await act(async () => answer(addResult(true)));
    expect(screen.getByRole("radio", { name: "Notion" })).toBeEnabled();
    expect(screen.queryByRole("radio", { name: "zoom" })).toBeNull();
  });

  it("shows the server's refusal of a config as it comes back", async () => {
    const message = "config.project_ids: at most 20 projects";
    vi.mocked(addKnowledgeSource).mockRejectedValue(new ApiError({ status: 400, code: "BAD_CONFIG", message }));
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "roadmap" } });
    await typeInto(/^Projects/, PROJECT);
    fireEvent.change(screen.getByLabelText(/^Read-only API key/), { target: { value: SECRET } });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expectKeyNowhere();
  });

  it("shows the server's refusal as it comes back", async () => {
    // What the server answers when the account cannot see the meeting.
    const message =
      "the source could not be listed: meeting 81234567890: http_404; check the id and that the account can see it";
    vi.mocked(addKnowledgeSource).mockRejectedValue(new ApiError({ status: 400, code: "SOURCE_UNREACHABLE", message }));
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    // The error was the meeting store's: another kind does not show it.
    fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expectKeyNowhere();
  });
});

describe("RotateSourceDialog", () => {
  it("takes the key in a password field and sends it once", async () => {
    vi.mocked(rotateKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      probe: { documents: 1, more: false, sample: [] },
      rotated_at: "2026-11-01T00:00:00Z",
    });
    const onRotated = vi.fn();
    render(
      <RotateSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        kind="gdrive"
        onRotated={onRotated}
      />,
    );
    const rotate = screen.getByRole("button", { name: "Rotate" });
    expect(rotate).toBeDisabled();
    const field = screen.getByLabelText(/^Service account key/);
    expect(field).toHaveAttribute("type", "password");
    fireEvent.change(field, { target: { value: KEY } });
    fireEvent.click(rotate);
    await waitFor(() => expect(onRotated).toHaveBeenCalled());
    expect(rotateKnowledgeSource).toHaveBeenCalledTimes(1);
    expect(rotateKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", KEY);
    expectKeyNowhere();
  });

  it("shows a refused key without echoing it", async () => {
    vi.mocked(rotateKnowledgeSource).mockRejectedValue(refused());
    render(
      <RotateSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" kind="gdrive" onRotated={() => {}} />,
    );
    fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Rotate" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("refused the credential");
    expectKeyNowhere();
  });

  it("words a self-service refusal of a rotation without naming repositories", async () => {
    vi.mocked(rotateKnowledgeSource).mockRejectedValue(selfServiceOff());
    render(
      <RotateSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" kind="gdrive" onRotated={() => {}} />,
    );
    fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Rotate" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The operator turned this off");
    expect(alert).toHaveTextContent("rotating its credential");
    expect(alert).not.toHaveTextContent(/repositor/i);
    expectKeyNowhere();
  });
});

describe("CheckSourceDialog", () => {
  it("probes on open, shows what it found, and probes again on Check again", async () => {
    vi.mocked(checkKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      reachable: true,
      documents: 40,
      more: false,
      sample: ["Storage design"],
      summary: "",
      checked_at: "2026-11-01T00:00:00Z",
    });
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" />);
    expect(await screen.findByText(/Reachable: it lists 40 documents/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(checkKnowledgeSource).toHaveBeenCalledTimes(2));
  });

  // Fails when a source read by scope reads as if one person's newest month were all it
  // reads, or loses the people it reads.
  it("words a recording source read by scope as the people it reads, then one person's month", async () => {
    vi.mocked(checkKnowledgeSource).mockResolvedValue({
      name: "team-calls",
      reachable: true,
      documents: 4,
      more: false,
      sample: ["Weekly sync", "Planning"],
      users: 3,
      summary: "",
      checked_at: "2026-11-01T00:00:00Z",
    });
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="team-calls" />);
    expect(await screen.findByText("Reachable: it reads the meetings of 3 people.")).toBeInTheDocument();
    expect(screen.getByText("In the newest month of the first of them: 4 documents.")).toBeInTheDocument();
    const sample = screen.getByRole("list", { name: "Sample documents" });
    expect(sample).toHaveTextContent("Weekly sync");
    expect(sample).toHaveTextContent("Planning");
    expect(screen.queryByText(/it lists 4 documents/)).toBeNull();
  });

  it("shows a source's transcription projection after what it found", async () => {
    vi.mocked(checkKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      reachable: true,
      documents: 40,
      more: false,
      sample: ["Storage design"],
      summary: "",
      checked_at: "2026-11-01T00:00:00Z",
      transcription: { ...TRANSCRIPTION, route: "none" },
    });
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" />);
    expect(await screen.findByText(/Reachable: it lists 40 documents/)).toBeInTheDocument();
    // No transcriber: the one warning in place of the hours.
    const warning = screen.getByText(/^No transcriber serves audio or video on this deployment/);
    expect(warning.closest("[data-testid='click-alert']")).not.toBeNull();
    expect(screen.queryByText(/of audio to transcribe/)).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a check at a daily quota of 0, under which nothing is transcribed,
  // shows that line as plain text rather than as the warning the File types line promises.
  it("shows a daily quota of 0 as a warning on a source's check", async () => {
    vi.mocked(checkKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      reachable: true,
      documents: 40,
      more: false,
      sample: ["Storage design"],
      summary: "",
      checked_at: "2026-11-01T00:00:00Z",
      // A source that transcribes each file once fits any quota, so no other line warns.
      transcription: {
        ...TRANSCRIPTION,
        audio_hours_per_window: null,
        window_days: null,
        daily_quota_hours: 0,
        fits: true,
        backfill_days_at_quota: null,
      },
    });
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" />);
    expect(await screen.findByText(/Reachable: it lists 40 documents/)).toBeInTheDocument();
    const quota = screen.getByText(/^Each audio or video file is transcribed once/);
    expect(quota.closest("[data-testid='click-alert']")).toBeNull();
    const warning = screen.getByText(
      "First sync: about 30.0 h of audio, and this namespace transcribes nothing until " +
        "knowledge_stt_daily_audio_seconds is raised.",
    );
    expect(warning.closest("[data-testid='click-alert']")).not.toBeNull();
    expect(screen.getAllByTestId("click-alert")).toHaveLength(1);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("says when a source's transcription projection could not be read", async () => {
    vi.mocked(checkKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      reachable: true,
      documents: 40,
      more: false,
      sample: ["Storage design"],
      summary: "",
      checked_at: "2026-11-01T00:00:00Z",
      transcription: null,
      transcription_unread: true,
    });
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" />);
    expect(await screen.findByText(/Reachable: it lists 40 documents/)).toBeInTheDocument();
    expect(screen.getByText(/^The audio and video this source transcribes could not be counted/)).toBeInTheDocument();
    expect(screen.queryByText(/of audio to transcribe/)).toBeNull();
  });

  it("says why an unreachable source failed", async () => {
    vi.mocked(checkKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      reachable: false,
      documents: 0,
      more: false,
      sample: [],
      summary: "a folder is not shared with the account",
      checked_at: "2026-11-01T00:00:00Z",
    });
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" />);
    expect(await screen.findByText("a folder is not shared with the account")).toBeInTheDocument();
  });

  it("aborts the probe when the dialog closes", async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(checkKnowledgeSource).mockImplementation((_id, _name, opts) => {
      signal = opts?.signal;
      return new Promise(() => {});
    });
    const { unmount } = render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" />);
    await waitFor(() => expect(signal).toBeDefined());
    expect(signal?.aborted).toBe(false);
    act(() => unmount());
    expect(signal?.aborted).toBe(true);
  });
});

describe("SyncNowDialog", () => {
  it("records a request, full when asked, and says when sync is off", async () => {
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValue({ name: "design-docs", enabled: false });
    const onRequested = vi.fn();
    render(<SyncNowDialog open onOpenChange={() => {}} {...NS} name="design-docs" onRequested={onRequested} />);
    expect(screen.getByText(/this source is the next one Loom syncs/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: /List every document/ }));
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    await waitFor(() => expect(onRequested).toHaveBeenCalled());
    expect(syncKnowledgeSourceNow).toHaveBeenCalledWith(NS, "design-docs", true);
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toContain("Sync is off");
  });

  // Times as the server answers them: ISO, to the second, in UTC. One passed, one a day ahead.
  const PAST = "2026-01-01T00:02:00+00:00";
  const LATER = new Date(Date.now() + 86_400_000).toISOString().replace(/\.\d+Z$/, "+00:00");
  const NEXT_PASS = "Requested. It starts at the next scheduled pass.";
  it.each<[string, Partial<KnowledgeSourceSyncNowResult>, WorkerKind | null, string]>([
    ["now", { starts_after: PAST }, null, "Sync starts within a minute"],
    ["later", { starts_after: LATER }, null, `Sync starts at ${listTimeTitle(LATER)}`],
    ["empty", { starts_after: "" }, null, NEXT_PASS],
    // A server that does not answer the time yet: read as an empty one.
    ["a server without the time", {}, null, NEXT_PASS],
    // Nothing starts with sync off, whatever time the server answered.
    [
      "sync disabled",
      { enabled: false, starts_after: PAST },
      null,
      "Requested. Sync is off on this deployment: nothing runs until it is on.",
    ],
    // A worker subject starts an assigned source's turn, not the sync worker.
    ["an assigned source", { starts_after: "" }, "assigned", "Requested. Its worker starts it at its next check."],
    // The answer's word for the copies follows the start.
    [
      "an assigned source whose answer words its copies",
      { starts_after: "", copies: "kept" },
      "assigned",
      "Requested. Its worker starts it at its next check. Stored copies are kept.",
    ],
  ])("the confirmation states the start: %s", async (_case, answer, worker, words) => {
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValue({ name: "design-docs", enabled: true, ...answer });
    render(
      <SyncNowDialog open onOpenChange={() => {}} {...NS} name="design-docs" worker={worker} onRequested={() => {}} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(words, "ok"));
  });

  // Fails when a registration is offered a full listing the server ignores, or when its
  // request is said to start at the sync worker's pass with nothing said of its copies.
  it("a registered source's sync request offers no full listing", async () => {
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValue({
      name: "wiki",
      enabled: true,
      starts_after: "",
      copies: "kept",
    });
    const onRequested = vi.fn();
    render(
      <SyncNowDialog open onOpenChange={() => {}} {...NS} name="wiki" worker="registered" onRequested={onRequested} />,
    );
    expect(screen.queryByRole("checkbox")).toBeNull();
    // The request waits for the source's turn: it is not moved ahead of the others.
    expect(
      screen.getByText(
        "Records a request: Loom reads every selected resource again at this source's next turn. Nothing is fetched while you wait.",
      ),
    ).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    await waitFor(() => expect(onRequested).toHaveBeenCalled());
    expect(syncKnowledgeSourceNow).toHaveBeenCalledWith(NS, "wiki", false);
    expect(toast).toHaveBeenCalledWith("Requested. It is read again at its next turn. Stored copies are kept.", "ok");
  });

  // Fails when a source paused after the list was read refuses with words that do not say
  // it is paused, or when a replica that serves no refresh reads as the caller's fault.
  it("a paused refusal reads as paused", async () => {
    vi.mocked(syncKnowledgeSourceNow).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "SOURCE_PAUSED",
        message: "source 'wiki' is paused; resume it with knowledge.source.update (paused: false), then ask again",
      }),
    );
    const onRequested = vi.fn();
    render(
      <SyncNowDialog open onOpenChange={() => {}} {...NS} name="wiki" worker="registered" onRequested={onRequested} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Paused: resume it first\./);
    expect(onRequested).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    vi.mocked(syncKnowledgeSourceNow).mockRejectedValueOnce(
      new ApiError({ status: 422, code: "SOURCE_WORKER_OWNED", message: "source 'wiki' is owned by a source worker" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Not changed: the server that answered does not pause or refresh worker sources yet. Try again.",
      ),
    );
  });
});

describe("RetireSourceDialog", () => {
  // Fails when a restorable retirement leaves out what it does to the decisions, or a
  // removal for good says its documents can be restored.
  it("says what retiring the documents does to the decisions mined from them", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValueOnce({
      decisions: { unfrozen: 5, frozen: 1 },
    } as Awaited<ReturnType<typeof inspectKnowledgeSource>>);
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="mirrored"
        onRetired={vi.fn()}
      />,
    );
    const said =
      "5 decisions mined from them will be retired; 1 a person kept stays. The documents can be restored for 89 days; restoring within 14 days also brings back their decisions.";
    // A mirrored source's copies are retired restorably with it.
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", expect.anything()));
    expect(await screen.findByText(said)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    expect(screen.queryByText(said)).not.toBeInTheDocument();
    expect(screen.getByText(REMOVAL_WORDS.forGoodBody)).toBeInTheDocument();
  });

  // Fails when retiring a source without its documents leaves out that its retention ends
  // and its pending deletion is cancelled, or says so when the documents go too.
  it("says the retention ends and a pending deletion is cancelled when the documents stay", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValueOnce({} as Awaited<ReturnType<typeof inspectKnowledgeSource>>);
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        retentionDays={30}
        pendingChanges={[
          {
            id: "pc_31",
            cause: "retention",
            deletes_at: "2026-12-13T14:00:00Z",
            documents: 214,
            by_type: { meeting_transcript: 214 },
          },
        ]}
        onRetired={vi.fn()}
      />,
    );
    const ends = "Its retention ends with it: the documents you keep stay until someone deletes them.";
    const cancelled =
      "The pending deletion of 214 meeting transcripts is cancelled; they stay with the documents you keep.";
    expect(screen.getByText(ends)).toBeInTheDocument();
    expect(screen.getByText(cancelled)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    expect(screen.queryByText(ends)).toBeNull();
    expect(screen.queryByText(cancelled)).toBeNull();
  });

  function renderRetire(enabled: boolean, onRetired: () => void, access: string) {
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled={enabled}
        access={access}
        onRetired={onRetired}
      />,
    );
    return onRetired;
  }

  // Fails when the toast drops the count of an assigned source's copies still live, or
  // says they will be removed once none is left.
  it.each([
    { pending: 0, word: "retiring", said: "Retired design-docs; its copies are removed" },
    { pending: 1, word: "retiring", said: "Retired design-docs; 1 copy is still being removed" },
    { pending: 40, word: "retiring", said: "Retired design-docs; 40 copies are still being removed" },
    // An answer without the word keeps the count too.
    { pending: 40, word: "", said: "Retired design-docs; 40 copies are still being removed" },
    // A source that held no copy: the word says so.
    { pending: 0, word: "none", said: "Retired design-docs. No copy you can read is stored for this source." },
  ])("retires an assigned source with its copies, $pending left after $word", async ({ pending, word, said }) => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: pending,
      ...(word ? { copies: word } : {}),
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        worker="assigned"
        onRetired={onRetired}
      />,
    );
    expect(
      screen.getByText(
        "Loom stops syncing this source and removes the copies it wrote. Every reader of the namespace reads them until then.",
      ),
    ).toBeInTheDocument();
    // The copies always go: there is nothing to choose.
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", "design-docs", null);
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe(said);
  });

  // Fails when a removal that withholds its count, as to a caller whose labels may hide one
  // of the copies, is said to have removed them: a sync turn or the request's bound may
  // leave every copy, or the rest, still served.
  it("retires an assigned source whose count is withheld as still removing its copies", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: null,
      copies: "retiring",
      documents_withheld: true,
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        worker="assigned"
        onRetired={onRetired}
      />,
    );
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe(
      "Retired design-docs; its copies are being removed. Documents a namespace admin preserves stay; their count is not shown.",
    );
  });

  // Fails when a mirrored assignment's removal, whose copies are only queued for the
  // mirror, is said to have removed them because its answer counts none left.
  it.each([
    { word: "retiring", said: "Retired design-docs. Its stored copies will be removed." },
    // An answer without the word keeps the sentence its access gives.
    {
      word: "",
      said: "Retired design-docs; its mirrored copies are queued for retirement over the next sync passes",
    },
  ])("retires a mirrored assignment as queuing its copies after $word", async ({ word, said }) => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: 0,
      ...(word ? { copies: word } : {}),
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="mirrored"
        worker="assigned"
        onRetired={onRetired}
      />,
    );
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe(said);
  });

  // Fails when retiring a rolling source offers to keep its copies, which its terms do not
  // allow once it is removed, does not say they are deleted for good, or says its documents
  // can be restored.
  it("says a rolling source's copies are deleted for good and offers no choice", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValueOnce({
      decisions: { unfrozen: 5, frozen: 1 },
    } as Awaited<ReturnType<typeof inspectKnowledgeSource>>);
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "decks",
      documents_pending: 0,
      copies: "purging",
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="decks"
        enabled
        access="namespace"
        removalPurges
        onRetired={onRetired}
      />,
    );
    expect(screen.getByText(ROLLING_RETIRE_DESCRIPTION)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledWith(NS, "decks", expect.anything()));
    await act(async () => {}); // the inspect answer is read
    expect(screen.queryByText(/can be restored/)).not.toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "decks" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire and delete copies" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    // The server purges the copies of a rolling source whatever the request asks, so the
    // dialog asks no removal for good, which needs a reason and a requester.
    expect(removeKnowledgeSource).toHaveBeenCalledWith(NS, "decks", "decks", null);
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe("Retired decks. Its copies are being deleted for good.");
  });

  it.each([true, false])("explains mandatory mirrored-copy retirement with sync enabled=%s", async (enabled) => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({ name: "design-docs", documents_pending: 0 });
    const onRetired = renderRetire(enabled, vi.fn(), "mirrored");
    expect(screen.getByText(/Mirrored copies are always queued for retirement/)).toBeInTheDocument();
    // Retired restorably unless they are removed for good.
    expect(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood })).not.toBeChecked();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", "design-docs", null);
    const message = String(vi.mocked(toast).mock.calls[0]?.[0]);
    expect(message).toContain("mirrored copies are queued for retirement");
    expect(message).not.toMatch(/documents stay|no documents left/);
    if (!enabled) expect(message).toContain("once sync is on");
  });

  it.each([
    { enabled: true, requested: false, pending: 0 },
    { enabled: false, requested: false, pending: 7 },
    { enabled: false, requested: true, pending: 7 },
  ])("keeps unknown-policy retirement explicit: %j", async ({ enabled, requested, pending }) => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({ name: "design-docs", documents_pending: pending });
    const onRetired = renderRetire(enabled, vi.fn(), "delegated");
    expect(screen.getByText(/stored access mode is one this dashboard does not know/)).toBeInTheDocument();
    expect(screen.queryByText(/documents it wrote stay/)).not.toBeInTheDocument();
    const request = screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood });
    expect(request).not.toBeChecked();
    if (requested) fireEvent.click(request);
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenCalledWith(
      NS,
      "design-docs",
      "design-docs",
      requested ? { reason: "privacy", requester: "" } : null,
    );
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toBe(
      requested
        ? "Retired design-docs; 7 documents are still being removed for good"
        : "Retired design-docs; its stored access mode decides whether imported copies are retired",
    );
  });

  it("needs the typed name and keeps the documents unless asked", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({ name: "design-docs", documents_pending: 0 });
    const onRetired = renderRetire(true, vi.fn(), "namespace");
    const retire = screen.getByRole("button", { name: "Retire source" });
    expect(retire).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(retire);
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", "design-docs", null);
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe("Retired design-docs; its documents stay");
  });

  // Fails when a removal for good is sent without the reason and requester asked, or a
  // requester the server refuses reads as a failure of the server.
  it("removes the documents for good with the reason and requester asked", async () => {
    const before = useStore.getState().whoami;
    onTestFinished(() => useStore.setState({ whoami: before }));
    useStore.setState({
      whoami: {
        authenticated: true,
        subject: "ana@example.com",
        org: "acme",
        roles: ["admin"],
        namespaces: ["*"],
        reads_org: true,
      },
    });
    vi.mocked(removeKnowledgeSource)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "requester",
          detail: { reason: "requester_invalid" },
        }),
      )
      .mockResolvedValueOnce({ name: "design-docs", documents_pending: 1, change_id: "pc_7" });
    const onRetired = renderRetire(false, vi.fn(), "namespace");
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    // The requester defaults to the signed-in person, whom the server records.
    const requester = screen.getByLabelText(REMOVAL_WORDS.requester);
    expect(requester).toHaveValue("");
    expect(requester).toHaveAttribute("placeholder", "ana@example.com");
    fireEvent.click(screen.getByRole("radio", { name: "Legal" }));
    fireEvent.change(requester, { target: { value: "bo" } });
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    expect(await screen.findByText(REMOVAL_WORDS.requesterInvalid)).toBeInTheDocument();
    fireEvent.change(requester, { target: { value: "bo@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenLastCalledWith(NS, "design-docs", "design-docs", {
      reason: "legal",
      requester: "bo@example.com",
    });
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe("Retired design-docs; 1 document is still being removed for good");
  });

  // Fails when a server a release behind, which retires the documents restorably and names
  // the reason in `ignored_args`, is said to have removed them for good.
  it("says a server a release behind did not remove the documents for good", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: 7,
      ignored_args: ["reason"],
    });
    const onRetired = renderRetire(true, vi.fn(), "namespace");
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    const [said, kind] = vi.mocked(toast).mock.calls[0] ?? [];
    expect([said, kind]).toEqual([notRemovedForGoodMessage("design-docs"), "error"]);
    expect(String(said)).toMatch(/not removed for good/);
  });
});

describe("RetireSourceDialog and legal holds", () => {
  it("tells an admin the held documents stay before the documents are retired", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: 7,
      documents_on_hold: 3,
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        documentsOnHold={3}
        onRetired={onRetired}
      />,
    );
    const said = "3 documents are on legal hold; they stay until the hold is released.";
    // Keeping the documents keeps the held ones too: nothing to say yet.
    expect(screen.queryByText(said)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    expect(screen.getByText(said)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toMatch(/\. 3 documents on legal hold stay\.$/);
  });

  it("tells anyone else after the retirement that documents a namespace admin preserves stay", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: 7,
      documents_on_hold: 3,
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        onRetired={onRetired}
      />,
    );
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    // The list answers the held count to an admin alone: nothing to warn of beforehand.
    expect(screen.queryByText(/on legal hold/)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toMatch(
      /\. 3 documents preserved by a namespace admin stay\.$/,
    );
  });

  // Fails when a removal for good that withholds its counts, held ones included, is said to
  // remove every copy, or names the hold because the list showed a held count: its answer
  // counts none on hold whatever a hold keeps, and its words are the same for every caller.
  it("says held documents stay uncounted when the answer withholds its counts", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: null,
      documents_on_hold: null,
      documents_withheld: true,
      change_id: "c-1",
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="mirrored"
        documentsOnHold={3}
        onRetired={onRetired}
      />,
    );
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe(
      "Retired design-docs; its copies are being removed for good. Documents a namespace admin preserves stay; their count is not shown.",
    );
  });

  // Fails when a removal that keeps every document, whose answer withholds its counts as
  // it does for any caller not served them, speaks of documents a hold preserves.
  it("says nothing of held documents when the retirement keeps its documents", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: null,
      documents_on_hold: null,
      documents_withheld: true,
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        documentsOnHold={3}
        onRetired={onRetired}
      />,
    );
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe("Retired design-docs; its documents stay");
  });

  it("says one held document in the singular", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: 0,
      documents_on_hold: 1,
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="mirrored"
        documentsOnHold={1}
        onRetired={onRetired}
      />,
    );
    expect(screen.getByText("1 document is on legal hold; it stays until the hold is released.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toMatch(/ 1 document on legal hold stays\.$/);
  });
});

// Fails when Who reads offers other paths than the check answered, names a path otherwise
// than the Library column, lets a collection-wide pick through without its
// acknowledgement, or a stored source missing a pick or an acknowledgement reads as added.
describe("AddSourceDialog's Who reads", () => {
  const HASH = "a".repeat(64);
  const PER_ITEM_RULE = { ...SHARED_RULE, reader_policy: "source_permission_checked" };
  const BOTH = [
    { access: "mirrored", needs_ack: false, word: "" },
    { access: "namespace", needs_ack: true, word: "" },
  ];
  const EXPOSURE = {
    roots: [{ id: "r1", title: "Handbook", kind: "folder", items: 40 }],
    more_roots: 0,
    other: 0,
    counted: 40,
    complete: true,
  };
  const answer = (dryRun: boolean, over: Record<string, unknown> = {}) => ({
    ...addResult(dryRun),
    ...(dryRun ? { exposure: EXPOSURE, reader_count: 12, ack_hash: HASH } : {}),
    ...over,
  });
  const ACK = "I acknowledge that every reader of this repository reads these copies";
  const PER_ITEM_LINE = /provider's permissions, as Loom last listed them, also admit them/;
  const WIDE_LINE = /Everyone who can see this repository can read the copies/;

  async function check() {
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
  }

  it("says what Check will show, then offers exactly the check's paths in the column's words", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => answer(dryRun, { paths: BOTH }));
    renderAdd();
    expect(screen.getByText("Press Check to see who can read this source.")).toBeInTheDocument();
    await fill();
    await check();
    expect(screen.queryByText("Press Check to see who can read this source.")).toBeNull();
    const group = screen.getByRole("radiogroup", { name: "Who reads" });
    const radios = within(group).getAllByRole("radio");
    expect(radios.map((r) => r.getAttribute("aria-label"))).toEqual(["Per item", "Collection-wide"]);
    expect(radios.map((r) => (r as HTMLInputElement).value)).toEqual(["mirrored", "namespace"]);
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });

  it("offers Observed only where the check's paths hold the observed offer, and adds it as observed", async () => {
    const observed = [
      { access: "namespace", needs_ack: true, word: "" },
      { access: "observed", needs_ack: false, word: "person_listing" },
    ];
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun
        ? answer(true, { paths: observed })
        : answer(false, { access_rule: { ...SHARED_RULE, reader_policy: "presenters_listed" } }),
    );
    const onAdded = renderAdd();
    await fill();
    await check();
    const group = screen.getByRole("radiogroup", { name: "Who reads" });
    expect(
      within(group)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("aria-label")),
    ).toEqual(["Collection-wide", "Observed"]);
    fireEvent.click(screen.getByRole("radio", { name: "Observed" }));
    expect(screen.queryByRole("checkbox", { name: ACK })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(sentBody(1)).toMatchObject({ access: "observed", dry_run: false });
  });

  it("adds a per-item pick with no second check and no acknowledgement", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? answer(true, { paths: BOTH }) : answer(false, { access_rule: PER_ITEM_RULE }),
    );
    const onAdded = renderAdd();
    await fill();
    await check();
    fireEvent.click(screen.getByRole("radio", { name: "Per item" }));
    expect(screen.getByText(PER_ITEM_LINE)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: ACK })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-docs", undefined, false, true, ""));
    expect(addKnowledgeSource).toHaveBeenCalledTimes(2);
    expect(sentBody(1)).toMatchObject({ access: "mirrored", dry_run: false });
    expect(vi.mocked(addKnowledgeSource).mock.calls[1]?.[3]).toBeUndefined();
  });

  it("keeps a collection-wide pick off until its acknowledgement, then sends the check's hash", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => answer(dryRun, { paths: BOTH }));
    const onAdded = renderAdd();
    await fill();
    await check();
    fireEvent.click(screen.getByRole("radio", { name: "Collection-wide" }));
    expect(screen.getByText(WIDE_LINE)).toBeInTheDocument();
    expect(screen.getByText(/12 readers now/)).toBeInTheDocument();
    expect(screen.getByText(/Handbook · 40 items/)).toBeInTheDocument();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: ACK }));
    expect(add).toBeEnabled();
    fireEvent.click(add);
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-docs", undefined, true, true, ""));
    expect(addKnowledgeSource).toHaveBeenCalledTimes(2);
    expect(sentBody(1)).not.toHaveProperty("access");
    expect(vi.mocked(addKnowledgeSource).mock.calls[1]?.[3]).toBe(HASH);
  });

  // Fails when a per-item pick of a rolling source keeps its mining switch, or sends the
  // switch turned on before the pick: the server mines no per-item rolling source.
  it("shows why a per-item rolling source is not mined and sends no switch", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? answer(true, { paths: BOTH }) : answer(false, { access_rule: PER_ITEM_RULE }),
    );
    const onAdded = renderAdd();
    await fill();
    await userEvent.click(screen.getByRole("switch", { name: MINING }));
    await check();
    fireEvent.click(screen.getByRole("radio", { name: "Per item" }));
    expect(screen.queryByRole("switch", { name: MINING })).toBeNull();
    expect(screen.getByText(`${MINING}: ${ROLLING_NOT_MINED}`)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(sentBody(1)).toMatchObject({ access: "mirrored", dry_run: false });
    expect(sentBody(1)).not.toHaveProperty("mine_decisions");
  });

  it("drops the check and its offers when another field changes after a pick", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => answer(dryRun, { paths: BOTH }));
    renderAdd();
    await fill();
    await check();
    fireEvent.click(screen.getByRole("radio", { name: "Per item" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "design-notes" } });
    expect(screen.queryByRole("radiogroup", { name: "Who reads" })).toBeNull();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });

  it("shows the acknowledgement alone for an answer with a hash and no offers", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => answer(dryRun));
    renderAdd();
    await fill();
    await check();
    expect(screen.queryByRole("radiogroup", { name: "Who reads" })).toBeNull();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: ACK }));
    expect(add).toBeEnabled();
  });

  it("picks a lone collection-wide offer that needs no acknowledgement and sends no access", async () => {
    const lone = [{ access: "namespace", needs_ack: false, word: "" }];
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      answer(dryRun, { paths: lone, ack_hash: "", exposure: null }),
    );
    const onAdded = renderAdd();
    await fill();
    await check();
    expect(screen.getByRole("radio", { name: "Collection-wide" })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-docs", undefined, true, true, ""));
    expect(sentBody(1)).not.toHaveProperty("access");
  });

  it("fails a per-item add an older server stored collection-wide", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? answer(true, { paths: BOTH }) : answer(false, { ignored_args: ["access"] }),
    );
    const onAdded = renderAdd();
    await fill();
    await check();
    fireEvent.click(screen.getByRole("radio", { name: "Per item" }));
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Added without the Who reads choice. It is read by the whole collection: remove it with its documents, then add it again once every replica runs this build.",
    );
    expectAddedWithout(onAdded);
  });

  it("warns of a collection-wide add an older server stored without its acknowledgement", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? answer(true, { paths: BOTH }) : answer(false, { ignored_args: ["collection_wide_ack"] }),
    );
    const onAdded = renderAdd();
    await fill();
    await check();
    fireEvent.click(screen.getByRole("radio", { name: "Collection-wide" }));
    fireEvent.click(screen.getByRole("checkbox", { name: ACK }));
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(await screen.findByRole("status", { name: "" })).toHaveTextContent(
      "Added without the acknowledgement. Renew its acknowledgement on the source card once every replica runs this build.",
    );
    expectAddedWithout(onAdded);
  });
});
