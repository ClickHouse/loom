import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LONG_CALL_MS, type WhoAmI } from "../../api";
import {
  SPEAKER_PREVIEW_MS,
  type SpeakerAddedRow,
  type SpeakerDerivedRow,
  type SpeakerPreview,
  type SpeakerPreviewDocument,
  type SpeakerPreviewNamespace,
} from "../../api/speakerErasure";
import { useStore } from "../../lib/state";
import { ApiError } from "../../lib/errors";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import { axeViolations } from "../../test/axe";
import { NO_ANSWERS, searchCommands } from "../../lib/addedRows";
import { COPIED, COVERED_LINE } from "./SpeakerAddedRows";
import {
  GROUP_PAGE,
  NOT_ADDED_YET,
  SpeakerErasure,
  UNCARRIED,
  confirmSummary,
  earlierOf,
  foundLine,
  groupsOf,
  listed,
  mirrorDerived,
  mirrorLine,
  namingLabel,
  narrowedSelection,
  selectionOf,
} from "./SpeakerErasure";

vi.mock("../../api/speakerErasure", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/speakerErasure")>();
  return { ...actual, speakerPreview: vi.fn(), requestSpeakerErasure: vi.fn() };
});
vi.mock("../../api/admin", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/admin")>();
  return { ...actual, exportErasureScope: vi.fn(), followErasureExport: vi.fn() };
});
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toast: vi.fn() }));
import { exportErasureScope } from "../../api/admin";
import { requestSpeakerErasure, speakerPreview } from "../../api/speakerErasure";
import { toast } from "../../components/Toast";
import { confirmAction } from "../../components/ConfirmDialog";

function doc(uri: string, over: Partial<SpeakerPreviewDocument> = {}): SpeakerPreviewDocument {
  return {
    source_uri: uri,
    title: "Weekly planning",
    item_time: "2026-10-02T15:00:00",
    item_type: "meeting_transcript",
    source_name: "Weekly",
    revision: 1,
    matched_names: ["Ana Ruiz"],
    selected_names: ["Ana Ruiz"],
    match_basis: "email",
    turns: 3,
    turn_sha256s: ["a".repeat(64)],
    participant_only: false,
    on_hold: false,
    hold_ids: [],
    deleted: false,
    deleted_at: null,
    role: "spoke",
    ...over,
  };
}

function block(over: Partial<SpeakerPreviewNamespace> = {}): SpeakerPreviewNamespace {
  return {
    namespace: "eng",
    documents: [],
    documents_more: 0,
    unchecked: [],
    resolved: [],
    name_suggestions: [],
    titles_naming: [],
    held: [],
    decisions_quoting: [],
    decisions_naming: [],
    decisions_outside_scope: 0,
    mentions: 0,
    changes: [],
    matched_ids: [],
    code_rows: [],
    code_rows_more: 0,
    mirrors: [],
    ...over,
  };
}

function answer(...blocks: SpeakerPreviewNamespace[]): SpeakerPreview {
  return {
    namespaces: blocks,
    preview_id: "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20",
    preview_sha256: "f".repeat(64),
    leads_with_unchecked: false,
    as_of: "2026-12-01T00:00:00",
    truncated: false,
    unchecked_namespaces: [],
    search_forms: [],
  };
}

function signIn(roles: string[], ownToken = true) {
  // An org admin's own token holds the org-wide view (`org_reach`); a third-party client's
  // session does not.
  const org_reach = ownToken && roles.includes("org_admin");
  const whoami: WhoAmI = { authenticated: true, subject: "alice", org: "dev", roles, org_reach };
  useStore.setState({
    identity: { org: "dev", namespace: "eng", agent: "loom-ui" },
    whoami,
    myNamespaces: [
      { namespace: "eng", role: "admin", status: "active" } as never,
      { namespace: "ops", role: "admin", status: "active" } as never,
    ],
  });
}

async function preview(email = "ana@acme.com") {
  await userEvent.type(screen.getByLabelText("Email addresses"), email);
  await userEvent.click(screen.getByRole("button", { name: "Preview" }));
}

beforeEach(() => signIn(["writer"]));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("the helpers", () => {
  it("reads one value a line, and commas where they split values", () => {
    expect(listed("ana@acme.com, ana@other.com\n\nana@acme.com", true)).toEqual(["ana@acme.com", "ana@other.com"]);
    expect(listed("Ruiz, Ana\nAna R.", false)).toEqual(["Ruiz, Ana", "Ana R."]);
  });

  it("keeps the selection and the hashes an answer previewed", () => {
    const a = answer(block({ documents: [doc("zoom://a", { selected_names: [] }), doc("zoom://b")] }));
    expect(selectionOf(a)).toEqual({ eng: { "zoom://a": [], "zoom://b": ["Ana Ruiz"] } });
    expect(earlierOf(a)).toEqual({
      earlier: { eng: { "zoom://a": ["a".repeat(64)], "zoom://b": ["a".repeat(64)] } },
      earlier_revisions: { eng: { "zoom://a": 1, "zoom://b": 1 } },
    });
  });

  it("names no namespace that listed no document among what a later preview compares", () => {
    const a = answer(block({ documents: [doc("zoom://a", { revision: 4 })] }), block({ namespace: "ops" }));
    expect(earlierOf(a)).toEqual({
      earlier: { eng: { "zoom://a": ["a".repeat(64)] } },
      earlier_revisions: { eng: { "zoom://a": 4 } },
    });
  });

  it("sends only the narrowed documents, each with the names added since", () => {
    const a = answer(
      block({
        documents: [
          doc("zoom://whole", {
            matched_names: ["Ana Ruiz", "Ana"],
            selected_names: ["Ana Ruiz", "Ana"],
          }),
          doc("zoom://narrow", {
            matched_names: ["Ana Ruiz", "Ana"],
            selected_names: ["Ana Ruiz", "Ana"],
          }),
          doc("zoom://out"),
        ],
      }),
    );
    const chosen = { eng: { "zoom://narrow": ["Ana Ruiz"], "zoom://out": [] } };
    expect(narrowedSelection(a, chosen, ["Ana R."])).toEqual({
      eng: { "zoom://narrow": ["Ana Ruiz", "Ana R."], "zoom://out": [] },
    });
    expect(narrowedSelection(a, selectionOf(a), [])).toEqual({});
  });

  it("says what was found, by kind and namespace", () => {
    const a = answer(
      block({ documents: [doc("zoom://a"), doc("zoom://b")] }),
      block({
        namespace: "ops",
        documents: [doc("slack://t", { item_type: "slack_thread", turns: 2 })],
      }),
    );
    expect(foundLine(a)).toBe("Found in 2 transcripts and 1 Slack thread in 2 namespaces: 8 turns.");
  });

  it("puts the groups holding a name-only match first", () => {
    const a = answer(
      block({
        documents: [
          doc("zoom://a", { source_name: "Board" }),
          doc("zoom://b", { source_name: "Weekly", match_basis: "name_only" }),
        ],
      }),
    );
    expect(groupsOf(a).map((g) => [g.source, g.nameOnly])).toEqual([
      ["Weekly", true],
      ["Board", false],
    ]);
  });
});

