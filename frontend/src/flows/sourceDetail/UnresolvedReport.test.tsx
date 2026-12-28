/** Unresolved references in a source's Coverage section: one list read with `unresolved`,
 *  made when the panel opens, which is folded again on the next view, and again on Reload,
 *  which keeps the last report and the focus meanwhile; the report as served, its counts shown
 *  as a result only once every link was walked; an older server's answer, a caller the
 *  server answers no report, a source with no report and one no longer listed each said
 *  in words, never as a count; and the panel shown only to the place's admin and a
 *  platform admin. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import type { KnowledgeSourceDetail, SourceCaller, UnresolvedReport as Report } from "../../lib/knowledgeSources";
import { useStore } from "../../lib/state";
import {
  ADMIN_ONLY,
  GONE,
  NO_CONTAINER,
  NO_LINKS,
  NO_SCHEME,
  NOT_REPORTED,
  OUT_OF_REACH_NOTE,
  STILL_CHECKING,
  TRUNCATED_LINE,
} from "../../lib/unresolvedWords";
import { axeViolations } from "../../test/axe";
import { renderAsRoles, ROLE_NAMESPACE, roleState, type TestRole } from "../../test/renderAsRoles";
import { act, cleanup, render, screen, within } from "../../test/rtl";
import { SourceDetailsDialog } from "../SourceDetailsDialog";
import { UnresolvedReport } from "./UnresolvedReport";

const PLACE = { org: "dev", namespace: ROLE_NAMESPACE };
const LIST = "/v1/knowledge.source.list";
const callerOf = (role: TestRole): SourceCaller => ({
  subject: `${role}@example.com`,
  admin: role === "admin" || role === "platform_admin",
  writer: role !== "viewer",
  platformAdmin: role === "platform_admin",
  closed: false,
});
const ADMIN = callerOf("admin");

const DETAIL: KnowledgeSourceDetail = {
  name: "tracker_b",
  kind: "linear",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  created_by: "alice",
  created_at: "",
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
  documents: [],
};

const MISSING = [1, 2, 3, 4, 5].map((n) => `issue://example/app/${90 + n}`);
// Five links to missing issues, and thirty to a scheme the source declares unresolvable.
const REPORT: Report = {
  links: 35,
  unresolved: 5,
  unresolvable: 30,
  groups: [
    {
      relation: "fixed_by",
      scheme: "issue",
      container: "issue://example/app",
      links: 5,
      unresolved: 5,
      unresolvable: 0,
      samples: MISSING,
    },
    {
      relation: "mentions",
      scheme: "legacy",
      container: "legacy://archive",
      links: 30,
      unresolved: 0,
      unresolvable: 30,
      samples: [],
    },
  ],
  truncated: false,
  checked_at: "2026-12-17T10:04:00Z",
  complete: true,
};
const CHECKED_NONE: Report = { ...REPORT, unresolved: 0, unresolvable: 0, groups: [] };

// The list answers next, one per read; the last one stays.
let answers: Record<string, unknown>[];
const listed = (unresolved: Report | null | undefined, more: Record<string, unknown> = {}) => ({
  sources: [{ ...DETAIL, ...(unresolved === undefined ? {} : { unresolved }) }],
  enabled: true,
  applied: [],
  ...more,
});
const fetchMock = vi.fn(async (path: string, _init: { body: string; signal?: AbortSignal }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path === "/v1/knowledge.source.inspect") return json(DETAIL);
  if (path !== LIST) return json({ detail: { code: "NOT_FOUND", message: "unknown" } }, 404);
  const next = answers.length > 1 ? answers.shift() : answers[0];
  return json(next ?? listed(REPORT));
});
/** The bodies of the list reads that name `unresolved`, without the dashboard's `consumer`:
 *  the Content section's own list read, for the source's extractors, names none. */
const reads = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === LIST)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    })
    .filter((body) => "unresolved" in body);
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

