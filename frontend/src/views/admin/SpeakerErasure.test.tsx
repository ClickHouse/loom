import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../../api";
import type { SpeakerPreview, SpeakerPreviewDocument, SpeakerPreviewNamespace } from "../../api/speakerErasure";
import { useStore } from "../../lib/state";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import {
  GROUP_PAGE,
  SpeakerErasure,
  confirmSummary,
  earlierOf,
  foundLine,
  groupsOf,
  listed,
  narrowedSelection,
  selectionOf,
} from "./SpeakerErasure";

vi.mock("../../api/speakerErasure", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/speakerErasure")>();
  return { ...actual, speakerPreview: vi.fn(), requestSpeakerErasure: vi.fn() };
});
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toast: vi.fn() }));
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
  };
}

function signIn(roles: string[]) {
  const whoami: WhoAmI = { authenticated: true, subject: "alice", org: "dev", roles };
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
          doc("zoom://whole", { matched_names: ["Ana Ruiz", "Ana"], selected_names: ["Ana Ruiz", "Ana"] }),
          doc("zoom://narrow", { matched_names: ["Ana Ruiz", "Ana"], selected_names: ["Ana Ruiz", "Ana"] }),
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
      block({ namespace: "ops", documents: [doc("slack://t", { item_type: "slack_thread", turns: 2 })] }),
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
    expect(screen.getByText("No match by these identifiers in the documents Loom could check.")).toBeInTheDocument();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ namespace: "sales" })));
    await userEvent.click(screen.getByRole("button", { name: "Preview those namespaces" }));
    await waitFor(() => expect(vi.mocked(speakerPreview).mock.calls[1][1].namespaces).toEqual(["sales", "support"]));
  });

  // Fails when Preview those namespaces previews the first 500 and drops the rest.
  it("keeps the namespaces past the next 500 unchecked until a later preview reaches them", async () => {
    const left = Array.from({ length: 1200 }, (_, i) => `ns-${String(i + 1).padStart(4, "0")}`);
    vi.mocked(speakerPreview).mockResolvedValueOnce({ ...answer(block()), unchecked_namespaces: left });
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
      doc("zoom://a", { match_basis: "name_only", matched_names: ["Ana R."], selected_names: selected });
    vi.mocked(speakerPreview).mockResolvedValueOnce({ ...answer(block()), unchecked_namespaces: left });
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

  it("groups documents by source with name-only groups open, and a choice marks the preview changed", async () => {
    const docs = [
      doc("zoom://n", { match_basis: "name_only", matched_names: ["Ana R."], selected_names: ["Ana R."] }),
      doc("zoom://e", { title: "Board prep", source_name: "Board", on_hold: true, hold_ids: ["H-7"], deleted: true }),
    ];
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: docs })));
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    const nameOnly = await screen.findByRole("button", { name: "eng · Weekly · 1 document · 3 turns" });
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
            doc("zoom://b", { matched_names: ["Ana Ruiz", "Ana"], selected_names: ["Ana Ruiz", "Ana"] }),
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

  it("names the namespace of each warning and suggestion when several were previewed", async () => {
    signIn(["org_admin"]);
    const hint = {
      source_name: "Weekly",
      documents: 3,
      reason: "no_participant_emails" as const,
      hint: "Weekly (Zoom): 3.",
    };
    const suggestion = { label: "Ana R.", sources: [{ name: "Weekly", items: 2 }], sample_turn: "" };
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

  it("lists every change and Slack match under its namespace, repeated lines included", async () => {
    signIn(["org_admin"]);
    const errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const resolved = [
      { email: "ana@acme.com", workspace: "T1", member_ids: ["U1"] },
      { email: "ana@acme.com", workspace: "T2", member_ids: ["U2"] },
    ];
    const line = "Weekly planning changed since the preview";
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(block({ resolved, changes: [line, line] }), block({ namespace: "ops", changes: [line] })),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.click(screen.getByRole("radio", { name: "All namespaces" }));
    await preview();
    expect(await screen.findAllByText(`eng: ${line}`)).toHaveLength(2);
    expect(screen.getByText(`ops: ${line}`)).toBeInTheDocument();
    expect(screen.getByText("eng: ana@acme.com is U1 in the Slack workspace T1.")).toBeInTheDocument();
    expect(screen.getByText("eng: ana@acme.com is U2 in the Slack workspace T2.")).toBeInTheDocument();
    expect(errors.mock.calls.flat().join(" ")).not.toMatch(/same key/);
    errors.mockRestore();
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
          decisions_quoting: Array.from({ length: 9 }, (_, i) => ({
            memory_id: `m${i}`,
            namespace: "eng",
            memory_key: `k${i}`,
            outcome: "",
            frozen: i < 2,
            frozen_by: i < 2 ? "pinned" : "",
            source_uri: "",
          })),
          decisions_naming: [{ memory_id: "n1", namespace: "eng", outcome: "" }],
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
        "1 decision names this person without quoting them; an erasure keeps them unless asked to delete them too.",
      ),
    ).toBeInTheDocument();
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
          unchecked: [{ source_name: "Weekly", documents: 3, reason: "no_participant_emails", hint: "Weekly: 3." }],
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
            doc("zoom://n", { match_basis: "name_only", matched_names: ["Ana R."], selected_names: ["Ana R."] }),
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
      const lines = confirmSummary(titled(), { keepTitles: [], includeNamingDecisions: false, retitleLater: true });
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
        "2 decisions that quote this person are in namespaces you don't administer and stay; an org admin's erasure deletes them.",
      );
      const kept = confirmSummary(titled(), {
        keepTitles: ["eng/zoom://a"],
        includeNamingDecisions: false,
        retitleLater: true,
      });
      expect(kept[0]).toContain("0 titles are rewritten");
      expect(kept).toContain("1 title that names them is kept, and the erasure record lists it.");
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
      vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e1", status: "in_progress" });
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

    // Fails when an erasure started from a removal request does not name the request, or
    // names the admin as its requester in place of the person who asked.
    it("names the removal request it answers and its requester", async () => {
      vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: [doc("zoom://a")] })));
      vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e1", status: "in_progress" });
      const start = { namespaces: ["eng"], email: "ana@acme.com", requester: "ana@acme.com", reportId: "rep-1" };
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

    it("offers an org admin the erase of the first email's user with the started toast", async () => {
      signIn(["org_admin"]);
      const onAlsoUser = vi.fn();
      vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: [doc("zoom://a")] })));
      vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e1", status: "in_progress" });
      render(<SpeakerErasure onBack={() => undefined} onAlsoUser={onAlsoUser} />);
      await userEvent.click(screen.getByRole("radio", { name: "This namespace (eng)" }));
      await preview("Ana@Acme.com\nana.r@acme.com");
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
      await userEvent.click(screen.getByRole("button", { name: "Erase" }));
      await waitFor(() => expect(toast).toHaveBeenCalled());
      const [text, kind, opts] = vi.mocked(toast).mock.calls[0];
      expect([text, kind]).toEqual(["Erasure started; it shows below as in progress until it ends", "ok"]);
      expect(opts?.action?.label).toBe("Also erase what is filed under this email…");
      opts?.action?.run();
      expect(onAlsoUser).toHaveBeenCalledWith("Ana@Acme.com");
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
        screen.getByRole("checkbox", { name: "Rewrite the titles of later meetings that name this person" }),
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
          "This person's words in a selected document changed since the preview, or Loom no longer holds the preview. Preview again; your choices are kept.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Continue" })).toBeInTheDocument();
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