describe("SpeakerErasure", () => {
  it("previews this namespace for a namespace admin and changes nothing", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: [doc("zoom://a")], mentions: 27 })));
    render(<SpeakerErasure onBack={() => undefined} />);
    expect(screen.getByText("Namespace:")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview" })).toBeDisabled();
    await preview();
    expect(speakerPreview).toHaveBeenCalledWith(
      "dev",
      {
        namespaces: ["eng"],
        identifiers: { emails: ["ana@acme.com"], slack_user_ids: [], speaker_names: [] },
      },
      expect.any(AbortSignal),
    );
    expect(await screen.findByText("Found in 1 transcript: 3 turns.")).toBeInTheDocument();
    expect(
      screen.getByText("27 mentions by other speakers stay: an erasure never removes what others said."),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled();
    await waitFor(() => expect(screen.getByRole("heading", { name: "Erase a person's words" })).toHaveFocus());
  });

  it("lets an org admin preview every namespace", async () => {
    signIn(["org_admin"]);
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.click(screen.getByRole("radio", { name: "All namespaces" }));
    await preview();
    expect(vi.mocked(speakerPreview).mock.calls[0][1].namespaces).toEqual(["*"]);
  });

  it("offers an org admin's third-party session its own namespace alone, as the server refuses more", async () => {
    // The session keeps org_admin, but not the org-wide view that erasing across
    // namespaces takes.
    signIn(["org_admin"], false);
    render(<SpeakerErasure onBack={() => undefined} />);
    expect(screen.queryByRole("radio", { name: "All namespaces" })).toBeNull();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    await preview();
    expect(vi.mocked(speakerPreview).mock.calls[0][1].namespaces).toEqual(["eng"]);
  });

  it("says the wait while it searches, and Cancel keeps every entry with no message", async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(speakerPreview).mockImplementationOnce(
      (_org, _body, s) =>
        new Promise((_, reject) => {
          signal = s;
          s?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        }),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Searching this namespace for this person's words. This can take up to a minute.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(signal?.aborted).toBe(true);
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByLabelText("Email addresses")).toHaveValue("ana@acme.com");
  });

  it("tells a timeout from a refusal, and says why the holds stopped it", async () => {
    vi.mocked(speakerPreview).mockRejectedValueOnce(new DOMException("timed out", "TimeoutError"));
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The preview took too long. Preview fewer namespaces, or try again.",
    );
    const holds = "Loom couldn't read this namespace's legal holds; preview again in a moment.";
    vi.mocked(speakerPreview).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "HOLDS_UNREADABLE", message: holds, requestId: "r" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(holds);
  });

  it("shows what could not be checked first, and the no-match line", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce({
      ...answer(
        block({
          unchecked: [
            {
              source_name: "Weekly",
              documents: 412,
              reason: "no_participant_emails",
              hint: "Weekly (Zoom): 412 transcripts have no attendee emails.",
            },
          ],
        }),
      ),
      leads_with_unchecked: true,
      unchecked_namespaces: ["sales", "support"],
    });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText("Weekly (Zoom): 412 transcripts have no attendee emails.")).toBeInTheDocument();
    expect(screen.getByText("2 namespaces were not checked.")).toBeInTheDocument();
    // Every cause is named, and the way past each that previewing again at once does not change.
    expect(
      screen.getByText(
        /ran out of time, past the first 500 namespaces, past the first 200 mirrors whose copies it counts, when its chats store more than 100 Slack member IDs beside the emails, when more than 100 of its accounts hold one of the emails \(a shared address\), when more than 1,000 of its documents wait for delivery to ClickHouse, or when the Slack member IDs or other accounts found/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Documents waiting for delivery land in a moment: preview again then\./),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /holds more IDs for the emails than one erasure takes, or shares an email among more than 100 accounts: preview it by the person's member IDs, accounts or names/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/without the email, which leaves out what matches only by the email/)).toBeInTheDocument();
    expect(screen.getByText("No match by these identifiers in the documents Loom could check.")).toBeInTheDocument();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ namespace: "sales" })));
    await userEvent.click(screen.getByRole("button", { name: "Preview those namespaces" }));
    await waitFor(() => expect(vi.mocked(speakerPreview).mock.calls[1][1].namespaces).toEqual(["sales", "support"]));
  });

  // Fails when Preview those namespaces previews the first 500 and drops the rest.
  it("keeps the namespaces past the next 500 unchecked until a later preview reaches them", async () => {
    const left = Array.from({ length: 1200 }, (_, i) => `ns-${String(i + 1).padStart(4, "0")}`);
    vi.mocked(speakerPreview).mockResolvedValueOnce({
      ...answer(block()),
      unchecked_namespaces: left,
    });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText("1,200 namespaces were not checked.")).toBeInTheDocument();
    vi.mocked(speakerPreview).mockResolvedValueOnce({
      ...answer(block({ namespace: "ns-0001" })),
      unchecked_namespaces: ["ns-0500"],
    });
    await userEvent.click(screen.getByRole("button", { name: "Preview those namespaces" }));
    expect(await screen.findByText("701 namespaces were not checked.")).toBeInTheDocument();
    expect(vi.mocked(speakerPreview).mock.calls[1][1].namespaces).toEqual(left.slice(0, 500));
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ namespace: "ns-0500" })));
    await userEvent.click(screen.getByRole("button", { name: "Preview those namespaces" }));
    await waitFor(() =>
      expect(vi.mocked(speakerPreview).mock.calls[2][1].namespaces).toEqual(["ns-0500", ...left.slice(500, 999)]),
    );
  });

  // Fails when Preview again of the namespaces just previewed drops those an earlier
  // answer left unchecked past them.
  it("keeps the rest unchecked when the admin previews the next 500 again", async () => {
    const left = Array.from({ length: 620 }, (_, i) => `ns-${String(i + 1).padStart(4, "0")}`);
    const nameOnly = (selected: string[]) =>
      doc("zoom://a", {
        match_basis: "name_only",
        matched_names: ["Ana R."],
        selected_names: selected,
      });
    vi.mocked(speakerPreview).mockResolvedValueOnce({
      ...answer(block()),
      unchecked_namespaces: left,
    });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText("620 namespaces were not checked.")).toBeInTheDocument();
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(block({ namespace: "ns-0001", documents: [nameOnly(["Ana R."])] })),
    );
    await userEvent.click(screen.getByRole("button", { name: "Preview those namespaces" }));
    expect(await screen.findByText("120 namespaces were not checked.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox", { name: "Weekly planning · 2026-10-02" }));
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ namespace: "ns-0001", documents: [nameOnly([])] })));
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    await waitFor(() => expect(screen.queryByText(/Your choices changed/)).toBeNull());
    expect(vi.mocked(speakerPreview).mock.calls[2][1].namespaces).toEqual(left.slice(0, 500));
    expect(screen.getByText("120 namespaces were not checked.")).toBeInTheDocument();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ namespace: "ns-0501" })));
    await userEvent.click(screen.getByRole("button", { name: "Preview those namespaces" }));
    await waitFor(() => expect(vi.mocked(speakerPreview).mock.calls[3][1].namespaces).toEqual(left.slice(500)));
  });

  // Fails when the tab shows the server's text, which names an op the tab never calls, or
  // leaves the scope on All namespaces, or drops what was typed.
  it("answers an org-wide preview past the setting with its own line and the Chosen namespaces picker", async () => {
    signIn(["org_admin"]);
    vi.mocked(speakerPreview).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "This organization has more namespaces than erasure_preview_org_max_namespaces allows.",
        detail: { code: "VALIDATION_FAILED", reason: "preview_org_too_large" },
      }),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.click(screen.getByRole("radio", { name: "All namespaces" }));
    await preview();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Too many namespaces for one org-wide preview; choose namespaces to preview (500 at a time).",
    );
    expect(screen.queryByText(/erasure_preview_org_max_namespaces/)).toBeNull();
    expect(screen.getByRole("radio", { name: "Chosen namespaces" })).toBeChecked();
    expect(screen.getByRole("group", { name: "Namespaces" })).toBeInTheDocument();
    expect(screen.getByLabelText("Email addresses")).toHaveValue("ana@acme.com");
    expect(vi.mocked(speakerPreview).mock.calls[0][1].namespaces).toEqual(["*"]);
  });

  it("badges a written item's commenter, and no role for a thread the person only received", async () => {
    const docs = [
      doc("issue://1", { item_type: "issue_thread", source_name: "Tracker", role: "commented" }),
      doc("mail://1", {
        item_type: "email_thread",
        source_name: "Mail",
        role: "participant",
        participant_only: true,
        turns: 0,
        turn_sha256s: [],
      }),
    ];
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: docs })));
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await userEvent.click(await screen.findByRole("button", { name: /^eng · Tracker · 1 document/ }));
    await userEvent.click(screen.getByRole("button", { name: /^eng · Mail · 1 document/ }));
    expect(screen.getAllByText("Commenter")).toHaveLength(1);
    expect(screen.getByText("Participant only")).toBeInTheDocument();
  });

  it("groups documents by source with name-only groups open, and a choice marks the preview changed", async () => {
    const docs = [
      doc("zoom://n", {
        match_basis: "name_only",
        matched_names: ["Ana R."],
        selected_names: ["Ana R."],
      }),
      doc("zoom://e", {
        title: "Board prep",
        source_name: "Board",
        on_hold: true,
        hold_ids: ["H-7"],
        deleted: true,
      }),
    ];
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: docs })));
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    const nameOnly = await screen.findByRole("button", {
      name: "eng · Weekly · 1 document · 3 turns",
    });
    expect(nameOnly).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Name only: these can be other people with the same name.")).toBeInTheDocument();
    const board = screen.getByRole("button", { name: "eng · Board · 1 document · 3 turns" });
    expect(board).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(board);
    expect(screen.getByText("Deleted, still restorable")).toBeInTheDocument();
    expect(screen.getByText("Legal hold H-7")).toBeInTheDocument();
    expect(
      screen.getByText(
        "1 transcript is on legal hold H-7: this person's 3 turns in it stay searchable until the hold is released, and an erasure would erase them then.",
      ),
    ).toBeInTheDocument();

    await userEvent.click(screen.getByRole("checkbox", { name: "Weekly planning · 2026-10-02" }));
    expect(
      screen.getByText("Your choices changed. Preview again to see what this selection would erase."),
    ).toBeInTheDocument();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: docs })));
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    const body = vi.mocked(speakerPreview).mock.calls[1][1];
    expect(body.selection?.eng["zoom://n"]).toEqual([]);
    expect(body.earlier?.eng["zoom://e"]).toEqual(["a".repeat(64)]);
    await waitFor(() => expect(screen.queryByText(/Your choices changed/)).toBeNull());
  });

  it("shows 50 rows of a group, then 50 more", async () => {
    const docs = Array.from({ length: GROUP_PAGE + 5 }, (_, i) =>
      doc(`zoom://${i}`, { match_basis: "name_only", title: `Call ${i}` }),
    );
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: docs })));
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    const table = await screen.findByRole("table");
    expect(within(table).getAllByRole("checkbox")).toHaveLength(GROUP_PAGE);
    await userEvent.click(screen.getByRole("button", { name: "Show 5 more" }));
    expect(within(screen.getByRole("table")).getAllByRole("checkbox")).toHaveLength(GROUP_PAGE + 5);
  });

  it("adds a suggested name to the next preview, selected in the documents already listed", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({
          documents: [
            doc("zoom://a"),
            doc("zoom://b", {
              matched_names: ["Ana Ruiz", "Ana"],
              selected_names: ["Ana Ruiz", "Ana"],
            }),
          ],
          name_suggestions: [{ label: "Ana R.", sources: [{ name: "Weekly", items: 37 }], sample_turn: "hi there" }],
        }),
      ),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await userEvent.click(await screen.findByRole("button", { name: "eng · Weekly · 2 documents · 6 turns" }));
    await userEvent.click(screen.getByRole("button", { name: "Ana in Weekly planning" }));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Ana R. (37 documents of Weekly)" }));
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    const body = vi.mocked(speakerPreview).mock.calls[1][1];
    expect(body.identifiers.speaker_names).toEqual(["Ana R."]);
    // zoom://a is not named, so the server selects "Ana R." wherever it matches there; the
    // narrowed zoom://b carries it beside the name kept.
    expect(body.selection).toEqual({ eng: { "zoom://b": ["Ana Ruiz", "Ana R."] } });
  });

  // Fails when an account a source's user directory found shows no step or login, or a
  // suggestion hides the account ID that searches its source's items once given.
  it("shows an account a user directory found with its login, and a suggestion's account ID", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({
          documents: [doc("issue://1", { item_type: "issue_thread", role: "authored" })],
          matched_ids: [
            {
              kind: "github",
              id: "id:4242",
              id_sha256: "b".repeat(64),
              step: "directory",
              display_names: [],
              current_name: "ana-r",
              no_display_name: false,
            },
          ],
          name_suggestions: [
            { label: "Ana R.", sources: [{ name: "Tracker", items: 2 }], sample_turn: "", upstream_id: "linear:a0" },
          ],
        }),
      ),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(
      await screen.findByText("github id:4242: found from the email in the source's user directory; now ana-r."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Account linear:a0: add it under Accounts in other sources to search its items."),
    ).toBeInTheDocument();
  });

  it("names the namespace of each warning and suggestion when several were previewed", async () => {
    signIn(["org_admin"]);
    const hint = {
      source_name: "Weekly",
      documents: 3,
      reason: "no_participant_emails" as const,
      hint: "Weekly (Zoom): 3.",
    };
    const suggestion = {
      label: "Ana R.",
      sources: [{ name: "Weekly", items: 2 }],
      sample_turn: "",
    };
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({ unchecked: [hint], name_suggestions: [suggestion] }),
        block({ namespace: "ops", unchecked: [hint], name_suggestions: [suggestion] }),
      ),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.click(screen.getByRole("radio", { name: "All namespaces" }));
    await preview();
    expect(await screen.findByText("eng: Weekly (Zoom): 3.")).toBeInTheDocument();
    expect(screen.getByText("ops: Weekly (Zoom): 3.")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Ana R. (eng: 2 documents of Weekly)" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Ana R. (ops: 2 documents of Weekly)" })).toBeInTheDocument();
  });

  it("lists every change under its namespace, repeated lines included, and each Slack lookup once", async () => {
    signIn(["org_admin"]);
    const errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const resolved = [
      { email: "ana@acme.com", workspace: "T1", member_ids: ["U1"] },
      { email: "ana@acme.com", workspace: "T2", member_ids: ["U2"] },
      // Stored beside the email: the matched accounts show it, with how it was found.
      { email: "ana@acme.com", workspace: "", member_ids: ["U3"] },
    ];
    const line = "Weekly planning changed since the preview";
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(block({ resolved, changes: [line, line] }), block({ namespace: "ops", resolved, changes: [line] })),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.click(screen.getByRole("radio", { name: "All namespaces" }));
    await preview();
    expect(await screen.findAllByText(`eng: ${line}`)).toHaveLength(2);
    expect(screen.getByText(`ops: ${line}`)).toBeInTheDocument();
    expect(screen.getByText("ana@acme.com is U1 in the Slack workspace T1.")).toBeInTheDocument();
    expect(screen.getByText("ana@acme.com is U2 in the Slack workspace T2.")).toBeInTheDocument();
    expect(screen.queryByText(/is U3 in the Slack workspace/)).not.toBeInTheDocument();
    expect(errors.mock.calls.flat().join(" ")).not.toMatch(/same key/);
    errors.mockRestore();
  });

  // Fails when every block that answers a chat member ID repeats its line: an org-wide
  // preview would list each account once a namespace.
  it("shows each matched account once, with the namespaces that answered it", async () => {
    signIn(["org_admin"]);
    const u07 = (display: string[]) => ({
      kind: "slack",
      id: "U07",
      id_sha256: "c".repeat(64),
      step: "email" as const,
      display_names: display,
      current_name: "",
      no_display_name: display.length === 0,
    });
    const namespaces = ["eng", "ops", "sales", "support", "web", "wiki"];
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(...namespaces.map((ns, i) => block({ namespace: ns, matched_ids: [u07(i === 1 ? ["Ana Ruiz"] : [])] }))),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.click(screen.getByRole("radio", { name: "All namespaces" }));
    await preview();
    expect(
      await screen.findByText(
        "slack U07: found from the email (stored beside it, or in the participant's stored identity); shown as Ana Ruiz. In 6 namespaces: eng, ops, sales, support, web and 1 more.",
      ),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("checkbox", { name: "U07 is not this person's: leave it out" })).toHaveLength(1);
    expect(
      screen.getByText(
        "An ID left out matches no document in the next preview, though a document that stores the email beside it still matches by the email.",
      ),
    ).toBeInTheDocument();
  });

  // Fails when a preview that matched no account, given no other identifier, offers
  // Continue: the request would name no one, and the server refuses it.
  it("offers no erasure for a preview that matched no identifier", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.type(screen.getByLabelText("Accounts in other sources"), "github:octo-ana");
    await userEvent.click(screen.getByRole("button", { name: "Preview" }));
    const next = await screen.findByRole("button", { name: "Continue" });
    expect(next).toBeDisabled();
    expect(next).toHaveAccessibleDescription(
      "This preview matched no account and was given no email, Slack member ID or name, so an erasure would name no one. Preview again with one of them.",
    );
  });

  it("sends the accounts given and shows each matched account, the change history and the mirror", async () => {
    const added = block({
      documents: [doc("issue://1", { item_type: "issue_thread", role: "commented" })],
      matched_ids: [
        {
          kind: "github",
          id: "octo-ana",
          id_sha256: "b".repeat(64),
          step: "supplied",
          display_names: [],
          current_name: "",
          no_display_name: false,
        },
        {
          kind: "slack",
          id: "U07",
          id_sha256: "c".repeat(64),
          step: "email",
          display_names: [],
          current_name: "",
          no_display_name: true,
        },
      ],
      code_rows: [
        {
          repository: "acme/app",
          number: 7,
          row_kind: "review_comment",
          time: "2026-11-03T10:00:00",
        },
      ],
      code_rows_more: 2,
      mirrors: [{ code: "acl-0123456789abcdef0123abcd", sources: ["Team Drive"], count: null }],
    });
    vi.mocked(speakerPreview).mockResolvedValueOnce({
      ...answer(added),
      search_forms: ["octo-ana", "@octo-ana"],
    });
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.type(screen.getByLabelText("Accounts in other sources"), "github:octo-ana");
    await preview();
    expect(speakerPreview).toHaveBeenCalledWith(
      "dev",
      {
        namespaces: ["eng"],
        identifiers: {
          emails: ["ana@acme.com"],
          slack_user_ids: [],
          speaker_names: [],
          upstream_ids: ["github:octo-ana"],
        },
      },
      expect.any(AbortSignal),
    );
    expect(await screen.findByText("github octo-ana: given.")).toBeInTheDocument();
    expect(
      screen.getByText(
        /^slack U07: found from the email \(stored beside it, or in the participant's stored identity\)\. No display name in the turns/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Found in 1 issue: 3 turns.")).toBeInTheDocument();
    expect(screen.getByText("Forms a text may name this person by: octo-ana, @octo-ana")).toBeInTheDocument();
    expect(screen.getByText("eng · acme/app · 3 change-history rows by this person's login (1 listed)")).toBeVisible();
    expect(screen.getByText("Review comment on #7 · 2026-11-03")).toBeVisible();
    expect(
      screen.getByText(
        "Team Drive keeps per-item copies in a mirror: this erasure erases this person's words there too, whether or not you can read the mirror.",
      ),
    ).toBeInTheDocument();
    const lines = confirmSummary(answer(added), {
      keepTitles: [],
      includeNamingDecisions: false,
      retitleLater: true,
      leaveMirrors: [],
    });
    expect(lines).toContain(
      "3 change-history rows by this person's login in eng lose their text: each keeps its number, files and merge commit.",
    );
  });

  // Fails when a source no longer mirrored, whose copies the switch is retiring, is told to
  // be removed, a mirrored one beside it loses what an erasure leaves, or the count of the
  // person's documents in the mirror is put on one source's copies.
  it("says a switched source's copies in a mirror need no action", () => {
    const line = { sources: ["Notes", "Team Drive"], retiring: ["Notes"] };
    expect(mirrorLine(line, 2)).toBe(
      "Team Drive keeps per-item copies in a mirror holding 2 documents of this person's: this erasure erases this person's words there too, whether or not you can read the mirror. Notes is no longer mirrored: its copies there are being retired by the switch and need no action.",
    );
    expect(mirrorLine(line)).toBe(
      "Team Drive keeps per-item copies in a mirror: this erasure erases this person's words there too, whether or not you can read the mirror. Notes is no longer mirrored: its copies there are being retired by the switch and need no action.",
    );
    expect(mirrorLine({ sources: ["Notes", "Wiki"], retiring: ["Notes", "Wiki"] }, 1)).toBe(
      "Notes, Wiki are no longer mirrored: their copies in a mirror holding 1 document of this person's are being retired by the switch and need no action.",
    );
    expect(mirrorLine({ sources: ["Team Drive"] })).toBe(
      "Team Drive keeps per-item copies in a mirror: this erasure erases this person's words there too, whether or not you can read the mirror.",
    );
    expect(mirrorLine({ sources: ["Team Drive"] }, null, true)).toBe(
      "Team Drive keeps per-item copies in a mirror: this erasure leaves them. Removing the source or erasing the namespace removes them.",
    );
  });

  // Fails when a platform admin's mirror line loses the derived rows behind it that the
  // preview does not list, or a line without the figure (anyone else's) says any.
  it("says how many derived rows sit behind a mirror only when the line carries the figure", () => {
    expect(mirrorDerived(2)).toBe(" 2 derived rows built from this person's items behind this mirror are not listed.");
    expect(mirrorDerived(1)).toBe(" 1 derived row built from this person's items behind this mirror is not listed.");
    expect(mirrorDerived(0)).toBe(" 0 derived rows built from this person's items behind this mirror are not listed.");
    expect(mirrorDerived(null)).toBe("");
    expect(mirrorDerived(undefined)).toBe("");
  });

  // Fails when a member ID found from the email that is another person's (a reused email)
  // cannot be left out, or still reaches the next preview or the erasure request.
  it("leaves a Slack member ID found from the email out of the next preview and the request", async () => {
    const matched = (id: string, step: "email" | "supplied") => ({
      kind: "slack",
      id,
      id_sha256: "c".repeat(64),
      step,
      display_names: ["Ana Ruiz"],
      current_name: "",
      no_display_name: false,
    });
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({
          documents: [doc("slack://1")],
          matched_ids: [matched("U07", "email"), matched("U42", "supplied")],
        }),
      ),
    );
    vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({
      erasure_id: "e1",
      status: "in_progress",
    });
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.type(screen.getByLabelText("Slack member IDs"), "U42");
    await preview();
    // A given ID is edited in its field, never left out here.
    expect(screen.queryByRole("checkbox", { name: /^U42 is not/ })).not.toBeInTheDocument();
    await userEvent.click(await screen.findByRole("checkbox", { name: "U07 is not this person's: leave it out" }));
    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(block({ documents: [doc("zoom://a")], matched_ids: [matched("U42", "supplied")] })),
    );
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    const body = vi.mocked(speakerPreview).mock.calls[1][1];
    expect(body.identifiers.left_out_slack_user_ids).toEqual(["U07"]);
    // Listed as left out, so clearing it matches it again in the next preview.
    expect(await screen.findByRole("checkbox", { name: "U07" })).toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
    await userEvent.click(screen.getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(requestSpeakerErasure).toHaveBeenCalledTimes(1));
    const [, request] = vi.mocked(requestSpeakerErasure).mock.calls[0];
    expect(JSON.parse(request.scope_value).identifiers.slack_user_ids).toEqual(["U42"]);
  });

  it("renders an older server's answer, which carries none of the fields added since", async () => {
    // During an upgrade an older replica answers without matched accounts, change-history
    // rows, mirrors, search forms or a document's role.
    const listed = doc("zoom://a");
    delete listed.role;
    const older = block({ documents: [listed] });
    for (const key of ["matched_ids", "code_rows", "code_rows_more", "mirrors"] as const) delete older[key];
    const sent = answer(older);
    delete sent.search_forms;
    vi.mocked(speakerPreview).mockResolvedValueOnce(sent);
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText("Found in 1 transcript: 3 turns.")).toBeInTheDocument();
    expect(screen.queryByText(/Forms a text may name this person by/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Accounts matched/)).not.toBeInTheDocument();
    expect(screen.queryByText(/change-history row/)).not.toBeInTheDocument();
    const lines = confirmSummary(sent, {
      keepTitles: [],
      includeNamingDecisions: false,
      retitleLater: true,
      leaveMirrors: [],
    });
    expect(lines.filter((l) => /change-history|mirror/.test(l))).toEqual([]);
    expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled();
  });

  it("counts the documents past the list", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(block({ documents: [doc("zoom://a"), doc("zoom://b")], documents_more: 1 })),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(
      await screen.findByText(
        "2 of 3 documents in eng are listed. Erasing also removes this person's turns from the 1 other that matches by email or Slack ID, never from name-only ones.",
      ),
    ).toBeInTheDocument();
  });

  it("says what an erasure would do to titles and decisions, in the conditional", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({
          documents: [doc("zoom://a")],
          titles_naming: [
            {
              source_uri: "zoom://a",
              title: "Interview: Ana Ruiz",
              matched_text: "Ana Ruiz",
              can_retitle: true,
              decisions_citing: 5,
            },
            {
              source_uri: "slack://c",
              title: "ana-ruiz-onboarding",
              matched_text: "ana-ruiz",
              can_retitle: false,
              decisions_citing: 0,
            },
          ],
          decisions_quoting: Array.from({ length: 11 }, (_, i) => ({
            memory_id: `m${i}`,
            namespace: "eng",
            memory_key: `k${i}`,
            outcome: "",
            frozen: i < 2,
            frozen_by: i < 2 ? "pinned" : "",
            source_uri: "",
            scrub_only: i === 9,
            kept: i === 10,
          })),
          decisions_naming: [{ memory_id: "n1", namespace: "eng", outcome: "", by_field: true, kept: true }],
          decisions_outside_scope: 2,
        }),
      ),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText("“Interview: Ana Ruiz” · Would be retitled")).toBeInTheDocument();
    expect(screen.getByText("“ana-ruiz-onboarding” · Kept: Slack owns the channel name")).toBeInTheDocument();
    expect(
      screen.getByText("9 decisions quote this person; an erasure would delete them, 2 of them kept by a person."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "1 decision stays; this person's words are removed from its earlier versions and pending proposals.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "1 decision recorded directly stays as written: its current version still quotes this person, whose words are removed only from earlier versions and pending proposals.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "1 decision names this person without quoting them. An erasure keeps this decision, recorded directly, and removes this person's words from its earlier versions and pending proposals, unlinking it from this person as owner or decision maker.",
      ),
    ).toBeInTheDocument();
    // An answer that says nothing of the confirmation's reach comes from a server that
    // records no copy left outside.
    expect(
      screen.getByText(
        "2 decisions that quote or name this person are in namespaces you don't administer: only an org admin's erasure can change them.",
      ),
    ).toBeInTheDocument();
  });

  it("asks for a reference before the preview, and the answered preview passes axe", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({
          documents: [doc("zoom://a"), doc("zoom://n", { match_basis: "name_only", matched_names: ["Ana R."] })],
          unchecked: [
            {
              source_name: "Weekly",
              documents: 3,
              reason: "no_participant_emails",
              hint: "Weekly: 3.",
            },
          ],
          name_suggestions: [{ label: "Ana R.", sources: [{ name: "Weekly", items: 2 }], sample_turn: "hi" }],
          documents_more: 4,
        }),
      ),
    );
    const { container } = render(<SpeakerErasure onBack={() => undefined} />);
    expect(screen.getByRole("textbox", { name: "Reference" })).toHaveAccessibleDescription(
      "The request's ticket id. Don't include the person's name or email.",
    );
    await preview();
    await screen.findByRole("button", { name: "Continue" });
    expect(await axeViolations(container)).toEqual([]);
  });

  it("asks before Back to erasures leaves an answered preview", async () => {
    const onBack = vi.fn();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    render(<SpeakerErasure onBack={onBack} />);
    await preview();
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(await screen.findByRole("button", { name: "Back to erasures" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Leave this erasure?" }));
    expect(onBack).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Back to erasures" }));
    await waitFor(() => expect(onBack).toHaveBeenCalledTimes(1));
  });

  it("asks before leaving once a preview answered", async () => {
    const onBack = vi.fn();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    render(<SpeakerErasure onBack={onBack} />);
    await userEvent.click(screen.getByRole("button", { name: "Erasures" }));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(onBack).toHaveBeenCalledTimes(1);
    await preview();
    await screen.findByRole("button", { name: "Continue" });
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(screen.getByRole("button", { name: "Erasures" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Leave this erasure?", message: "Your choices are lost." }),
    );
    expect(onBack).toHaveBeenCalledTimes(1);
    await act(async () => undefined);
  });

  describe("the confirm step", () => {
    const titled = () =>
      answer(
        block({
          documents: [
            doc("zoom://a"),
            doc("zoom://held", { on_hold: true, hold_ids: ["H-7"], turns: 14 }),
            doc("zoom://gone", { deleted: true, deleted_at: "2026-12-01T00:00:00" }),
            doc("zoom://n", {
              match_basis: "name_only",
              matched_names: ["Ana R."],
              selected_names: ["Ana R."],
            }),
          ],
          titles_naming: [
            {
              source_uri: "zoom://a",
              title: "Interview: Ana Ruiz",
              matched_text: "Ana Ruiz",
              can_retitle: true,
              decisions_citing: 0,
            },
          ],
          decisions_quoting: [
            {
              memory_id: "m1",
              namespace: "eng",
              memory_key: "k1",
              outcome: "",
              frozen: false,
              frozen_by: "",
              source_uri: "zoom://a",
            },
          ],
          decisions_outside_scope: 2,
        }),
      );

    it("summarizes the answer on screen and its variants", () => {
      const lines = confirmSummary(titled(), {
        keepTitles: [],
        includeNamingDecisions: false,
        retitleLater: true,
        leaveMirrors: [],
      });
      expect(lines[0]).toBe(
        "Erase this person's words? Their turns are removed from 4 documents, 1 title is rewritten, older versions are purged, and 1 decision is deleted. Later syncs will not bring them back. This cannot be undone.",
      );
      expect(lines).toContain(
        "Future meetings will also drop turns by anyone shown as 'Ana R.' unless their email differs.",
      );
      expect(lines).toContain(
        "Their 14 turns in 1 document on legal hold H-7 stay searchable until the hold is released, then are erased.",
      );
      expect(lines).toContain("1 deleted document is removed for good: it can no longer be restored.");
      expect(lines).toContain(
        "2 decisions that quote or name this person are in namespaces you don't administer: only an org admin's erasure can change them.",
      );
      const kept = confirmSummary(titled(), {
        keepTitles: ["eng/zoom://a"],
        includeNamingDecisions: false,
        retitleLater: true,
        leaveMirrors: [],
      });
      expect(kept[0]).toContain("0 titles are rewritten");
      expect(kept).toContain("1 title that names them is kept, and the erasure record lists it.");
    });

    it("counts the decisions that stay with this person removed apart from the ones deleted", () => {
      const decision = (i: number, scrubOnly: boolean, kept = false) => ({
        memory_id: `m${i}`,
        namespace: "eng",
        memory_key: `k${i}`,
        outcome: "",
        frozen: false,
        frozen_by: "",
        source_uri: "",
        scrub_only: scrubOnly,
        kept,
      });
      const shown = answer(
        block({
          documents: [doc("zoom://a")],
          decisions_quoting: [
            decision(1, false),
            decision(2, true),
            decision(3, true),
            decision(4, true, true),
            decision(5, false, true),
            decision(6, false, true),
          ],
          decisions_naming: [
            { memory_id: "n1", namespace: "eng", outcome: "", by_field: true },
            { memory_id: "n2", namespace: "eng", outcome: "" },
          ],
        }),
      );
      const off = confirmSummary(shown, {
        keepTitles: [],
        includeNamingDecisions: false,
        retitleLater: true,
        leaveMirrors: [],
      });
      expect(off[0]).toContain("1 decision is deleted");
      expect(off).toContain(
        "3 decisions stay; this person's words are removed from their earlier versions and pending proposals.",
      );
      // Another writer's decisions whose current version quotes this person stay as written.
      expect(off).toContain(
        "2 decisions recorded directly stay as written: their current versions still quote this person, whose words are removed only from earlier versions and pending proposals.",
      );
      expect(off).toContain(
        "1 decision that names this person stays, no longer linked to this person as owner or decision maker.",
      );
      const on = confirmSummary(shown, {
        keepTitles: [],
        includeNamingDecisions: true,
        retitleLater: true,
        leaveMirrors: [],
      });
      expect(on[0]).toContain("3 decisions are deleted");
      expect(on.some((l) => l.includes("no longer linked"))).toBe(false);
    });

    it("counts a naming decision another writer holds as staying whatever the option asks", () => {
      const shown = answer(
        block({
          documents: [doc("zoom://a")],
          decisions_naming: [
            { memory_id: "n1", namespace: "eng", outcome: "", by_field: true, kept: true },
            { memory_id: "n2", namespace: "eng", outcome: "", by_field: true },
          ],
        }),
      );
      const on = confirmSummary(shown, {
        keepTitles: [],
        includeNamingDecisions: true,
        retitleLater: true,
        leaveMirrors: [],
      });
      expect(on[0]).toContain("1 decision is deleted");
      expect(on).toContain(
        "1 decision that names this person stays, no longer linked to this person as owner or decision maker.",
      );
    });

    it("disables Continue while the selection changed since the preview", async () => {
      vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: [doc("zoom://a")] })));
      render(<SpeakerErasure onBack={() => undefined} />);
      await preview();
      const go = await screen.findByRole("button", { name: "Continue" });
      expect(go).toBeEnabled();
      await userEvent.click(screen.getByRole("checkbox", { name: "Every document of Weekly in eng" }));
      expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();
      expect(screen.getByText("Preview again to see what this selection erases.")).toBeInTheDocument();
    });

    it("erases what the answer on screen shows once the word is typed, and returns to the table", async () => {
      const onBack = vi.fn();
      vi.mocked(speakerPreview).mockResolvedValueOnce(titled());
      vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({
        erasure_id: "e1",
        status: "in_progress",
      });
      const { container } = render(<SpeakerErasure onBack={onBack} />);
      await userEvent.type(screen.getByRole("textbox", { name: "Reference" }), "PRIV-4411");
      await preview();
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      const erase = screen.getByRole("button", { name: "Erase" });
      expect(erase).toBeDisabled();
      await userEvent.click(screen.getByRole("checkbox", { name: "Keep “Interview: Ana Ruiz”" }));
      await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
      expect(await axeViolations(container)).toEqual([]);
      await userEvent.click(screen.getByRole("button", { name: "Erase" }));
      await waitFor(() => expect(onBack).toHaveBeenCalledWith(true));
      const [org, body] = vi.mocked(requestSpeakerErasure).mock.calls[0];
      expect(org).toBe("dev");
      expect(body.reference).toBe("PRIV-4411");
      expect(body.preview_sha256).toBe("f".repeat(64));
      expect(JSON.parse(body.scope_value).titles).toEqual({ eng: { "zoom://a": "keep" } });
      expect(toast).toHaveBeenCalledWith("Erasure started; it shows below as in progress until it ends", "ok");
    });

    it("exports the person a preview found into one file, with the request the answer builds", async () => {
      const createUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:x");
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
      vi.mocked(speakerPreview).mockResolvedValueOnce(titled());
      vi.mocked(exportErasureScope).mockResolvedValueOnce({
        exported_at: "",
        as_of: "",
        counts: {},
        items: { rows: [{ source_uri: "zoom://a" }], count: 1, truncated: false, next: null },
        unchecked: [],
      });
      render(<SpeakerErasure onBack={vi.fn()} />);
      await preview();
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      await userEvent.click(screen.getByRole("button", { name: "Export person data" }));
      expect(await screen.findByRole("status")).toHaveTextContent("The file is saved: 1 page, 1 row written.");
      const [org, scope] = vi.mocked(exportErasureScope).mock.calls[0];
      expect(org).toBe("dev");
      expect(scope.scope_type).toBe("speaker");
      expect(JSON.parse(scope.scope_value).namespaces).toEqual(["eng"]);
      expect(createUrl).toHaveBeenCalledTimes(1);
    });

    it("waits for an export page past the preview's bound, as for any long call", async () => {
      vi.mocked(speakerPreview).mockResolvedValueOnce(titled());
      let page: AbortSignal | undefined;
      vi.mocked(exportErasureScope).mockImplementationOnce((_org, _scope, _requester, signal) => {
        page = signal;
        return new Promise(() => undefined);
      });
      render(<SpeakerErasure onBack={vi.fn()} />);
      await preview();
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      vi.useFakeTimers();
      // The runtime's timeout signal runs on a clock fake timers do not reach: this one
      // times out on the faked clock, whatever bound the page asks for.
      const clock = vi.spyOn(AbortSignal, "timeout").mockImplementation((ms) => {
        const timer = new AbortController();
        setTimeout(() => timer.abort(new DOMException("signal timed out", "TimeoutError")), ms);
        return timer.signal;
      });
      try {
        fireEvent.click(screen.getByRole("button", { name: "Export person data" }));
        await vi.advanceTimersByTimeAsync(SPEAKER_PREVIEW_MS + 1_000);
        expect(page?.aborted).toBe(false);
        expect(screen.getByRole("status")).toHaveTextContent(/^Writing the file/);
        await vi.advanceTimersByTimeAsync(LONG_CALL_MS);
        expect(page?.aborted).toBe(true);
      } finally {
        clock.mockRestore();
        vi.useRealTimers();
      }
    });

    it("says why Export person data opened no file when the save picker refuses it", async () => {
      const picker = vi.fn(async () => {
        throw new DOMException("denied", "NotAllowedError");
      });
      (globalThis as { showSaveFilePicker?: unknown }).showSaveFilePicker = picker;
      try {
        vi.mocked(speakerPreview).mockResolvedValueOnce(titled());
        render(<SpeakerErasure onBack={vi.fn()} />);
        await preview();
        await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
        await userEvent.click(screen.getByRole("button", { name: "Export person data" }));
        expect(await screen.findByText(/^Couldn't export this person: /)).toBeInTheDocument();
        expect(picker).toHaveBeenCalledTimes(1);
        expect(exportErasureScope).not.toHaveBeenCalled();
        expect(screen.getByRole("button", { name: "Export person data" })).toBeEnabled();
      } finally {
        delete (globalThis as { showSaveFilePicker?: unknown }).showSaveFilePicker;
      }
    });

    // Fails when an erasure started from a removal request does not name the request, or
    // names the admin as its requester in place of the person who asked.
    it("names the removal request it answers and its requester", async () => {
      vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: [doc("zoom://a")] })));
      vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({
        erasure_id: "e1",
        status: "in_progress",
      });
      const start = {
        namespaces: ["eng"],
        email: "ana@acme.com",
        requester: "ana@acme.com",
        reportId: "rep-1",
      };
      render(<SpeakerErasure onBack={() => undefined} start={start} />);
      // Who is prefilled: Preview needs nothing typed.
      expect(screen.getByLabelText("Email addresses")).toHaveValue("ana@acme.com");
      await userEvent.click(screen.getByRole("button", { name: "Preview" }));
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
      await userEvent.click(screen.getByRole("button", { name: "Erase" }));
      await waitFor(() => expect(requestSpeakerErasure).toHaveBeenCalledTimes(1));
      const [, body] = vi.mocked(requestSpeakerErasure).mock.calls[0];
      expect(body.report_id).toBe("rep-1");
      expect(body.requester).toBe("ana@acme.com");
    });

    it("starts an org admin's erasure with a toast that offers no user erasure", async () => {
      signIn(["org_admin"]);
      vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: [doc("zoom://a")] })));
      vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({
        erasure_id: "e1",
        status: "in_progress",
      });
      render(<SpeakerErasure onBack={() => undefined} />);
      await userEvent.click(screen.getByRole("radio", { name: "This namespace (eng)" }));
      await preview("Ana@Acme.com\nana.r@acme.com");
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
      await userEvent.click(screen.getByRole("button", { name: "Erase" }));
      await waitFor(() => expect(toast).toHaveBeenCalled());
      // A user erasure comes after every erasure of the person's words and the person's answer.
      expect(vi.mocked(toast).mock.calls).toEqual([
        ["Erasure started; it shows below as in progress until it ends", "ok"],
      ]);
    });

    it("starts with the namespaces and the email an erasure's details reopen it with", () => {
      signIn(["org_admin"]);
      render(
        <SpeakerErasure onBack={() => undefined} start={{ namespaces: ["ops", "gone"], email: "dana@acme.com" }} />,
      );
      expect(screen.getByRole("radio", { name: "Chosen namespaces" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "ops" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "gone" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "eng" })).not.toBeChecked();
      expect(screen.getByLabelText("Email addresses")).toHaveValue("dana@acme.com");
      cleanup();
      render(<SpeakerErasure onBack={() => undefined} start={{ namespaces: ["eng"] }} />);
      expect(screen.getByRole("radio", { name: "This namespace (eng)" })).toBeChecked();
    });

    it("clears the typed word when a choice changes", async () => {
      vi.mocked(speakerPreview).mockResolvedValueOnce(titled());
      render(<SpeakerErasure onBack={() => undefined} />);
      await preview();
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      const word = screen.getByRole("textbox", { name: "Type erase to confirm." });
      await userEvent.type(word, "erase");
      expect(screen.getByRole("button", { name: "Erase" })).toBeEnabled();
      await userEvent.click(
        screen.getByRole("checkbox", {
          name: "Rewrite the titles of later meetings that name this person",
        }),
      );
      expect(screen.getByRole("textbox", { name: "Type erase to confirm." })).toHaveValue("");
      expect(screen.getByRole("button", { name: "Erase" })).toBeDisabled();
    });

    it("goes back to the preview when the person's words changed since it", async () => {
      vi.mocked(speakerPreview).mockResolvedValueOnce(titled());
      vi.mocked(requestSpeakerErasure).mockRejectedValueOnce(
        new ApiError({
          status: 409,
          code: "PRECONDITION_FAILED",
          message: "changed",
          detail: { code: "PRECONDITION_FAILED", reason: "preview_stale" },
        }),
      );
      render(<SpeakerErasure onBack={() => undefined} />);
      await preview();
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
      await userEvent.click(screen.getByRole("button", { name: "Erase" }));
      expect(
        await screen.findByText(
          "This preview can no longer be confirmed: a selected document or an added row changed, the preview holds an added row you may not read, or the preview expired or was made before an upgrade. Preview again; your choices are kept.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Continue" })).toBeInTheDocument();
    });

    // Fails when a mirror the admin leaves is still sent as included, so its copies are
    // erased, or when an included one is sent as left.
    it("sends each mirror line as included unless the admin leaves it", async () => {
      const code = "acl-0123456789abcdef0123abcd";
      vi.mocked(speakerPreview).mockResolvedValueOnce(
        answer(block({ documents: [doc("zoom://a")], mirrors: [{ code, sources: ["Team Drive"], count: null }] })),
      );
      vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e1", status: "in_progress" });
      render(<SpeakerErasure onBack={() => undefined} />);
      await preview();
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      expect(
        screen.getByText(
          "Team Drive keeps per-item copies in a mirror: this erasure erases this person's words there too, whether or not you can read the mirror.",
        ),
      ).toBeInTheDocument();
      await userEvent.click(
        screen.getByRole("checkbox", { name: `Leave the copies Team Drive keeps in mirror ${code}` }),
      );
      expect(
        screen.getByText(
          "Team Drive keeps per-item copies in a mirror: this erasure leaves them. Removing the source or erasing the namespace removes them.",
        ),
      ).toBeInTheDocument();
      await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
      await userEvent.click(screen.getByRole("button", { name: "Erase" }));
      await waitFor(() => expect(requestSpeakerErasure).toHaveBeenCalledTimes(1));
      const [, body] = vi.mocked(requestSpeakerErasure).mock.calls[0];
      expect(JSON.parse(body.scope_value).mirrors).toEqual({ [code]: "leave" });
    });

    // Fails when the refusal that waits for every server to run the release reads as a
    // busy server, drops the confirmation and its choices, or is sent again by itself.
    it("keeps the confirmation and says Loom is finishing an upgrade while a server runs the release before", async () => {
      vi.mocked(speakerPreview).mockResolvedValueOnce(titled());
      vi.mocked(requestSpeakerErasure).mockRejectedValueOnce(
        new ApiError({
          status: 503,
          code: "OVERLOADED",
          message: "not every Loom server runs this version yet; try again in a minute",
          detail: { code: "OVERLOADED", reason: "rollout_incomplete", retry_after_s: 30 },
        }),
      );
      render(<SpeakerErasure onBack={() => undefined} />);
      await preview();
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      await userEvent.click(screen.getByRole("checkbox", { name: "Keep “Interview: Ana Ruiz”" }));
      await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
      await userEvent.click(screen.getByRole("button", { name: "Erase" }));
      expect(await screen.findByText(ROLLOUT_LINE)).toBeInTheDocument();
      expect(screen.getByRole("checkbox", { name: "Keep “Interview: Ana Ruiz”" })).toBeChecked();
      expect(requestSpeakerErasure).toHaveBeenCalledTimes(1);
    });

    it("names the namespace and the setting when the namespace keeps out as many people as it allows", async () => {
      vi.mocked(speakerPreview).mockResolvedValueOnce(titled());
      vi.mocked(requestSpeakerErasure).mockRejectedValueOnce(
        new ApiError({
          status: 409,
          code: "PRECONDITION_FAILED",
          message: "eng already keeps the words of 2,000 erased people out of later syncs",
          detail: {
            code: "PRECONDITION_FAILED",
            reason: "suppressions_full",
            namespace: "eng",
            setting: "erasure_keep_out_max_entries",
          },
        }),
      );
      render(<SpeakerErasure onBack={() => undefined} />);
      await preview();
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
      await userEvent.click(screen.getByRole("button", { name: "Erase" }));
      expect(
        await screen.findByText(
          "eng already keeps out of later syncs as many erased people as erasure_keep_out_max_entries allows. " +
            "Remove entries no longer needed under Words kept out, or have a platform admin raise " +
            "erasure_keep_out_max_entries, then erase again.",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(/10,000/)).not.toBeInTheDocument();
    });
  });
});

