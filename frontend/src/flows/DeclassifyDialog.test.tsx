import { fireEvent, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DeclassifyAnswer } from "../api/labels";
import { CHANGED, DeclassifyDialog, doneWords, IN_PARTS } from "./DeclassifyDialog";

// The declassify dialog: the dry run it reads on open, the confirm it sends with the dry
// run's hash, the selection that changed since, a run too large for one call declassified
// in parts, and the reviewed form. The client is the
// real one over a stubbed network, so each test reads the request as the server gets it.

const dryRun = (over: object = {}) => ({
  dry_run: true,
  count: 2,
  titles: [{ kind: "memory", id: "m-1", title: "Quarterly plan" }],
  titles_truncated: false,
  unreadable: [{ unreadable_namespaces: 1, rows: 1 }],
  dropped_namespaces: ["legal"],
  preview_sha256: "a".repeat(64),
  declassified: 0,
  moved_to_target: 0,
  ...over,
});
const ok = (body: object) => new Response(JSON.stringify(body), { status: 200 });

function stubFetch(...answers: Response[]) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => ok(dryRun()));
  for (const a of answers) fetchMock.mockResolvedValueOnce(a);
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
const sent = (fetchMock: ReturnType<typeof stubFetch>, call: number) =>
  JSON.parse(String(fetchMock.mock.calls[call][1]?.body)) as Record<string, unknown>;

