import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import { ApiError } from "../lib/errors";
import { ROLLOUT_LINE } from "../lib/errorWords";
import type { ProfilePreview, SourceProfile } from "../lib/sourceProfile";
import { axeViolations } from "../test/axe";
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import {
  PROFILE_PREVIEWING,
  PROFILE_UNREAD,
  PROFILE_UNSERVED,
  type ProfileDetail,
  SourceProfileSection,
} from "./SourceProfileSection";

vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post: vi.fn() }));

const FIXED = { id: "fixed_by", field: "fixed_by", relation: "fixed_by", to: "address", template: "{value}" };
const STORED: SourceProfile = { link_edges: true, person_edges: false, links: [FIXED], trust: [] };
const PREVIEW: ProfilePreview = {
  sampled: 200,
  items: [
    {
      source_uri: "tracker://acme/ENG-1",
      title: "Crash on save",
      added: [
        {
          relation: "fixed_by",
          from: "tracker://acme/ENG-1",
          to: "tracker://acme/ENG-2",
          basis: "declared",
          authority: "lead",
          asserter: "field:fixed_by",
        },
      ],
      changed: [
        {
          relation: "fixes",
          from: "tracker://acme/ENG-3",
          to: "tracker://acme/ENG-1",
          basis: "declared",
          authority: "strong",
          authority_rule: "own",
          asserter: "field:fixes",
        },
      ],
      removed: [],
      unchanged: 3,
    },
  ],
  totals: { added: 1, changed: 1, items_changed: 1 },
  rules: { links: { added: ["parent"], removed: ["old"], changed: ["fixed_by"] } },
  truncated: false,
};

type Answer = Record<string, unknown> | Error | Promise<Record<string, unknown>>;
type Call = { path: string; body: Record<string, unknown> };

/** Each call's path and body; inspect answers `profile`, an update the next of `updates`. */
function server(profile: SourceProfile | undefined, ...updates: Answer[]) {
  const calls: Call[] = [];
  vi.mocked(post).mockImplementation(async (path: string, body: unknown) => {
    calls.push({ path, body: body as Record<string, unknown> });
    if (path === "/v1/knowledge.source.inspect") return { name: "tickets", ...(profile ? { profile } : {}) };
    const next = updates.shift();
    if (next instanceof Error) throw next;
    return next ?? { name: "tickets" };
  });
  return calls;
}

const updates = (calls: Call[]) => calls.filter((c) => c.path === "/v1/knowledge.source.update").map((c) => c.body);
const inspects = (calls: Call[]) => calls.filter((c) => c.path === "/v1/knowledge.source.inspect");

/** The section as the dialog mounts it, over the dialog's inspect answer. */
const section = (detail: ProfileDetail) => <SourceProfileSection org="acme" namespace="eng" detail={detail} />;

const open = async (profile: SourceProfile = STORED) => {
  const view = render(section({ name: "tickets", profile }));
  await screen.findByRole("heading", { name: "Link profile" });
  return view;
};

const dryRun = () => screen.getByRole("button", { name: "Dry run" });
const apply = () => screen.getByRole("button", { name: "Apply" });
const personEdges = () => screen.getByRole("switch", { name: "Write person edges" });

const refusal = (status: number, code: string, message: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status, code, message, requestId: "req-7", detail: { code, message, ...detail } });

// Braced: a function the hook returns is run as its teardown.
beforeEach(() => {
  vi.mocked(post).mockReset();
});
afterEach(() => cleanup());

