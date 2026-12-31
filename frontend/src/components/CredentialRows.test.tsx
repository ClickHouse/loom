import { afterEach, describe, expect, it, vi } from "vitest";
import { listCredentials, type CredentialEntry, type CredentialsList } from "../api/credentials";
import { ApiError } from "../lib/errors";
import { REFERENCE_NOTE, REMOVAL_BY_KIND } from "../lib/credentialRemoval";
import { cleanup, render, screen, within } from "../test/rtl";
import { CredentialRows, CredentialTable, HOLDERS_PER_CALL } from "./CredentialRows";

vi.mock("../api/credentials", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/credentials")>()),
  listCredentials: vi.fn(),
}));

const list = vi.mocked(listCredentials);
const NOTE = "Uses are shown only within your view; a credential shown with no use may be used outside it.";
const FEED = "if a feed writes this record: kept by the operator who runs the feed";

const entry = (over: Partial<CredentialEntry> = {}): CredentialEntry => ({
  credential_id: "c1",
  kind: "source",
  org: "acme",
  owner_scope: "namespace",
  namespace: "team",
  holder: { kind: "source", namespace: "team", name: "wiki" },
  owner: "ana@example.com",
  held_by: "loom",
  reference: null,
  feed: null,
  scope: ["notion"],
  proof: "",
  verified_at: "2026-01-02T03:04:05Z",
  sealed_at: "2025-11-01T00:00:00Z",
  age_days: 40,
  overdue: true,
  root: "sealing",
  uses: [{ kind: "source", namespace: "team", name: "wiki", role: "" }],
  uses_total: 1,
  ...over,
});

const answer = (rows: CredentialEntry[], over: Partial<CredentialsList> = {}): CredentialsList => ({
  credentials: rows,
  next_cursor: null,
  max_age_days: 30,
  uses_note: NOTE,
  as_of: "2026-01-03T00:00:00Z",
  ...over,
});

afterEach(() => {
  cleanup();
  list.mockReset();
});

describe("a credential table", () => {
  // Fails when the badge, the age or a root's words go, or a root reads as its wire value.
  it("shows the age with its overdue badge and the root in words", () => {
    render(
      <CredentialTable
        rows={[
          entry(),
          entry({ credential_id: "c2", root: "sealing_previous", overdue: false, age_days: 3 }),
          entry({ credential_id: "c3", root: "none", overdue: false, age_days: 5 }),
        ]}
        usesNote={NOTE}
        label="Stored credentials"
      />,
    );
    const table = screen.getByRole("table", { name: "Stored credentials" });
    expect(within(table).getByText("40 days")).toBeInTheDocument();
    expect(within(table).getAllByText("Overdue")).toHaveLength(1);
    expect(within(table).getByText("Sealing secret")).toBeInTheDocument();
    expect(within(table).getByText("Sealing secret (previous; reseal needed)")).toBeInTheDocument();
    expect(within(table).getByText("Does not open")).toBeInTheDocument();
    const cells = within(table)
      .getAllByRole("cell")
      .map((cell) => cell.textContent);
    for (const wire of ["sealing", "sealing_previous", "none"]) expect(cells).not.toContain(wire);
    expect(screen.getByText(NOTE)).toBeInTheDocument();
  });

  // Fails when a reference row shows an age, or loses the note that the operator keeps it.
  it("shows a reference row's note and no age", () => {
    const ref = entry({
      kind: "read_service_connection",
      owner_scope: "org",
      namespace: "",
      holder: null,
      held_by: "operator_secret_store",
      reference: { worker_subject: "", profile_digest: "", worker_id: "w-1", connection_id: "c-1", generation: 2 },
      sealed_at: null,
      age_days: null,
      overdue: false,
      root: null,
    });
    render(<CredentialTable rows={[ref]} usesNote={NOTE} label="Stored credentials" />);
    expect(screen.getByText(REFERENCE_NOTE)).toBeInTheDocument();
    expect(screen.getByText(/Worker w-1, connection c-1, generation 2/)).toBeInTheDocument();
    expect(screen.queryByText(/days/)).toBeNull();
  });

  // Fails when a contract-mode tracker drops its feed reference or the no-run line.
  it("shows a tracker's feed reference, or that no run was recorded", () => {
    const tracker = (feed: CredentialEntry["feed"], id: string) =>
      entry({
        credential_id: id,
        kind: "tracker_source",
        owner_scope: "org",
        namespace: "",
        holder: { kind: "tracker_source", namespace: "", name: "issues" },
        feed,
      });
    render(
      <CredentialTable
        rows={[
          tracker(
            {
              reference: FEED,
              provider: "github",
              last_run_at: "2026-01-01T00:00:00Z",
              ok: true,
              error: "",
              last_run: "",
            },
            "t1",
          ),
          tracker(
            { reference: FEED, provider: "", last_run_at: null, ok: null, error: "", last_run: "no feed run recorded" },
            "t2",
          ),
        ]}
        usesNote={NOTE}
        label="Stored credentials"
      />,
    );
    expect(screen.getAllByText(new RegExp(FEED))).toHaveLength(2);
    expect(screen.getByText(/Last run by github/)).toBeInTheDocument();
    expect(screen.getByText("No feed run recorded.")).toBeInTheDocument();
  });

  // Fails when a linked holder does not open its page, or a namespace page links its own.
  it("links each holder to the page that manages it, when asked", () => {
    const rows = [
      entry(),
      entry({
        credential_id: "c4",
        kind: "repository",
        holder: { kind: "repository", namespace: "repo-a", name: "acme/a" },
      }),
      entry({
        credential_id: "c5",
        kind: "live_registration",
        holder: { kind: "registration", namespace: "team", name: "events" },
      }),
    ];
    const first = render(<CredentialTable rows={rows} usesNote={NOTE} label="Stored credentials" linkHolders />);
    const href = (name: string) => screen.getByRole("link", { name }).getAttribute("href") ?? "";
    expect(href("team/wiki")).toMatch(/[?&]namespace=team&sources=open$/);
    expect(href("repo-a/acme/a")).toMatch(/[?&]repo=repo-a&tab=access$/);
    expect(href("team/events")).toMatch(/[?&]namespace=team&sources=open&sources_tab=live$/);
    first.unmount();
    render(<CredentialTable rows={rows} usesNote={NOTE} label="Stored credentials" />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText("team/events")).toBeInTheDocument();
  });

  // Fails when a row loses its kind's removal sentence.
  it("names each row's removal", () => {
    render(
      <CredentialTable
        rows={[entry(), entry({ credential_id: "c3", kind: "repository" })]}
        usesNote={NOTE}
        label="Stored credentials"
      />,
    );
    expect(screen.getByText(REMOVAL_BY_KIND.source)).toBeInTheDocument();
    expect(screen.getByText(REMOVAL_BY_KIND.repository)).toBeInTheDocument();
  });
});

