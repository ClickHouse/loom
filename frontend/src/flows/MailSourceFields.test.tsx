// A mail source from Add a source's worker-subject form: "Mailbox or list archive" sends the
// shape, the mailboxes and each attestation typed; the review shows each mailbox's verdict
// in the server's words and saves no refused mailbox; a refused save names each refused
// mailbox; a server a release behind, which answers no verdicts, gets no save the review
// would describe as guarded; and after a pass the source's card lists each mailbox with its
// evidence's text. The review and the card show the server's terms line unchanged, a mail
// source reads per thread unless every reader is picked and confirmed, and the sender
// options are sent only when they differ from the server's defaults. Its Upload opens the
// page's upload for mail exported as files.
// The texts come from the server's own table (sdk/testdata/refusals/mail_guard.json), never
// from this file; the terms lines below stand for any text the server answers.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import type { KnowledgeSourceDetail, SourceCaller } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { repositoryText } from "../test/opNames";
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { AddSourceDialog } from "./KnowledgeSourceDialog";
import {
  EMPTY_MAIL,
  mailboxesOf,
  mailboxRefusals,
  mailFields,
  mailUnapplied,
  MAIL_WORDS,
  sendersLine,
  type MailDraft,
} from "./MailSourceFields";
import { SourceDetailsDialog } from "./SourceDetailsDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const NS = { org: "acme", namespace: "support" };
const PREVIEW = "/v1/knowledge.source.worker_assign_preview";
const ASSIGN = "/v1/knowledge.source.worker_assign";
const SHARED = "help@example.com";
const PERSON = "kim@example.com";

// The server's texts by key, or null in a frontend-only checkout.
let TEXTS: { card_text: Record<string, string>; refusal_text: Record<string, string> } | null = null;
beforeAll(async () => {
  const raw = await repositoryText("sdk", "testdata/refusals/mail_guard.json");
  TEXTS = raw === null ? null : JSON.parse(raw);
});

const card = (key: string) => TEXTS?.card_text[key] ?? `card ${key}`;
const refusalText = (key: string, address: string) =>
  (TEXTS?.refusal_text[key] ?? `refusal ${key} {address}`).replace("{address}", address);

const verdicts = () => [
  {
    address: SHARED,
    verdict: "pending",
    rule: "mailbox_pending",
    text: card("mailbox_pending"),
    scope_text: "",
    refusal: "",
    credential_scope_verified: true,
    purpose: "support queue",
    owner: "support team",
  },
  {
    address: PERSON,
    verdict: "refused",
    rule: "person_address",
    text: card("person_address"),
    scope_text: "",
    refusal: refusalText("person_address", PERSON),
    credential_scope_verified: true,
    purpose: "",
    owner: "",
  },
];

function serve(preview: () => unknown, assign: () => unknown = () => ({}), lists = "pending") {
  const byPath: Record<string, () => unknown> = {
    "/v1/connection.list": () => ({ connections: [] }),
    "/v1/ops.capabilities": () => ({ access_lists: lists }),
    [PREVIEW]: preview,
    [ASSIGN]: assign,
  };
  vi.mocked(post).mockImplementation(async (path) => {
    const handler = byPath[path];
    if (!handler) throw new Error(`unexpected call: ${path}`);
    return handler() as never;
  });
}

const sent = (path: string) =>
  vi
    .mocked(post)
    .mock.calls.filter(([to]) => to === path)
    .map(([, body]) => body as Record<string, unknown>);
const text = (name: string) => screen.getByRole<HTMLInputElement>("textbox", { name });
const type = (el: HTMLElement, value: string) => fireEvent.change(el, { target: { value } });
const reviewButton = () => screen.getByRole("button", { name: "Review" });
const saveButton = () => screen.getByRole("button", { name: "Save" });

