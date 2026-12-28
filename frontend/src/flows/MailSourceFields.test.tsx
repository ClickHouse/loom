// A mail source from Add a source's worker-subject form: "Mailbox or list archive" sends the
// shape, the mailboxes and each attestation typed; the review shows each mailbox's verdict
// in the server's words and saves no refused mailbox; a refused save names each refused
// mailbox; a server a release behind, which answers no verdicts, gets no save the review
// would describe as guarded; and after a pass the source's card lists each mailbox with its
// evidence's text.
// The texts come from the server's own table (sdk/testdata/refusals/mail_guard.json), never
// from this file.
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
  mailboxesOf,
  mailboxRefusals,
  mailFields,
  mailUnapplied,
  MAIL_WORDS,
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

function serve(preview: () => unknown, assign: () => unknown = () => ({})) {
  const byPath: Record<string, () => unknown> = {
    "/v1/connection.list": () => ({ connections: [] }),
    "/v1/ops.capabilities": () => ({ access_lists: "pending" }),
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
  const detail = (mailboxes?: unknown[]): KnowledgeSourceDetail => ({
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

  // Fails when a source the server answers no mailboxes for (any other source, or a
  // caller who is no namespace admin) shows a Mailboxes row.
  it("shows no mailbox row when the server answers none", async () => {
    await openCard(detail());
    expect(screen.queryByText("Mailboxes", { selector: "dt" })).toBeNull();
  });
});

describe("the mail fields", () => {
  const draft = (over: Partial<MailDraft> = {}): MailDraft => ({
    on: true,
    mailboxes: SHARED,
    attestations: {},
    ack: false,
    ...over,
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
  });
});