describe("SourceProfileSection", () => {
  it("enables Dry run once a key differs and Apply only after a successful dry run of that body", async () => {
    let finish: (v: Record<string, unknown>) => void = () => {};
    const pending = new Promise<Record<string, unknown>>((resolve) => (finish = resolve));
    const calls = server(STORED, pending, refusal(422, "VALIDATION_FAILED", "bad"), {
      name: "tickets",
      preview: PREVIEW,
    });
    await open();
    expect(dryRun()).toBeDisabled();
    expect(apply()).toBeDisabled();
    await userEvent.click(personEdges());
    expect(dryRun()).toBeEnabled();
    expect(apply()).toBeDisabled();
    await userEvent.click(dryRun());
    expect(screen.getByText(PROFILE_PREVIEWING)).toBeInTheDocument();
    expect(dryRun()).toBeDisabled();
    expect(apply()).toBeDisabled();
    finish({ name: "tickets", preview: PREVIEW });
    await waitFor(() => expect(apply()).toBeEnabled());
    // An edit asks for a new dry run, and a refused one leaves Apply off.
    await userEvent.click(personEdges());
    await userEvent.click(personEdges());
    expect(apply()).toBeDisabled();
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent("bad");
    expect(apply()).toBeDisabled();
    await userEvent.click(dryRun());
    await waitFor(() => expect(apply()).toBeEnabled());
    expect(updates(calls)).toEqual(
      Array(3).fill({ org: "acme", namespace: "eng", name: "tickets", profile: { person_edges: true }, dry_run: true }),
    );
  });

  it("sends only the list a field rule edit changed, then applies it and reads the profile again", async () => {
    const answer = { profile_version: 2, digest: "links=0123456789abcdef", changed: true };
    const edited = { ...FIXED, relation: "references" };
    const calls = server(
      { ...STORED, links: [edited] },
      { name: "tickets", preview: PREVIEW },
      { name: "tickets", profile: answer },
    );
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Actions for fixed_by" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Rule JSON" }), { target: { value: JSON.stringify(edited) } });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await userEvent.click(dryRun());
    expect(await screen.findByText("Previewed 200 items")).toBeInTheDocument();
    await userEvent.click(apply());
    expect(await screen.findByText("Applied: profile version 2.")).toBeInTheDocument();
    const scope = { org: "acme", namespace: "eng", name: "tickets" };
    expect(updates(calls)).toEqual([
      { ...scope, profile: { links: [edited] }, dry_run: true },
      { ...scope, profile: { links: [edited] } },
    ]);
    // The dialog's answer seeded the editor: the apply's read is the only one, and the
    // profile it answers is the one now edited, so nothing differs.
    await waitFor(() => expect(inspects(calls)).toHaveLength(1));
    await waitFor(() => expect(dryRun()).toBeDisabled());
  });

  it("renders the preview's rule changes, totals and links", async () => {
    server(STORED, { name: "tickets", preview: PREVIEW });
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    const rules = await screen.findByRole("list", { name: "Rule changes" });
    expect(
      within(rules)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["links added: parent", "links removed: old", "links changed: fixed_by"]);
    expect(screen.getByText("added 1, changed 1, items changed 1")).toBeInTheDocument();
    const items = screen.getByRole("list", { name: "Items previewed" });
    expect(items).toHaveTextContent("+ fixed_by tracker://acme/ENG-1 -> tracker://acme/ENG-2 (lead, field:fixed_by)");
    expect(items).toHaveTextContent("~ fixes tracker://acme/ENG-3 -> tracker://acme/ENG-1 (strong, own, field:fixes)");
    expect(items).toHaveTextContent("3 unchanged");
  });

  it("tells apart a field rule's link and the text's link to the same address", async () => {
    const link = {
      relation: "references",
      from: "tracker://acme/ENG-1",
      to: "https://code.example.com/acme/9",
      basis: "declared",
      authority: "lead" as const,
    };
    const both: ProfilePreview = {
      ...PREVIEW,
      items: [
        {
          ...PREVIEW.items[0],
          added: [
            { ...link, asserter: "field:cites" },
            { ...link, basis: "stated", asserter: "stated:text" },
          ],
          changed: [],
        },
      ],
    };
    const errors = vi.spyOn(console, "error");
    server(STORED, { name: "tickets", preview: both });
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    const items = await screen.findByRole("list", { name: "Items previewed" });
    expect(items).toHaveTextContent("(lead, field:cites)");
    expect(items).toHaveTextContent("(lead, stated:text)");
    expect(errors.mock.calls.flat().join(" ")).not.toContain("same key");
    errors.mockRestore();
  });

  it("shows the rollout line for the link store gate and sends no second call", async () => {
    const gate = refusal(503, "OVERLOADED", "the link writers are not on every replica yet", {
      reason: "rollout_incomplete",
    });
    const calls = server(STORED, gate);
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
    expect(updates(calls)).toHaveLength(1);
    expect(apply()).toBeDisabled();
  });

  it("shows a refusal's text, field and request id, and its text under the row it names", async () => {
    const text = "profile.links[1].relation: no relation is registered as fixes";
    const refused = refusal(422, "VALIDATION_FAILED", text, { field: "profile.links[1].relation" });
    server(undefined, refused);
    await open({ ...STORED, links: [FIXED, { ...FIXED, id: "second", relation: "fixes" }] });
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(text);
    expect(alert).toHaveTextContent("field profile.links[1].relation");
    expect(alert).toHaveTextContent("request id req-7");
    const [first, second] = within(screen.getAllByRole("list")[0]).getAllByRole("listitem");
    expect(second).toHaveTextContent(text);
    expect(first).not.toHaveTextContent(text);
  });

  it("names a profile key the server does not run and shows no success", async () => {
    const unknown = refusal(422, "VALIDATION_FAILED", "Input validation failed", {
      errors: [{ type: "extra_forbidden", loc: ["profile", "links"], msg: "Extra inputs are not permitted" }],
    });
    server(STORED, unknown);
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This server does not run profile.links yet; try again after the upgrade",
    );
    expect(screen.queryByText(/^Previewed/)).not.toBeInTheDocument();
  });

  it("shows the not-applied line when the server ignored the profile", async () => {
    server(STORED, { name: "tickets", ignored_args: ["profile", "dry_run"] });
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent(/Not applied by this server: profile and dry run/);
    expect(screen.queryByText(/^Previewed/)).not.toBeInTheDocument();
    expect(apply()).toBeDisabled();
  });

  it("shows a key the stored profile lacks read-only and never sends it", async () => {
    const calls = server(undefined, { name: "tickets", preview: PREVIEW });
    await open({ link_edges: true, person_edges: false, links: [FIXED] });
    expect(screen.getByText("This server does not run profile.trust yet")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add rule to Trust" })).not.toBeInTheDocument();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(updates(calls)[0].profile).toEqual({ person_edges: true });
  });

  it("says when the server answers no profile, and when it could not read the stored one", async () => {
    const calls = server(undefined);
    render(section({ name: "tickets" }));
    expect(screen.getByText(PROFILE_UNSERVED)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Dry run" })).not.toBeInTheDocument();
    cleanup();
    render(section({ name: "tickets", degraded: ["knowledge.source.inspect: profile_unread (ProfileUnreadable)"] }));
    expect(screen.getByText(PROFILE_UNREAD)).toBeInTheDocument();
    expect(screen.queryByText(PROFILE_UNSERVED)).not.toBeInTheDocument();
    expect(calls).toEqual([]);
  });

  it("passes axe at desktop and phone width", async () => {
    server(STORED, { name: "tickets", preview: PREVIEW });
    const { baseElement } = await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    const width = window.innerWidth;
    try {
      for (const w of [1280, 390]) {
        window.innerWidth = w;
        window.dispatchEvent(new Event("resize"));
        expect(await axeViolations(baseElement)).toEqual([]);
      }
    } finally {
      window.innerWidth = width;
    }
  });
});