async function mailForm() {
  render(
    <AddSourceDialog
      open
      onOpenChange={vi.fn()}
      {...NS}
      label="Acme/x"
      noun="repository"
      onAdded={vi.fn()}
      onAssigned={vi.fn()}
    />,
  );
  await userEvent.click(screen.getByRole("radio", { name: "A worker subject's connection" }));
  await screen.findByRole("textbox", { name: "Worker subject" });
  type(screen.getByLabelText<HTMLInputElement>(/^Name/), "help");
  type(text("Worker subject"), "sa:fleet:mail");
  type(text("Reader"), "mail_threads");
  type(text("Connection reference"), "conn-1");
  type(screen.getByRole("spinbutton", { name: "Generation" }), "1");
  type(text("Profile digest"), "ab".repeat(32));
  type(text("Items"), "inbox");
  fireEvent.click(screen.getByRole("radio", { name: "Every item is meant for the whole namespace" }));
  await userEvent.click(screen.getByRole("radio", { name: new RegExp(`^${MAIL_WORDS.mail}`) }));
  type(text(MAIL_WORDS.mailboxes), `${SHARED}\n${PERSON}\n${SHARED.toUpperCase()}`);
}

async function review() {
  await waitFor(() => expect(reviewButton()).toBeEnabled());
  fireEvent.click(reviewButton());
  await waitFor(() => expect(sent(PREVIEW).length).toBeGreaterThan(0));
  await waitFor(() => expect(reviewButton()).toBeEnabled());
}

describe("a mail source from Add a source", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, sessionExpired: false });
  });

  // Fails when the shape, a mailbox or an attestation is not sent as typed, when the review
  // does not show each mailbox in the server's words, or when a refused mailbox can be saved.
  it("the review shows each mailbox's verdict and saves no refused one", async () => {
    serve(() => ({
      name: "help",
      source_id: "s-1",
      created: true,
      changed: true,
      access_rule: { reader_policy: "collection_wide", stores_copy: true, later_matches: false },
      stores_copy: true,
      includes_later_matches: false,
      item_count: 1,
      mailboxes: verdicts(),
    }));
    await mailForm();
    const fields = screen.getAllByRole("textbox", { name: MAIL_WORDS.purpose });
    expect(fields).toHaveLength(2);
    type(fields[0], "support queue");
    type(screen.getAllByRole("textbox", { name: MAIL_WORDS.owner })[0], "support team");
    await review();
    const body = sent(PREVIEW)[0];
    expect(body.shape).toBe("email_thread");
    expect(body.upstream_rights).toBe("none");
    expect(body.mailboxes).toEqual([SHARED, PERSON]);
    expect(body.mailbox_attestations).toEqual([{ address: SHARED, purpose: "support queue", owner: "support team" }]);
    expect(body).not.toHaveProperty("mailbox_credential_ack");
    expect(await screen.findByText(`${SHARED}: ${card("mailbox_pending")}`)).toBeInTheDocument();
    expect(screen.getByText(`${PERSON}: ${card("person_address")}`)).toBeInTheDocument();
    expect(screen.getByText(refusalText("person_address", PERSON))).toBeInTheDocument();
    expect(screen.getByText(MAIL_WORDS.refused)).toBeInTheDocument();
    expect(saveButton()).toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a save the guard refuses shows only its first message, not each refused
  // mailbox's text.
  it("a refused save names each refused mailbox", async () => {
    const texts = [refusalText("person_address", PERSON), refusalText("user_mailbox", SHARED)];
    serve(
      () => ({
        name: "help",
        source_id: "s-1",
        created: true,
        changed: true,
        access_rule: { reader_policy: "collection_wide", stores_copy: true, later_matches: false },
        stores_copy: true,
        includes_later_matches: false,
        item_count: 1,
        mailboxes: [{ ...verdicts()[0], verdict: "pending" }],
      }),
      () => {
        throw new ApiError({
          status: 422,
          code: "VALIDATION_FAILED",
          message: texts[0],
          detail: {
            reason: "personal_mailbox",
            mailboxes: [
              { address: PERSON, rule: "person_address", text: texts[0] },
              { address: SHARED, rule: "user_mailbox", text: texts[1] },
            ],
          },
        });
      },
    );
    await mailForm();
    type(text(MAIL_WORDS.mailboxes), SHARED);
    await review();
    await waitFor(() => expect(saveButton()).toBeEnabled());
    fireEvent.click(saveButton());
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(texts.join(" "));
  });

  // Fails when a refusal whose text names no mailbox, the credential's, is shown without
  // the address it is for: two such mailboxes would read as one sentence said twice.
  it("a refusal that names no mailbox follows its address", () => {
    // The server's text names no address; a frontend-only checkout's stand-in neither.
    const wide = TEXTS?.refusal_text.credential_too_wide ?? "refusal credential_too_wide";
    const person = refusalText("person_address", PERSON);
    const news = "news@example.com";
    const refused = new ApiError({
      status: 422,
      code: "VALIDATION_FAILED",
      message: wide,
      detail: {
        reason: "credential_too_wide",
        mailboxes: [
          { address: SHARED, rule: "credential_too_wide", text: wide },
          { address: news, rule: "credential_too_wide", text: wide },
          { address: PERSON, rule: "person_address", text: person },
        ],
      },
    });
    expect(mailboxRefusals(refused)).toEqual([`${SHARED}: ${wide}`, `${news}: ${wide}`, person]);
  });

  // A plan as a server a release behind answers it: no verdicts, the mail fields named as
  // ignored.
  const behind = () => ({
    name: "help",
    source_id: "s-1",
    created: true,
    changed: true,
    access_rule: { reader_policy: "collection_wide", stores_copy: true, later_matches: false },
    stores_copy: true,
    includes_later_matches: false,
    item_count: 1,
    ignored_args: ["shape", "mailboxes"],
  });

  // Fails when a review a server a release behind answered can be saved: that server would
  // make a plain worker source that no guard reads.
  it("saves nothing a server that does not read mail sources reviewed", async () => {
    serve(behind);
    await mailForm();
    await review();
    expect(await screen.findByText(MAIL_WORDS.unapplied)).toBeInTheDocument();
    expect(saveButton()).toBeDisabled();
    expect(sent(ASSIGN)).toEqual([]);
  });

  // Fails when a save a server a release behind took is reported as assigned, which tells
  // the admin the guard reads a source it does not.
  it("says a save that took no mailbox was not guarded", async () => {
    serve(
      () => ({ ...behind(), ignored_args: [], mailboxes: [{ ...verdicts()[0], verdict: "pending" }] }),
      () => ({ name: "help", source_id: "s-1", created: true, changed: true, ignored_args: ["shape", "mailboxes"] }),
    );
    await mailForm();
    type(text(MAIL_WORDS.mailboxes), SHARED);
    await review();
    await waitFor(() => expect(saveButton()).toBeEnabled());
    fireEvent.click(saveButton());
    await waitFor(() => expect(toast).toHaveBeenCalled());
    expect(vi.mocked(toast).mock.calls).toEqual([[MAIL_WORDS.unappliedSaved("help"), "error", { stays: true }]]);
  });
});