describe("DeclassifyDialog", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  // Fails if the dry run is not read on open, or does not show its count, its titles, the
  // rows the caller cannot read and what is dropped; or if the confirm sends no hash.
  it("shows the dry run, then confirms it with its hash", async () => {
    const fetchMock = stubFetch(ok(dryRun()), ok(dryRun({ dry_run: false, declassified: 2 })));
    const onDone = vi.fn();
    render(
      <DeclassifyDialog
        org="acme"
        selection={{ target: "eng", drop: ["legal"], run: "r1" }}
        onClose={() => {}}
        onDone={onDone}
      />,
    );
    expect(await screen.findByText("Quarterly plan")).toBeInTheDocument();
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/governance\.declassify$/);
    expect(sent(fetchMock, 0)).toMatchObject({
      org: "acme",
      namespace: "eng",
      run: "r1",
      drop_namespaces: ["legal"],
      dry_run: true,
    });
    expect(sent(fetchMock, 0)).not.toHaveProperty("preview_sha256");
    expect(screen.getByText("legal")).toBeInTheDocument();
    expect(screen.getByText("2 rows of eng would be declassified.")).toBeInTheDocument();
    expect(screen.getByText("1 row with 1 label namespace you cannot read")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Declassify 2 rows" }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(sent(fetchMock, 1)).toMatchObject({ dry_run: false, preview_sha256: "a".repeat(64) });
  });

  // Fails if a selection that changed since the dry run is confirmed anyway, or the dialog
  // does not read the dry run again and say so.
  it("reads the dry run again when the selection changed", async () => {
    const refused = new Response(
      JSON.stringify({ detail: { code: "PRECONDITION_FAILED", message: "changed", reason: "preview_changed" } }),
      { status: 409 },
    );
    const fetchMock = stubFetch(ok(dryRun()), refused, ok(dryRun({ count: 3, preview_sha256: "b".repeat(64) })));
    const onDone = vi.fn();
    render(
      <DeclassifyDialog org="acme" selection={{ target: "eng", drop: ["legal"] }} onClose={() => {}} onDone={onDone} />,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Declassify 2 rows" }));
    expect(await screen.findByText(CHANGED)).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Declassify 3 rows" })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(sent(fetchMock, 2)).toMatchObject({ dry_run: true });
    expect(onDone).not.toHaveBeenCalled();
  });

  // Fails if a run with more rows than one call takes has no way forward: the dialog must
  // offer its rows in parts by written time, and dry-run and confirm that part alone.
  it("declassifies a run too large for one call in parts by written time", async () => {
    const refused = new Response(
      JSON.stringify({ detail: { code: "SCOPE_TOO_LARGE", message: "The selection holds more than 100 rows." } }),
      { status: 422 },
    );
    const fetchMock = stubFetch(refused, ok(dryRun()), ok(dryRun({ dry_run: false, declassified: 2 })));
    const onDone = vi.fn();
    render(
      <DeclassifyDialog
        org="acme"
        selection={{ target: "eng", drop: ["legal"], run: "r1" }}
        onClose={() => {}}
        onDone={onDone}
      />,
    );
    expect(await screen.findByText(IN_PARTS)).toBeInTheDocument();
    const part = screen.getByRole("button", { name: "Show this part" });
    expect(part).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Written from"), { target: { value: "2026-03-01T10:00:00" } });
    fireEvent.change(screen.getByLabelText("Written before"), { target: { value: "2026-03-01T10:30:00" } });
    await userEvent.click(part);
    const bounds = {
      run: "r1",
      since: new Date("2026-03-01T10:00:00").toISOString(),
      until: new Date("2026-03-01T10:30:00").toISOString(),
    };
    await userEvent.click(await screen.findByRole("button", { name: "Declassify 2 rows" }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    for (const call of [1, 2]) {
      expect(sent(fetchMock, call)).toMatchObject({ namespace: "eng", filter: bounds, drop_namespaces: ["legal"] });
      expect(sent(fetchMock, call)).not.toHaveProperty("run");
    }
    expect(sent(fetchMock, 2)).toMatchObject({ dry_run: false, preview_sha256: "a".repeat(64) });
  });

  // Fails if the reviewed form drops a namespace, or does not offer Mark reviewed.
  it("marks a run's Declared complete writes reviewed", async () => {
    const fetchMock = stubFetch(ok(dryRun({ count: 4, dropped_namespaces: [], titles: [], unreadable: [] })));
    render(
      <DeclassifyDialog
        org="acme"
        selection={{ target: "eng", drop: [], run: "r1", reviewed: true }}
        onClose={() => {}}
        onDone={() => {}}
      />,
    );
    expect(await screen.findByText("4 Declared complete writes of run r1 in eng")).toBeInTheDocument();
    expect(sent(fetchMock, 0)).toMatchObject({
      org: "acme",
      namespace: "eng",
      run: "r1",
      reviewed: true,
      dry_run: true,
    });
    expect(sent(fetchMock, 0)).not.toHaveProperty("drop_namespaces");
    expect(screen.getByRole("button", { name: "Mark reviewed" })).toBeInTheDocument();
  });

  // Fails if the writes of no run cannot be marked reviewed: the run '' names them.
  it("marks the Declared complete writes of no run reviewed", async () => {
    const fetchMock = stubFetch(ok(dryRun({ count: 1, dropped_namespaces: [], titles: [], unreadable: [] })));
    const onDone = vi.fn();
    render(
      <DeclassifyDialog
        org="acme"
        selection={{ target: "eng", drop: [], run: "", reviewed: true }}
        onClose={() => {}}
        onDone={onDone}
      />,
    );
    expect(await screen.findByText("1 Declared complete write of no run in eng")).toBeInTheDocument();
    expect(sent(fetchMock, 0)).toMatchObject({ namespace: "eng", run: "", reviewed: true, dry_run: true });
    await userEvent.click(screen.getByRole("button", { name: "Mark reviewed" }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(sent(fetchMock, 1)).toMatchObject({
      run: "",
      reviewed: true,
      dry_run: false,
      preview_sha256: "a".repeat(64),
    });
  });

  // Fails if a confirm that left rows which changed after its selection was read says it
  // declassified the whole selection, or says nothing of them.
  it("names the rows a confirm left as they were", () => {
    const done: DeclassifyAnswer = { ...dryRun({ dry_run: false, count: 3, declassified: 2 }), titles: [] };
    expect(doneWords(done, "eng")).toBe("Declassified 2 rows in eng; 1 row changed since and was left as before");
    expect(doneWords({ ...done, declassified: 3 }, "eng")).toBe("Declassified 3 rows in eng");
  });
});