describe("derived rows", () => {
  const LINE = "A derived record is judged against the person's words in the items it records as its sources.";

  function row(over: Partial<SpeakerDerivedRow> = {}): SpeakerDerivedRow {
    return {
      kind: "document",
      namespace: "wiki",
      key: "wiki://acme/notes",
      memory_id: "",
      basis: "quotes",
      path: "derived_from zoom://a",
      summary: "Planning notes",
      ...over,
    };
  }

  function derived(more = 0): SpeakerPreview {
    return {
      ...answer(
        block({
          documents: [doc("zoom://a")],
          derived_rows: [
            row(),
            row({ kind: "memory", key: "notes/owner", memory_id: "m-1", basis: "names", summary: "Owner: Ana Ruiz" }),
          ],
          derived_more: more,
          derived_outside_scope: 2,
        }),
      ),
      derived_line: LINE,
    };
  }

  it("lists each kind with its basis and path, the counts outside reach and the fixed line", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(derived());
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText("1 derived document built from this person's items")).toBeInTheDocument();
    expect(
      screen.getByText("Planning notes · wiki/wiki://acme/notes · Quotes · derived_from zoom://a"),
    ).toBeInTheDocument();
    expect(screen.getByText("Owner: Ana Ruiz · wiki/notes/owner · Names · derived_from zoom://a")).toBeInTheDocument();
    expect(
      screen.getByText(
        "2 derived records that quote or name this person are in namespaces this erasure does not reach: only an org admin's erasure can change them.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(LINE)).toBeInTheDocument();
  });

  it("counts the derived records in reach it does not list", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(derived(3));
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(
      await screen.findByText(
        "3 other derived records quote or name this person and are not listed: past the 500 of each kind, or where you cannot read them; an erasure judges them too.",
      ),
    ).toBeInTheDocument();
  });

  it("counts the derived records an erasure removes, the naming ones only with the option", () => {
    const quoting = confirmSummary(derived(), {
      keepTitles: [],
      includeNamingDecisions: false,
      retitleLater: false,
      leaveMirrors: [],
    });
    expect(quoting).toContain("1 derived record built from this person's items is erased with every version.");
    expect(quoting).toContain(
      "2 derived records that quote or name this person are in namespaces this erasure does not reach: only an org admin's erasure can change them.",
    );
    expect(quoting.at(-1)).toBe(LINE);
    const naming = confirmSummary(derived(), {
      keepTitles: [],
      includeNamingDecisions: true,
      retitleLater: false,
      leaveMirrors: [],
    });
    expect(naming).toContain("2 derived records built from this person's items are erased with every version.");
    // The rows it does not list are judged too, so the count is a bound.
    const more = confirmSummary(derived(3), {
      keepTitles: [],
      includeNamingDecisions: false,
      retitleLater: false,
      leaveMirrors: [],
    });
    expect(more).toContain("Up to 4 derived records built from this person's items are erased with every version.");
  });

  it("bounds the derived records an erasure removes when it leaves a mirror line", () => {
    const code = "acl-0123456789abcdef0123abcd";
    const preview = derived();
    preview.namespaces[0].mirrors = [{ code, sources: ["Team Drive"], count: null }];
    const choices = { keepTitles: [], includeNamingDecisions: false, retitleLater: false, leaveMirrors: [] };
    expect(confirmSummary(preview, choices)).toContain(
      "1 derived record built from this person's items is erased with every version.",
    );
    // A row resting on the copies behind the line left is kept, and no row names its line.
    expect(confirmSummary(preview, { ...choices, leaveMirrors: [code] })).toContain(
      "Up to 1 derived record built from this person's items is erased with every version.",
    );
  });

  const OUTSIDE = "An org-wide admin's confirmation erases these.";

  function leftOutside(): SpeakerPreview {
    return {
      ...answer(block({ documents: [doc("zoom://a")] })),
      outside_rows: [
        {
          kind: "decision",
          namespace: "ops",
          key: "ship-friday",
          agent: "extractor",
          user_id: "-",
          session_id: "-",
          basis: "quotes",
        },
        {
          kind: "memory",
          namespace: "wiki",
          key: "notes/owner",
          agent: "bot",
          user_id: "-",
          session_id: "-",
          basis: "names",
        },
        {
          kind: "memory",
          namespace: "wiki",
          key: "notes/owner",
          agent: "scribe",
          user_id: "u1",
          session_id: "s1",
          basis: "names",
        },
      ],
      outside_rows_more: 3,
      outside_line: OUTSIDE,
    };
  }

  it("lists the records earlier erasures left outside their reach and who erases them", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(leftOutside());
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(
      await screen.findByText("3 records earlier erasures left outside their reach; this erasure judges them again:"),
    ).toBeInTheDocument();
    expect(screen.getByText("decision · ops/ship-friday · agent extractor · quoted them")).toBeInTheDocument();
    // Two agents' memories of one key: each told apart by its agent, user and session.
    expect(screen.getByText("derived memory · wiki/notes/owner · agent bot · named them")).toBeInTheDocument();
    expect(
      screen.getByText("derived memory · wiki/notes/owner · agent scribe · user u1 · session s1 · named them"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "3 more records left outside the reach of earlier erasures, where you can't list them or past the 500 listed.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(OUTSIDE)).toBeInTheDocument();
  });

  it("says in the confirmation that the records left outside are judged again, with who erases them", () => {
    const lines = confirmSummary(leftOutside(), {
      keepTitles: [],
      includeNamingDecisions: false,
      retitleLater: false,
      leaveMirrors: [],
    });
    expect(lines).toContain(
      "3 records earlier erasures left outside their reach are judged again, and erased while they quote this person.",
    );
    expect(lines.at(-1)).toBe(OUTSIDE);
    const naming = confirmSummary(leftOutside(), {
      keepTitles: [],
      includeNamingDecisions: true,
      retitleLater: false,
      leaveMirrors: [],
    });
    expect(naming).toContain(
      "3 records earlier erasures left outside their reach are judged again, and erased while they quote or name this person.",
    );
    const none = confirmSummary(
      { ...answer(block({ documents: [doc("zoom://a")] })), outside_line: OUTSIDE },
      { keepTitles: [], includeNamingDecisions: false, retitleLater: false, leaveMirrors: [] },
    );
    expect(none).not.toContain(OUTSIDE);
    // Only counted, none listed: the line still says who erases them.
    const counted = confirmSummary(
      { ...answer(block({ documents: [doc("zoom://a")] })), outside_rows_more: 2, outside_line: OUTSIDE },
      { keepTitles: [], includeNamingDecisions: false, retitleLater: false, leaveMirrors: [] },
    );
    expect(counted.at(-1)).toBe(OUTSIDE);
  });

  it("says what the confirmation does with the records outside the caller's reach, by what it reaches", () => {
    const summary = (over: Partial<SpeakerPreview>) =>
      confirmSummary(
        {
          ...answer(block({ documents: [doc("zoom://a")], decisions_outside_scope: 2, derived_outside_scope: 1 })),
          ...over,
        },
        { keepTitles: [], includeNamingDecisions: false, retitleLater: false, leaveMirrors: [] },
      );
    const org = summary({ decisions_reach: "org", outside_line: OUTSIDE });
    expect(org).toContain(
      "2 decisions that quote or name this person are in namespaces you don't administer: as an org-wide admin, this erasure reaches them too.",
    );
    expect(org).toContain(
      "1 derived record that quotes or names this person is where you can't list it: as an org-wide admin, this erasure reaches it too.",
    );
    const scoped = summary({ decisions_reach: "scope", outside_line: OUTSIDE });
    expect(scoped).toContain(
      "2 decisions that quote or name this person are in namespaces you don't administer: this erasure leaves them and records each it would erase for a later preview.",
    );
    expect(scoped).toContain(
      "1 derived record that quotes or names this person is where you can't list it: this erasure reaches any in its own namespaces and leaves the rest, recording each it would erase for a later preview.",
    );
    // A server a release behind records no copy left outside: no line promises a later preview.
    const older = summary({});
    expect(older).toContain(
      "2 decisions that quote or name this person are in namespaces you don't administer: only an org admin's erasure can change them.",
    );
    expect(older.join(" ")).not.toContain("later preview");
  });

  it("tells an org-wide admin that its erasure reaches a decision in a namespace it can't read", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce({
      ...answer(block({ documents: [doc("zoom://a")], decisions_outside_scope: 1 })),
      decisions_reach: "org",
      outside_line: OUTSIDE,
    });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(
      await screen.findByText(
        "1 decision that quotes or names this person is in namespaces you don't administer: as an org-wide admin, this erasure reaches it too.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/later preview/)).not.toBeInTheDocument();
  });

  it("counts the decisions a preview does not list, in the decisions section and the confirmation", async () => {
    const more =
      "2 other decisions quote or name this person and are not listed: past the 500 of each list, or where you cannot read them; an erasure judges them as it does the listed ones.";
    const choices = { keepTitles: [], includeNamingDecisions: false, retitleLater: false, leaveMirrors: [] };
    const counted = answer(block({ documents: [doc("zoom://a")], decisions_more: 2 }));
    expect(confirmSummary(counted, choices)).toContain(more);
    expect(confirmSummary(answer(block({ documents: [doc("zoom://a")], decisions_more: 1 })), choices)).toContain(
      "1 other decision quotes or names this person and is not listed: past the 500 of each list, or where you cannot read it; an erasure judges it as it does the listed ones.",
    );
    // The count is the block's only decision figure: its section still renders.
    vi.mocked(speakerPreview).mockResolvedValueOnce(counted);
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText(more)).toBeInTheDocument();
  });

  it("prints no line on unlisted decisions for an answer without the count", async () => {
    // An answer without the field, as a server a release behind gives it.
    const plain = answer(block({ documents: [doc("zoom://a")], decisions_outside_scope: 1 }));
    const unlisted = /this person and (is|are) not listed: past the 500 of each list/;
    const choices = { keepTitles: [], includeNamingDecisions: false, retitleLater: false, leaveMirrors: [] };
    expect(confirmSummary(plain, choices).join(" ")).not.toMatch(unlisted);
    vi.mocked(speakerPreview).mockResolvedValueOnce(plain);
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText(/1 decision that quotes or names this person is in namespaces/)).toBeInTheDocument();
    expect(screen.queryByText(unlisted)).not.toBeInTheDocument();
  });

  it("offers the naming option for derived records as for decisions", () => {
    expect(namingLabel(2, 0)).toBe("Also delete the 2 decisions that name this person without quoting them");
    expect(namingLabel(0, 1)).toBe("Also delete the 1 derived record that names this person without quoting them");
    expect(namingLabel(1, 3)).toBe(
      "Also delete the 1 decision and 3 derived records that name this person without quoting them",
    );
  });
});

