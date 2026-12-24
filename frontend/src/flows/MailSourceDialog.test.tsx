// A mail source from Add a source's worker-subject form: "Mailbox or list archive" sends the
// shape, the mailboxes and each attestation typed; the review shows each mailbox's verdict
// in the server's words and saves no refused mailbox; and a refused save names each
// refused mailbox. The texts come from the server's own table
// (sdk/testdata/refusals/mail_guard.json), never from this file.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { repositoryText } from "../test/opNames";
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { AddSourceDialog } from "./KnowledgeSourceDialog";
import { mailboxesOf, mailFields, MAIL_WORDS, type MailDraft } from "./MailSourceDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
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
});