describe("a mail source's Upload at Add", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, sessionExpired: false });
  });

  async function mailChosen(onUploadMail?: () => void) {
    serve(() => ({}));
    render(
      <AddSourceDialog
        open
        onOpenChange={vi.fn()}
        {...NS}
        label="Support"
        noun="namespace"
        onAdded={vi.fn()}
        onAssigned={vi.fn()}
        onUploadMail={onUploadMail}
      />,
    );
    await userEvent.click(screen.getByRole("radio", { name: "A worker subject's connection" }));
    await userEvent.click(await screen.findByRole("radio", { name: new RegExp(`^${MAIL_WORDS.mail}`) }));
  }

  // Fails when "Mailbox or list archive" offers no way to the upload of mail exported as
  // files, when the way does not open the page's upload, or when it is offered where the
  // page has no upload to open.
  it("opens the page's upload for mail exported as files", async () => {
    const onUploadMail = vi.fn();
    await mailChosen(onUploadMail);
    const upload = screen.getByRole("button", { name: MAIL_WORDS.upload });
    expect(upload).toHaveAccessibleDescription(MAIL_WORDS.uploadNote);
    expect(await axeViolations(document.body)).toEqual([]);
    await userEvent.click(upload);
    expect(onUploadMail).toHaveBeenCalledTimes(1);
    expect(sent(ASSIGN)).toEqual([]);
    cleanup();
    await mailChosen();
    expect(screen.queryByRole("button", { name: MAIL_WORDS.upload })).toBeNull();
  });
});