describe("a section's credential rows", () => {
  // Fails when a section makes more than one call, or asks for kinds a holder cannot be.
  it("reads its holders' rows in one call of their kinds", async () => {
    list.mockResolvedValue(answer([entry()]));
    const holders = [
      { kind: "source" as const, namespace: "team", name: "wiki" },
      { kind: "source" as const, namespace: "team", name: "drive" },
    ];
    render(<CredentialRows org="acme" holders={holders} />);
    expect(await screen.findByText(NOTE)).toBeInTheDocument();
    expect(list).toHaveBeenCalledTimes(1);
    expect(list.mock.calls[0][0]).toBe("acme");
    expect(list.mock.calls[0][1]).toEqual({ holders, kinds: ["source", "push_source"], limit: 500 });
  });

  // Fails when a section names more holders in one call than the server takes, or drops
  // the rows past a call's first page.
  it("reads a hundred holders a call and follows each call to its last page", async () => {
    const holders = Array.from({ length: HOLDERS_PER_CALL + 1 }, (_, i) => ({
      kind: "query_history_registration" as const,
      namespace: "team",
      name: `q${i}`,
    }));
    const row = (id: string, owner: string) => entry({ credential_id: id, kind: "query_history_registration", owner });
    list.mockImplementation(async (_org, query = {}) => {
      if (query.holders?.length === 1) return answer([row("c", "cy@example.com")]);
      return query.cursor
        ? answer([row("b", "bo@example.com")])
        : answer([row("a", "ana@example.com")], { next_cursor: "next-1" });
    });
    render(<CredentialRows org="acme" holders={holders} />);
    expect(await screen.findByText("bo@example.com")).toBeInTheDocument();
    expect(screen.getByText("ana@example.com")).toBeInTheDocument();
    expect(screen.getByText("cy@example.com")).toBeInTheDocument();
    const sent = list.mock.calls.map(([, query]) => [query?.holders?.length, query?.cursor]);
    expect(sent).toEqual([
      [HOLDERS_PER_CALL, undefined],
      [1, undefined],
      [HOLDERS_PER_CALL, "next-1"],
    ]);
  });

  // Fails when the last holders' rows stay on screen while other holders are read.
  it("reads other holders afresh", async () => {
    list.mockResolvedValueOnce(answer([entry()]));
    const wiki = [{ kind: "source" as const, namespace: "team", name: "wiki" }];
    const view = render(<CredentialRows org="acme" holders={wiki} />);
    expect(await screen.findByText("ana@example.com")).toBeInTheDocument();
    list.mockReturnValueOnce(new Promise(() => {}));
    view.rerender(<CredentialRows org="acme" holders={[{ kind: "source", namespace: "team", name: "drive" }]} />);
    await vi.waitFor(() => expect(list).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("ana@example.com")).toBeNull();
  });

  // Fails when a server without the op shows an error instead of nothing.
  it("shows nothing on a server without the op", async () => {
    list.mockRejectedValue(new ApiError({ status: 404, code: "UNKNOWN_OP", message: "no such operation" }));
    const { container } = render(
      <CredentialRows org="acme" holders={[{ kind: "repository", namespace: "repo-a", name: "acme/a" }]} />,
    );
    await vi.waitFor(() => expect(list).toHaveBeenCalledTimes(1));
    expect(container).toBeEmptyDOMElement();
  });

  // Fails when a refusal is swallowed.
  it("says why a refused read shows no rows", async () => {
    list.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "admin required on team" }));
    render(<CredentialRows org="acme" holders={[{ kind: "source", namespace: "team", name: "wiki" }]} />);
    expect(await screen.findByText(/admin required on team/i)).toBeInTheDocument();
  });

  // Fails when an empty answer reads as a failure or draws an empty table.
  it("says when no credential is stored", async () => {
    list.mockResolvedValue(answer([]));
    render(<CredentialRows org="acme" holders={[{ kind: "source", namespace: "team", name: "wiki" }]} />);
    expect(await screen.findByText("No stored credentials")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });
});