async function open() {
  await userEvent.click(screen.getByRole("button", { name: /Unresolved references/ }));
  await settle();
}
async function shown(answer: Record<string, unknown>) {
  answers = [answer];
  render(<UnresolvedReport place={PLACE} sourceName={DETAIL.name} caller={ADMIN} />);
  await open();
}
const text = () => screen.getByRole("region", { name: "Unresolved references" }).textContent ?? "";

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  answers = [];
  useStore.setState(roleState("admin"));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Unresolved references", () => {
  // Fails when the row detail reads the report before the panel opens, opening it reads
  // more than once or without the field, or a later view opens it, and so reads it, unasked.
  it("reads the report once, when the panel opens, and is folded on the next view", async () => {
    const details = (
      <SourceDetailsDialog
        org={PLACE.org}
        namespace={PLACE.namespace}
        name={DETAIL.name}
        noun="namespace"
        caller={ADMIN}
        onChanged={() => {}}
        onClose={() => {}}
      />
    );
    render(details);
    await screen.findByRole("heading", { name: "Coverage" });
    await settle();
    expect(reads()).toEqual([]);
    await open();
    expect(reads()).toEqual([{ org: "dev", namespace: ROLE_NAMESPACE, unresolved: true }]);
    cleanup();
    fetchMock.mockClear();
    render(details);
    await screen.findByRole("heading", { name: "Coverage" });
    await settle();
    expect(screen.getByRole("button", { name: /Unresolved references/ })).toHaveAttribute("aria-expanded", "false");
    expect(reads()).toEqual([]);
  });

  // Fails when a count, a group or a sample of the answer is not shown as served.
  it("shows the counts, the groups and every sample", async () => {
    await shown(listed(REPORT));
    expect(screen.getByText("5 unresolved of 35 links")).toBeInTheDocument();
    expect(screen.getByText("30 point to schemes declared unresolvable and are counted apart.")).toBeInTheDocument();
    expect(screen.getByText(OUT_OF_REACH_NOTE)).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "Unresolved references by relation, scheme and container" });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(2);
    expect(
      within(rows[0])
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(MISSING);
    const apart = within(table)
      .getAllByRole("columnheader")
      .findIndex((h) => h.textContent === "Declared unresolvable");
    expect(within(rows[1]).getAllByRole("cell")[apart]).toHaveTextContent(/30$/);
    expect(text()).not.toMatch(/resolves\./);
  });

  // Fails when a group whose addresses have no scheme or no container shows an empty cell.
  it("says so for a group whose addresses have no scheme or container", async () => {
    await shown(listed({ ...REPORT, groups: [{ ...REPORT.groups[0], scheme: "", container: "", samples: ["/99"] }] }));
    const table = screen.getByRole("table");
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    const cells = within(within(table).getAllByRole("row")[1]).getAllByRole("cell");
    expect(cells[headers.indexOf("Scheme")]).toHaveTextContent(NO_SCHEME);
    expect(cells[headers.indexOf("Container")]).toHaveTextContent(NO_CONTAINER);
  });

  // Fails when an older server's plain list reads as a source with nothing unresolved.
  it("says an older server does not support the report, and shows no count", async () => {
    await shown(listed(undefined, { ignored_args: ["unresolved"], applied: undefined }));
    expect(screen.getByRole("status")).toHaveTextContent(
      "This server does not support the unresolved report; nothing was listed.",
    );
    expect(text()).not.toMatch(/\d|resolves/);
  });

  it("says when the server answers the report to admins only, or not for this source", async () => {
    await shown(listed(undefined, { applied: [{ field: "unresolved", requested: true, served: false }] }));
    expect(screen.getByText(ADMIN_ONLY)).toBeInTheDocument();
    cleanup();
    await shown(listed(undefined));
    expect(screen.getByText(NOT_REPORTED)).toBeInTheDocument();
    expect(text()).not.toMatch(/\d/);
    cleanup();
    await shown({ sources: [], enabled: true, applied: [] });
    expect(screen.getByText(GONE)).toBeInTheDocument();
    cleanup();
    await shown(listed({ ...REPORT, truncated: true }));
    expect(screen.getByText(TRUNCATED_LINE)).toBeInTheDocument();
  });

  // Fails when a count made before every link was walked reads as a result.
  it("says it is still checking while the first walk runs, and never that links resolve", async () => {
    await shown(listed({ ...CHECKED_NONE, links: 12, complete: false, checked_at: null }));
    expect(screen.getByText("0 unresolved of 12 links")).toBeInTheDocument();
    expect(screen.getByText(STILL_CHECKING)).toBeInTheDocument();
    expect(text()).not.toMatch(/resolves|Checked/);
    cleanup();
    await shown(listed({ ...CHECKED_NONE, links: 0, complete: false, checked_at: null }));
    expect(screen.getByText(STILL_CHECKING)).toBeInTheDocument();
    expect(screen.queryByText(NO_LINKS)).toBeNull();
    expect(text()).not.toMatch(/unresolved of/);
  });

  it("says every checked link resolves only once none is unresolved", async () => {
    await shown(listed(CHECKED_NONE));
    expect(screen.getByText("Every checked link resolves.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    cleanup();
    await shown(listed({ ...CHECKED_NONE, unresolvable: 30 }));
    expect(screen.getByText("30 point to schemes declared unresolvable and are counted apart.")).toBeInTheDocument();
    expect(screen.getByText("Every other checked link resolves.")).toBeInTheDocument();
    cleanup();
    await shown(listed({ ...CHECKED_NONE, links: 0 }));
    expect(screen.getByText(NO_LINKS)).toBeInTheDocument();
    expect(text()).not.toMatch(/resolves/);
  });

  // Fails when Reload leaves the page while it reads, dropping the focus to the page, or
  // the last report goes before the new one lands.
  it("reads again once on Reload, keeping the last report and the focus meanwhile", async () => {
    await shown(listed(CHECKED_NONE));
    let answer: (response: Response) => void = () => {};
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => (answer = resolve)));
    const reload = screen.getByRole("button", { name: "Reload" });
    await userEvent.click(reload);
    expect(reload).toHaveFocus();
    expect(reload).toHaveAttribute("aria-busy", "true");
    expect(screen.getByText("Every checked link resolves.")).toBeInTheDocument();
    answer(new Response(JSON.stringify(listed(REPORT))));
    await settle();
    expect(reads()).toHaveLength(2);
    expect(screen.getByText("5 unresolved of 35 links")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reload" })).toBe(reload);
    expect(reload).toHaveFocus();
    expect(reload).not.toHaveAttribute("aria-busy");
  });

  it("shows a failed read as an alert", async () => {
    answers = [];
    fetchMock.mockImplementationOnce(
      async () => new Response(JSON.stringify({ detail: { code: "INTERNAL", message: "boom" } }), { status: 500 }),
    );
    render(<UnresolvedReport place={PLACE} sourceName={DETAIL.name} caller={ADMIN} />);
    await open();
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(text()).not.toMatch(/unresolved of/);
  });

  // Fails when a role the panel is not for sees it, or a role it is for cannot open it.
  it("is shown in the Coverage section to an admin and a platform admin only", async () => {
    const details = (role: TestRole) => () => (
      <SourceDetailsDialog
        org={PLACE.org}
        namespace={PLACE.namespace}
        name={DETAIL.name}
        noun="namespace"
        caller={callerOf(role)}
        onChanged={() => {}}
        onClose={() => {}}
      />
    );
    for (const role of ["viewer", "writer", "admin", "platform_admin"] as const) {
      await renderAsRoles(details(role), [role], async (_role, view) => {
        await view.findByRole("heading", { name: "Coverage" });
        if (role === "viewer" || role === "writer") {
          expect(view.queryByRole("button", { name: /Unresolved references/ }), role).toBeNull();
          return;
        }
        fetchMock.mockClear();
        await open();
        expect(reads(), role).toEqual([{ org: "dev", namespace: ROLE_NAMESPACE, unresolved: true }]);
        expect(view.getByText("5 unresolved of 35 links")).toBeInTheDocument();
      });
    }
  });

  it("has no axe violations with the report open", async () => {
    answers = [listed(REPORT)];
    const { container } = render(<UnresolvedReport place={PLACE} sourceName={DETAIL.name} caller={ADMIN} />);
    await open();
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });
});