describe("a mail source's terms and readers at Add", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, sessionExpired: false });
  });

  const plan = (over: Record<string, unknown> = {}) => ({
    name: "help",
    source_id: "",
    created: true,
    changed: true,
    access_rule: { reader_policy: "source_permission_checked", stores_copy: true, later_matches: false },
    stores_copy: true,
    includes_later_matches: false,
    item_count: 1,
    mailboxes: [{ ...verdicts()[0], verdict: "pending" }],
    ...over,
  });
  const UNKNOWN = "Terms: known after the worker's first pass";
  const ADMIN_LIMIT = "At most 7 days (your limit); the provider's terms are known after the worker's first pass";

  // Fails when the review words the terms itself, or leaves out the line the preview
  // answered.
  it("the review shows the preview's terms line unchanged", async () => {
    for (const line of [UNKNOWN, ADMIN_LIMIT]) {
      serve(() => plan({ mail_terms_line: line }), undefined, "enforced");
      await mailForm();
      type(text(MAIL_WORDS.mailboxes), SHARED);
      await review();
      expect(await screen.findByText(line)).toBeInTheDocument();
      expect(await axeViolations(document.body)).toEqual([]);
      cleanup();
      vi.clearAllMocks();
    }
  });

  // Fails when a mail source is not read per thread by default, or when one an admin makes
  // readable by everyone is saved without the preview's confirmation.
  it("reads per thread by default, and every reader only once confirmed", async () => {
    const hash = "c".repeat(64);
    serve(
      () => plan({ readers: 3, preview_sha256: hash }),
      () => ({ name: "help", source_id: "s-1", created: true, changed: true, mailboxes: [] }),
      "enforced",
    );
    await mailForm();
    type(text(MAIL_WORDS.mailboxes), SHARED);
    expect(screen.getByRole("radio", { name: "Only the people each document's list names" })).toBeChecked();
    await review();
    expect(sent(PREVIEW)[0].access).toBe("mirrored");
    await userEvent.click(screen.getByRole("radio", { name: "Everyone in this namespace" }));
    await review();
    expect(sent(PREVIEW).at(-1)?.access).toBe("namespace");
    expect(await screen.findByText(MAIL_WORDS.wide(3, "repository"))).toBeInTheDocument();
    await waitFor(() => expect(saveButton()).toBeEnabled());
    fireEvent.click(saveButton());
    await waitFor(() => expect(sent(ASSIGN)).toHaveLength(1));
    expect(sent(ASSIGN)[0]).toMatchObject({ access: "namespace", preview_sha256: hash });
  });

  // Fails when a sender option the admin picked is not sent with the assignment.
  it("sends the sender options picked", async () => {
    serve(() => plan());
    await mailForm();
    type(text(MAIL_WORDS.mailboxes), SHARED);
    await userEvent.click(screen.getByRole("radio", { name: new RegExp(`^${MAIL_WORDS.externalOmit}`) }));
    type(text(MAIL_WORDS.exclusions), "@example.org");
    await userEvent.click(screen.getByRole("checkbox", { name: MAIL_WORDS.attachmentNames }));
    await review();
    expect(sent(PREVIEW).at(-1)).toMatchObject({
      external_senders: "omit_bodies",
      sender_exclusions: ["@example.org"],
      attachment_names: "off",
    });
    expect(sent(PREVIEW).at(-1)).not.toHaveProperty("automated_senders");
  });

  // Fails when a review a server that runs the guard but not the sender rules answered can
  // be saved: it would store the source with the default rules in place of those picked.
  it("saves nothing whose sender options the server did not apply", async () => {
    serve(() => plan({ ignored_args: ["sender_exclusions"] }));
    await mailForm();
    type(text(MAIL_WORDS.mailboxes), SHARED);
    type(text(MAIL_WORDS.exclusions), "@example.org");
    await review();
    expect(
      await screen.findByText("Not applied by this server: the sender exclusions. Try again after the upgrade."),
    ).toBeInTheDocument();
    expect(saveButton()).toBeDisabled();
    expect(sent(ASSIGN)).toEqual([]);
  });

  // Fails when a save that dropped the sender options is reported as assigned, which tells
  // the admin the source keeps only what they picked.
  it("says a save was added without the sender options it dropped", async () => {
    serve(
      () => plan(),
      () => ({ ...plan(), source_id: "s-1", ignored_args: ["external_senders", "attachment_names"] }),
    );
    await mailForm();
    type(text(MAIL_WORDS.mailboxes), SHARED);
    await userEvent.click(screen.getByRole("radio", { name: new RegExp(`^${MAIL_WORDS.externalOmit}`) }));
    await userEvent.click(screen.getByRole("checkbox", { name: MAIL_WORDS.attachmentNames }));
    await review();
    await waitFor(() => expect(saveButton()).toBeEnabled());
    fireEvent.click(saveButton());
    await waitFor(() => expect(toast).toHaveBeenCalled());
    expect(vi.mocked(toast).mock.calls).toEqual([
      [
        "Added without the outside-sender rule and the attachment-names setting. Set them on help once every Loom process runs this release.",
        "error",
        { stays: true },
      ],
    ]);
  });
});