describe("rows found by search", () => {
  const FORMS = ["ana@acme.com", "Ana Ruiz"];
  const NOT_SEARCHED = "this namespace is not searched by this preview: the person's other items there are not erased";
  const FOLLOW_UP = "Follow up from this erasure's Preview again within 89 days of its request.";
  const NO_LINE_LEFT = "no line that matched is still in its current text";
  const UNCHECKED = "erasure: added_rows_unchecked (a grant could not be read)";
  const FILE = `${JSON.stringify({ lines: [{ namespace: "wiki", source_uri: "notes/a.md", line: 3 }] })}\n${JSON.stringify(
    { entries: [{ memory_id: "m-1" }] },
  )}\n`;

  function added(over: Partial<SpeakerAddedRow> = {}): SpeakerAddedRow {
    return {
      namespace: "wiki",
      key: "notes/a.md",
      kind: "document",
      label: "erased_whole",
      words: "erased whole, every author's text",
      erases: true,
      synced: false,
      held: false,
      repo_file: false,
      not_searched: true,
      lines: [{ line: 3, text: "Ask ana@acme.com about it", kind: "identifier" }],
      lines_gone: 0,
      gone_line: "",
      value_withheld: false,
      ...over,
    };
  }

  function searchable(): SpeakerPreview {
    return {
      ...answer(block({ documents: [doc("zoom://a")] })),
      search_forms: FORMS,
      not_searched_line: NOT_SEARCHED,
      follow_up_line: FOLLOW_UP,
    };
  }

  function continuedWith(rows: SpeakerAddedRow[], over: Partial<SpeakerPreview> = {}): SpeakerPreview {
    return {
      ...answer(),
      continued: true,
      preview_sha256: "e".repeat(64),
      added_rows: rows,
      added_rows_total: rows.length,
      added_next: null,
      added_unrecorded: [],
      not_searched_line: NOT_SEARCHED,
      follow_up_line: FOLLOW_UP,
      ...over,
    };
  }

  async function upload(text: string) {
    await userEvent.upload(screen.getByLabelText("Search file"), new File([text], "rows.json"));
  }

  // Fails when Copy search commands copies other bytes than the CLI prints, or says nothing.
  it("copies the search commands and says so", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    vi.mocked(speakerPreview).mockResolvedValueOnce(searchable());
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await act(async () => {
      fireEvent.click(await screen.findByRole("button", { name: "Copy search commands" }));
    });
    expect(writeText).toHaveBeenCalledWith(searchCommands(FORMS));
    expect(toast).toHaveBeenCalledWith(COPIED, "ok");
    expect(screen.queryByLabelText("Search commands")).toBeNull();
  });

  // Fails when a refused clipboard leaves the requester with no way to copy the script.
  it("shows the script selected where the clipboard is refused", async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockRejectedValue(new Error("denied")) } });
    vi.mocked(speakerPreview).mockResolvedValueOnce(searchable());
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await act(async () => {
      fireEvent.click(await screen.findByRole("button", { name: "Copy search commands" }));
    });
    const area = (await screen.findByLabelText("Search commands")) as HTMLTextAreaElement;
    expect(area.value).toBe(searchCommands(FORMS));
    expect(area.readOnly).toBe(true);
    await waitFor(() => expect(area.selectionEnd - area.selectionStart).toBe(area.value.length));
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when the upload sends anything but the file's pages to the preview's record, or
  // the erasure request misses the new hash or a row left out.
  it("adds the file's rows to the preview and leaves out a row on request", async () => {
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(
        continuedWith(
          [
            added(),
            added({
              key: "m-1",
              kind: "memory",
              label: "head_kept",
              not_searched: false,
              lines: [],
              lines_gone: 2,
              gone_line: NO_LINE_LEFT,
            }),
          ],
          {
            added_unrecorded: [
              { namespace: "", key: "m-9", reason: "missing", words: "not found, or not readable by you" },
            ],
          },
        ),
      );
    vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e-1", status: "in_progress" });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    expect(vi.mocked(speakerPreview).mock.calls[1][1]).toEqual({
      namespaces: ["eng"],
      identifiers: { emails: ["ana@acme.com"], slack_user_ids: [], speaker_names: [] },
      preview_id: "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20",
      added_rows: [{ namespace: "wiki", documents: ["notes/a.md"] }, { memories: ["m-1"] }],
    });
    expect(await screen.findByText("2 rows added from the search")).toBeInTheDocument();
    expect(screen.getByText("line 3: Ask ana@acme.com about it")).toBeInTheDocument();
    expect(screen.getByText(NOT_SEARCHED)).toBeInTheDocument();
    expect(screen.getByText(FOLLOW_UP)).toBeInTheDocument();
    expect(screen.getByText(NO_LINE_LEFT)).toBeInTheDocument();
    expect(screen.getByText(/not found, or not readable by you/)).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Leave wiki/notes/a.md: erased whole, every author's text" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(
      screen.getByText("2 rows added from the identifier search are changed as each label says, less 1 row left out."),
    ).toBeInTheDocument();
    await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
    await userEvent.click(screen.getByRole("button", { name: "Erase" }));
    const [, body] = vi.mocked(requestSpeakerErasure).mock.calls[0];
    expect(body.preview_sha256).toBe("e".repeat(64));
    expect(JSON.parse(body.scope_value).added_left_out).toEqual(["wiki/notes/a.md"]);
  });

  // Fails when a file that is no search's answer is sent, or a refusal hides its request id.
  it("says why a file or a call was refused, with the request id", async () => {
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockRejectedValueOnce(
        new ApiError({ status: 422, code: "VALIDATION_ERROR", message: "bad page", requestId: "req-42" }),
      );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(" ");
    expect(await screen.findByRole("alert")).toHaveTextContent(NO_ANSWERS);
    expect(speakerPreview).toHaveBeenCalledTimes(1);
    await upload(FILE);
    expect(await screen.findByRole("alert")).toHaveTextContent("req-42");
  });

  // Fails when an older server's fresh preview replaces the answer as if it took the rows.
  it("refuses to take an older server's fresh preview as added rows", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(searchable()).mockResolvedValueOnce(searchable());
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    expect(await screen.findByRole("alert")).toHaveTextContent(NOT_ADDED_YET);
  });

  // Fails when an older server, which previews afresh without the rows Preview again
  // sends, is taken as one that carried them.
  it("refuses an older server's preview that ignored the added rows", async () => {
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(continuedWith([added()]))
      .mockResolvedValueOnce(continuedWith([added()]))
      .mockResolvedValueOnce({ ...searchable(), ignored_args: ["added_rows"] });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    await screen.findByText("1 row added from the search");
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(NOT_ADDED_YET);
  });

  // Fails when a repository's kept head lists a line without how it writes the person,
  // or another row's line says it.
  it("says how a kept head's line writes the person", async () => {
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(
        continuedWith([
          added({
            key: "repo-doc:r1:README.md",
            label: "head_kept",
            repo_file: true,
            lines: [{ line: 7, text: "Maintainer: Ana Ruiz", kind: "display_name" }],
          }),
          added(),
        ]),
      );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    expect(await screen.findByText("line 7 (display name): Maintainer: Ana Ruiz")).toBeInTheDocument();
    expect(screen.getByText("line 3: Ask ana@acme.com about it")).toBeInTheDocument();
  });

  // Fails when Show more lists the first page again, drops the rows already listed, or
  // takes the hash a page past the first does not answer.
  it("lists the next page of added rows from added_next", async () => {
    const next = {
      op: "erasure.speaker_preview",
      arguments: { namespaces: ["eng"], identifiers: { emails: ["ana@acme.com"] }, added_cursor: "c-2" },
    } as unknown as SpeakerPreview["added_next"];
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(continuedWith([added()], { added_rows_total: 2, added_next: next }))
      .mockResolvedValueOnce(
        continuedWith([added({ key: "notes/b.md" })], { added_rows_total: 2, preview_sha256: "" }),
      );
    vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e-1", status: "in_progress" });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    await userEvent.click(await screen.findByRole("button", { name: "Show more" }));
    expect(vi.mocked(speakerPreview).mock.calls[2][1]).toEqual(next?.arguments);
    expect(await screen.findByRole("checkbox", { name: /Leave wiki\/notes\/b.md/ })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /Leave wiki\/notes\/a.md/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
    await userEvent.click(screen.getByRole("button", { name: "Erase" }));
    expect(vi.mocked(requestSpeakerErasure).mock.calls[0][1].preview_sha256).toBe("e".repeat(64));
  });

  // Fails when Show more stops at a page that lists none of its rows to this caller, so a
  // click adds nothing visible.
  it("reads on past a page of added rows that lists none", async () => {
    const nextAt = (cursor: string) =>
      ({
        op: "erasure.speaker_preview",
        arguments: { namespaces: ["eng"], identifiers: { emails: ["ana@acme.com"] }, added_cursor: cursor },
      }) as unknown as SpeakerPreview["added_next"];
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(continuedWith([added()], { added_rows_total: 3, added_next: nextAt("c-2") }))
      .mockResolvedValueOnce(continuedWith([], { added_rows_total: 3, added_next: nextAt("c-3"), preview_sha256: "" }))
      .mockResolvedValueOnce(
        continuedWith([added({ key: "notes/c.md" })], { added_rows_total: 3, preview_sha256: "" }),
      );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    await userEvent.click(await screen.findByRole("button", { name: "Show more" }));
    expect(await screen.findByRole("checkbox", { name: /Leave wiki\/notes\/c.md/ })).toBeInTheDocument();
    expect(vi.mocked(speakerPreview).mock.calls.map((c) => c[1].added_cursor)).toEqual([
      undefined,
      undefined,
      "c-2",
      "c-3",
    ]);
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  });

  // Fails when a note of a call that adds or lists rows, such as a grant that could not be
  // read, is dropped before the requester sees it.
  it("shows the notes of every call that adds or lists rows", async () => {
    const next = {
      op: "erasure.speaker_preview",
      arguments: { namespaces: ["eng"], identifiers: { emails: ["ana@acme.com"] }, added_cursor: "c-2" },
    } as unknown as SpeakerPreview["added_next"];
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(continuedWith([added()], { added_rows_total: 2, added_next: next, degraded: [UNCHECKED] }))
      .mockResolvedValueOnce(
        continuedWith([added({ key: "notes/b.md" })], {
          added_rows_total: 2,
          preview_sha256: "",
          degraded: [UNCHECKED, "knowledge: copies_unverified"],
        }),
      );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    expect(await screen.findByText(UNCHECKED)).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: "Show more" }));
    expect(await screen.findByText("knowledge: copies_unverified")).toBeInTheDocument();
    expect(screen.getAllByText(UNCHECKED)).toHaveLength(1);
  });

  // Fails when Preview again carries only the rows on screen: the record is listed again
  // from its first page, so a row an earlier listing left out behind a grant it could not
  // read is carried once the grant reads.
  it("carries the added rows into Preview again, the record listed again", async () => {
    const memory = added({ key: "m-1", kind: "memory", namespace: "eng" });
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(continuedWith([added()], { added_rows_total: 2, degraded: [UNCHECKED] }))
      .mockResolvedValueOnce(continuedWith([added(), memory]))
      .mockResolvedValueOnce(searchable());
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    await screen.findByText("2 rows added from the search");
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    await waitFor(() => expect(speakerPreview).toHaveBeenCalledTimes(4));
    expect(vi.mocked(speakerPreview).mock.calls[2][1]).toEqual({
      namespaces: ["eng"],
      identifiers: { emails: ["ana@acme.com"], slack_user_ids: [], speaker_names: [] },
      preview_id: "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20",
    });
    expect(vi.mocked(speakerPreview).mock.calls[3][1].added_rows).toEqual([
      { namespace: "wiki", documents: ["notes/a.md"] },
      { namespace: "eng", memories: ["m-1"] },
    ]);
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    await screen.findByRole("button", { name: "Continue" });
    expect(screen.queryByText(UNCHECKED)).toBeNull();
  });

  // Fails when Preview again drops the note of rows a grant it could not read keeps out of
  // the list: the new record holds none of them, and nothing would say so.
  it("keeps the note of rows an unread grant left out through Preview again", async () => {
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(continuedWith([added()], { added_rows_total: 2, degraded: [UNCHECKED] }))
      .mockResolvedValueOnce(continuedWith([added()], { added_rows_total: 2, degraded: [UNCHECKED] }))
      .mockResolvedValueOnce(searchable());
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    expect(await screen.findByText(UNCHECKED)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    await waitFor(() => expect(speakerPreview).toHaveBeenCalledTimes(4));
    expect(vi.mocked(speakerPreview).mock.calls[3][1].added_rows).toEqual([
      { namespace: "wiki", documents: ["notes/a.md"] },
    ]);
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText(UNCHECKED)).toBeInTheDocument();
  });

  // Fails when a completed erasure's Preview again sends no from_erasure, or an older
  // server that ignored it lets the requester confirm an erasure that lost its leave-outs.
  it("carries a completed erasure's rows, and stops where the server cannot", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce({ ...searchable(), ignored_args: ["from_erasure"] });
    render(<SpeakerErasure onBack={() => undefined} start={{ namespaces: ["eng"], fromErasure: "e-0" }} />);
    await preview();
    expect(vi.mocked(speakerPreview).mock.calls[0][1].from_erasure).toBe("e-0");
    expect(await screen.findByText(UNCARRIED)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
  });

  // Fails when the leave-outs a completed erasure carried are not in its new request.
  it("keeps the leave-outs a completed erasure carried", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce({
      ...searchable(),
      added_rows: [added()],
      added_rows_total: 1,
      added_left_out: ["wiki/notes/a.md"],
    });
    vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e-2", status: "in_progress" });
    render(<SpeakerErasure onBack={() => undefined} start={{ namespaces: ["eng"], fromErasure: "e-0" }} />);
    await preview();
    expect(await screen.findByRole("checkbox", { name: /Leave wiki\/notes\/a.md/ })).toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
    await userEvent.click(screen.getByRole("button", { name: "Erase" }));
    const [, body] = vi.mocked(requestSpeakerErasure).mock.calls[0];
    expect(JSON.parse(body.scope_value).added_left_out).toEqual(["wiki/notes/a.md"]);
  });

  // Fails when a covered row offers a leave-out, when one carried onto a listed covered
  // row is counted, or when one of a row not listed yet is not.
  it("offers no leave-out on a covered row and counts every other one", async () => {
    const covered = added({
      key: "notes/b.md",
      label: "covered_by_selection",
      erases: false,
      not_searched: false,
    });
    vi.mocked(speakerPreview).mockResolvedValueOnce({
      ...searchable(),
      added_rows: [added(), { ...covered, words: "covered by this preview's selection" }],
      added_rows_total: 3,
      added_left_out: ["wiki/notes/a.md", "wiki/notes/b.md", "wiki/notes/c.md"],
    });
    render(<SpeakerErasure onBack={() => undefined} start={{ namespaces: ["eng"], fromErasure: "e-0" }} />);
    await preview();
    expect(await screen.findByRole("checkbox", { name: /Leave wiki\/notes\/a.md/ })).toBeChecked();
    expect(screen.queryByRole("checkbox", { name: /Leave wiki\/notes\/b.md/ })).toBeNull();
    expect(screen.getByText("wiki/notes/b.md: covered by this preview's selection")).toBeInTheDocument();
    expect(screen.getByText(COVERED_LINE)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(
      screen.getByText("3 rows added from the identifier search are changed as each label says, less 2 rows left out."),
    ).toBeInTheDocument();
  });

  // Fails when a leave-out of an earlier record reaches the request of a preview of other
  // namespaces, whose record holds no such row: the server refuses it as a mismatch, and
  // the requester could not untick a row the new answer does not list.
  it("drops the leave-outs of the earlier record when it previews other namespaces", async () => {
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce({ ...searchable(), unchecked_namespaces: ["sales"] })
      .mockResolvedValueOnce(continuedWith([added()]))
      .mockResolvedValueOnce({ ...searchable(), preview_id: "1c7e6b5f-3e2d-4a8b-9f4c-6d9e8b7a2f31" });
    vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e-3", status: "in_progress" });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    await userEvent.click(await screen.findByRole("checkbox", { name: /Leave wiki\/notes\/a.md/ }));
    await userEvent.click(screen.getByRole("button", { name: "Preview those namespaces" }));
    await waitFor(() => expect(speakerPreview).toHaveBeenCalledTimes(3));
    expect(vi.mocked(speakerPreview).mock.calls[2][1].namespaces).toEqual(["sales"]);
    await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
    await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
    await userEvent.click(screen.getByRole("button", { name: "Erase" }));
    const [, body] = vi.mocked(requestSpeakerErasure).mock.calls[0];
    expect(JSON.parse(body.scope_value).added_left_out).toBeUndefined();
  });

  // Fails when Preview again keeps the leave-out of a row it could not carry into the new
  // record, such as one whose grant could not be read: the request would name a row its
  // record lacks.
  it("keeps through Preview again only the leave-outs of rows carried into the new record", async () => {
    const memory = added({ key: "m-1", kind: "memory", namespace: "eng" });
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(continuedWith([added(), memory]))
      .mockResolvedValueOnce(continuedWith([memory], { added_rows_total: 2, degraded: [UNCHECKED] }))
      .mockResolvedValueOnce({ ...searchable(), added_rows: [memory], added_rows_total: 1 });
    vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e-4", status: "in_progress" });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    await userEvent.click(await screen.findByRole("checkbox", { name: /Leave wiki\/notes\/a.md/ }));
    await userEvent.click(screen.getByRole("checkbox", { name: /Leave eng\/m-1/ }));
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    await waitFor(() => expect(speakerPreview).toHaveBeenCalledTimes(4));
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("checkbox", { name: /Leave eng\/m-1/ })).toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
    await userEvent.click(screen.getByRole("button", { name: "Erase" }));
    const [, body] = vi.mocked(requestSpeakerErasure).mock.calls[0];
    expect(JSON.parse(body.scope_value).added_left_out).toEqual(["eng/m-1"]);
  });

  // Fails when a completed erasure's rows past the first call are not carried before the
  // answer is shown, or the request takes the first call's hash or leave-outs, which cover
  // only the rows it carried.
  it("carries the rest of a completed erasure's rows from carried_next", async () => {
    const next = (cursor: string) =>
      ({
        op: "erasure.speaker_preview",
        arguments: {
          namespaces: ["eng"],
          identifiers: { emails: ["ana@acme.com"] },
          preview_id: "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20",
          carried_cursor: cursor,
        },
      }) as unknown as SpeakerPreview["carried_next"];
    const memory = added({ key: "m-1", kind: "memory", namespace: "eng" });
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce({
        ...searchable(),
        added_rows: [added()],
        added_rows_total: 1,
        added_left_out: [],
        carried_next: next("k-1"),
      })
      .mockResolvedValueOnce(continuedWith([added()], { added_rows_total: 2, carried_next: next("k-2") }))
      .mockResolvedValueOnce(
        continuedWith([added(), memory], { preview_sha256: "d".repeat(64), added_left_out: ["eng/m-1"] }),
      );
    vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e-5", status: "in_progress" });
    render(<SpeakerErasure onBack={() => undefined} start={{ namespaces: ["eng"], fromErasure: "e-0" }} />);
    await preview();
    expect(await screen.findByRole("checkbox", { name: /Leave eng\/m-1/ })).toBeChecked();
    expect(vi.mocked(speakerPreview).mock.calls[1][1]).toEqual(next("k-1")?.arguments);
    expect(vi.mocked(speakerPreview).mock.calls[2][1]).toEqual(next("k-2")?.arguments);
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
    await userEvent.click(screen.getByRole("button", { name: "Erase" }));
    const [, body] = vi.mocked(requestSpeakerErasure).mock.calls[0];
    expect(body.preview_sha256).toBe("d".repeat(64));
    expect(JSON.parse(body.scope_value).added_left_out).toEqual(["eng/m-1"]);
  });

  it("has no axe violations with rows listed", async () => {
    vi.mocked(speakerPreview)
      .mockResolvedValueOnce(searchable())
      .mockResolvedValueOnce(continuedWith([added()]));
    const { container } = render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await screen.findByRole("button", { name: "Add rows found by search" });
    await upload(FILE);
    await screen.findByText("1 row added from the search");
    expect(await axeViolations(container)).toEqual([]);
  });
});