describe("a mail source's card", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  const ADMIN: SourceCaller = { subject: "ada", admin: true, writer: true, platformAdmin: false, closed: false };
  const LIST = "news@example.com";
  const ROOM = "room@example.com";
  const verdict = (address: string, over: Record<string, unknown>) => ({
    address,
    verdict: "ok",
    rule: "",
    text: "",
    scope_text: "",
    refusal: "",
    credential_scope_verified: true,
    purpose: "",
    owner: "",
    ...over,
  });
  // After a pass: a shared mailbox the directory typed, a list read on the acknowledgement,
  // one read on its attestation, and one the directory reports as a user mailbox.
  const PASSED = () => [
    verdict(SHARED, { text: card("ok_directory").replace("{type}", "shared") }),
    verdict(LIST, {
      text: card("ok_directory").replace("{type}", "list"),
      scope_text: card("scope_unverified"),
      credential_scope_verified: false,
    }),
    verdict("desk@example.com", {
      text: card("ok_attested").replace("{purpose}", "Support queue"),
      purpose: "Support queue",
      owner: "Support team",
    }),
    verdict(ROOM, {
      verdict: "refused",
      rule: "user_mailbox",
      text: card("user_mailbox"),
      refusal: refusalText("user_mailbox", ROOM),
    }),
  ];
  const detail = (mailboxes?: unknown[], terms?: string): KnowledgeSourceDetail => ({
    name: "help",
    kind: "mcp",
    credential_mode: "worker",
    access: "namespace",
    worker_subject: "sa:fleet:mail",
    managed_by: "ada",
    reader: "mail_threads",
    created_by: "",
    created_at: "",
    config: {},
    items: [{ id: "inbox" }],
    documents: [],
    sync: {
      requested_at: "",
      last_synced_at: "",
      status: "ok",
      documents_seen: 0,
      changed: 0,
      removed: 0,
      unconverted: 0,
      unconverted_reasons: {},
      skipped: 0,
      error: "",
    },
    ...(mailboxes ? { mailboxes: mailboxes as KnowledgeSourceDetail["mailboxes"] } : {}),
    ...(terms ? { mail_terms_line: terms } : {}),
  });

  async function openCard(answer: KnowledgeSourceDetail) {
    vi.mocked(post).mockImplementation(async (path) => {
      if (path === "/v1/knowledge.source.inspect") return answer as never;
      return {} as never;
    });
    render(
      <SourceDetailsDialog
        {...NS}
        name="help"
        noun="repository"
        caller={ADMIN}
        onChanged={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    await screen.findByText("Assigned to", { selector: "dt" });
  }

  const mailboxRow = () => screen.getByText("Mailboxes", { selector: "dt" }).nextElementSibling as HTMLElement;
  const linesOf = (item: HTMLElement) => [...item.children].map((line) => line.textContent);

  // Fails when the card leaves out a mailbox, its evidence's line, the "Credential scope
  // unverified" line of one read on the acknowledgement, or a refused one's refusal, or
  // when any of them differs from the server's text.
  it("lists each mailbox with its evidence after a pass", async () => {
    await openCard(detail(PASSED()));
    const [shared, list, desk, room] = within(mailboxRow()).getAllByRole("listitem");
    expect(linesOf(shared)).toEqual([`${SHARED}: ${card("ok_directory").replace("{type}", "shared")}`]);
    expect(linesOf(list)).toEqual([
      `${LIST}: ${card("ok_directory").replace("{type}", "list")}`,
      card("scope_unverified"),
    ]);
    expect(linesOf(desk)).toEqual([`desk@example.com: ${card("ok_attested").replace("{purpose}", "Support queue")}`]);
    expect(linesOf(room)).toEqual([`${ROOM}: ${card("user_mailbox")}`, refusalText("user_mailbox", ROOM)]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when the card words a source's terms itself, or leaves out the line the entry
  // answered: under the provider's terms, and under an admin's limit.
  it("shows the entry's terms line unchanged", async () => {
    const lines = [
      "Copies kept 7 days under the provider's terms; mined decisions purge with them. " +
        "Outside senders' bodies are not stored under the provider's terms",
      "Copies kept 7 days (your limit); mined decisions purge with them",
    ];
    for (const line of lines) {
      await openCard(detail(PASSED(), line));
      const row = screen.getByText("Terms", { selector: "dt" }).nextElementSibling as HTMLElement;
      expect(row.textContent).toBe(line);
      expect(await axeViolations(document.body)).toEqual([]);
      cleanup();
    }
  });

  // Fails when a source the server answers no mailboxes for (any other source, or a
  // caller who is no namespace admin) shows a Mailboxes row.
  it("shows no mailbox row when the server answers none", async () => {
    await openCard(detail());
    expect(screen.queryByText("Mailboxes", { selector: "dt" })).toBeNull();
  });
});

describe("the mail fields", () => {
  const draft = (over: Partial<MailDraft> = {}): MailDraft => ({
    ...EMPTY_MAIL,
    on: true,
    mailboxes: SHARED,
    ...over,
  });

  // Fails when a sender option at the server's default is sent: a source that keeps the
  // defaults must save while a replica is a release behind, which refuses the fields.
  it("send each sender option only when it is not the default", () => {
    expect(mailFields(draft())).toEqual({ shape: "email_thread", mailboxes: [SHARED] });
    expect(
      mailFields(
        draft({
          external: "omit_bodies",
          exclusions: "@Example.org\nbot@example.net\n",
          automated: "include",
          attachmentNames: false,
        }),
      ),
    ).toEqual({
      shape: "email_thread",
      mailboxes: [SHARED],
      external_senders: "omit_bodies",
      sender_exclusions: ["@example.org", "bot@example.net"],
      automated_senders: "include",
      attachment_names: "off",
    });
    expect(mailFields(draft({ exclusions: "example.org" }))).toBeNull();
  });

  it("send nothing for a source of documents, and nothing while a field is wrong", () => {
    expect(mailFields(draft({ on: false }))).toEqual({});
    expect(mailFields(draft({ mailboxes: "" }))).toBeNull();
    expect(mailFields(draft({ mailboxes: "not an address" }))).toBeNull();
    expect(mailFields(draft({ attestations: { [SHARED]: { purpose: "queue", owner: "" } } }))).toBeNull();
    expect(mailFields(draft({ ack: true }))).toEqual({
      shape: "email_thread",
      mailboxes: [SHARED],
      mailbox_credential_ack: true,
    });
    expect(mailboxesOf(` ${SHARED} \n\n${SHARED.toUpperCase()}`)).toEqual([SHARED]);
  });

  it("tell an answer that ignored the mail fields from one that took them", () => {
    const mail = { shape: "email_thread" as const, mailboxes: [SHARED] };
    expect(mailUnapplied({}, {})).toBe(false);
    expect(mailUnapplied(mail, {})).toBe(true);
    expect(mailUnapplied(mail, { mailboxes: [], ignored_args: ["mailbox_credential_ack"] })).toBe(true);
    expect(mailUnapplied(mail, { mailboxes: [], ignored_args: ["paused"] })).toBe(false);
    // A server that runs the guard but not the sender rules ignores only those.
    expect(mailUnapplied(mail, { mailboxes: [], ignored_args: ["external_senders", "attachment_names"] })).toBe(false);
  });

  it("word the sender rules a save was added without", () => {
    expect(sendersLine(["attachment_names"], "help")).toBe(
      "Added without the attachment-names setting. Set it on help once every Loom process runs this release.",
    );
    expect(sendersLine(["sender_exclusions"])).toBe(
      "Not applied by this server: the sender exclusions. Try again after the upgrade.",
    );
  });
});
