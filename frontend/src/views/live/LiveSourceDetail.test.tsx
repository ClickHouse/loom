import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listCredentials } from "../../api/credentials";
import {
  checkLiveSource,
  confirmLiveCatalogue,
  type LiveCatalogueState,
  type LiveOperationRow,
  type LiveSourceRow,
} from "../../api/live";
import { ApiError } from "../../lib/errors";
import { CHECKING, MAY_HAVE_FINISHED } from "../../lib/liveSources";
import { orgCapLine } from "../../lib/sourceHealthWords";
import { liveRow } from "../../test/liveRows";
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { LiveSourceDetail } from "./LiveSourceDetail";

vi.mock("../../api/live", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/live")>()),
  checkLiveSource: vi.fn(),
  confirmLiveCatalogue: vi.fn(),
}));
vi.mock("../../api/credentials", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/credentials")>()),
  listCredentials: vi.fn(),
}));

const check = vi.mocked(checkLiveSource);
const confirmCatalogue = vi.mocked(confirmLiveCatalogue);
const credentials = vi.mocked(listCredentials);
const ID = { org: "acme", namespace: "team" };
const DIGEST = "cd".repeat(32);
const ACTIVE = "ef".repeat(32);

const op = (over: Partial<LiveOperationRow> = {}): LiveOperationRow => ({
  id: "errors_by_service",
  address: "live:team/events/errors_by_service",
  kind: "query",
  title: "Errors by service",
  description: "",
  tags: [],
  params: [{ name: "service", type: "string", required: true, max_length: 128 }],
  columns: [
    { name: "service", type: "String" },
    { name: "n", type: "UInt64" },
  ],
  probe_state: "ok",
  probed_at: null,
  probe_reason: "",
  ...over,
});

const catalogue = (over: Partial<LiveCatalogueState> = {}): LiveCatalogueState => ({
  operation: "accounts",
  entity_kind: "instance",
  state: "fresh",
  rows: 1200,
  last_accepted_at: "2026-12-01T10:00:00Z",
  last_run_at: "2026-12-01T10:00:00Z",
  failures: 0,
  partitions: [],
  last_error: "",
  last_error_text: "",
  dropped: {},
  columns: null,
  partition_column: "",
  ...over,
});

function detail(row: LiveSourceRow, { admin = true, reload = vi.fn(async () => [row]) } = {}) {
  const onAction = vi.fn();
  render(<LiveSourceDetail id={ID} row={row} admin={admin} reload={reload} onAction={onAction} />);
  return { reload, onAction };
}

// A hook that returns the mock would have it called as the test's teardown.
beforeEach(() => {
  check.mockReset();
  credentials.mockReset();
  credentials.mockResolvedValue({
    credentials: [],
    next_cursor: null,
    max_age_days: 0,
    uses_note: "Uses are shown only within your view.",
    as_of: "2026-01-03T00:00:00Z",
  });
});
afterEach(() => cleanup());

describe("a live source's detail", () => {
  // Fails when Check drops the focus to the page while it runs, or its line is not announced.
  it("keeps Check focused and busy while the check runs", async () => {
    let release: (row: LiveSourceRow) => void = () => {};
    check.mockReturnValue(new Promise((r) => (release = r)));
    const { reload } = detail(liveRow());
    const button = screen.getByRole("button", { name: "Check" });
    const status = within(button.parentElement as HTMLElement).getByRole("status");
    expect(status).toBeEmptyDOMElement();
    await userEvent.click(button);
    expect(document.activeElement).toBe(button);
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(status).toHaveTextContent(CHECKING);
    expect(check).toHaveBeenCalledWith(ID, "events");
    await act(async () => release(liveRow()));
    await waitFor(() => expect(button).not.toHaveAttribute("aria-busy"));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  // Fails when the server's sentence is reworded, or the row keeps a stale `checked_at`.
  it("shows a check that timed out in the server's words and reads the row again", async () => {
    const said = "the check did not finish within 40 seconds; the last passing check stands until 10:00 UTC";
    check.mockRejectedValue(
      new ApiError({ status: 422, code: "VALIDATION_FAILED", message: said, detail: { reason: "check_timeout" } }),
    );
    const { reload } = detail(liveRow());
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/the last passing check stands until 10:00 UTC/);
    expect(reload).toHaveBeenCalled();
  });

  // Fails when a check the server may have finished is reported before the row is read.
  it("reads the row again before saying anything about a lost answer", async () => {
    check.mockRejectedValue(new DOMException("aborted", "AbortError"));
    const order: string[] = [];
    const reload = vi.fn(async () => {
      order.push("reload");
      return [liveRow({ checked_at: "2026-12-05T10:00:00Z" })];
    });
    detail(liveRow(), { reload });
    await userEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(MAY_HAVE_FINISHED);
    expect(order).toEqual(["reload"]);
  });

  it("shows a viewer no Check and who runs it", () => {
    detail(liveRow({ serving: "stale", checks: null }), { admin: false });
    expect(screen.queryByRole("button", { name: "Check" })).toBeNull();
    expect(screen.getByText(/a namespace admin runs Check$/)).toBeInTheDocument();
  });

  // Fails when a column, a parameter's schema or a failing probe's reason is left out.
  it("lists each operation with its parameters, columns and probe", () => {
    const failing = op({
      id: "slow",
      address: "live:team/events/slow",
      probe_state: "failing",
      probed_at: "2026-12-01T10:00:00Z",
      probe_reason: "upstream_error:columns_mismatch",
    });
    detail(
      liveRow({
        operations: [op(), failing, op({ id: "new", address: "live:team/events/new", probe_state: "unknown" })],
      }),
    );
    const ops = screen.getByRole("table", { name: "Operations of events" });
    const [first, second, third] = within(ops).getAllByRole("row").slice(1);
    expect(first).toHaveTextContent("live:team/events/errors_by_service");
    expect(first).toHaveTextContent("query");
    expect(first).toHaveTextContent("service: string, required, at most 128 chars");
    expect(first).toHaveTextContent("service String, n UInt64");
    expect(first).toHaveTextContent(/ok$/);
    expect(second).toHaveTextContent(/failing since .+: Columns differ from the spec/);
    expect(within(second).getByText("Columns differ from the spec")).toHaveAttribute(
      "title",
      "upstream_error:columns_mismatch",
    );
    expect(second.querySelector("time")).not.toBeNull();
    expect(third).toHaveTextContent("not probed yet");
  });

  // Fails when an operation's table hides whose credential its calls read with, or its
  // parameters, beside the source worker and the live profile a mapped source names.
  it("shows each mapped operation's mode and parameters", () => {
    detail(
      liveRow({
        name: "status",
        engine: "mapped",
        host: "",
        login: "",
        objects: [],
        worker_id: "83d061b4-2542-4db7-adc0-4b81b3280c08",
        profile_digest: DIGEST,
        operations: [
          op({
            id: "service_status",
            address: "live:team/status/service_status",
            kind: "get",
            credential_mode: "service",
            params: [{ name: "id", type: "string", required: true, max_length: 64 }],
          }),
          op({
            id: "my_tickets",
            address: "live:team/status/my_tickets",
            credential_mode: "connected",
            attested: true,
            params: [{ name: "query", type: "string", required: true }],
          }),
        ],
      }),
    );
    expect(screen.getByText("83d061b4-2542-4db7-adc0-4b81b3280c08")).toBeInTheDocument();
    expect(screen.getByText(DIGEST.slice(0, 12))).toHaveAttribute("title", DIGEST);
    expect(screen.queryByText("Tables")).toBeNull();
    const ops = screen.getByRole("table", { name: "Operations of status" });
    expect(within(ops).getByRole("columnheader", { name: "Reads as" })).toBeInTheDocument();
    const [service, person] = within(ops).getAllByRole("row").slice(1);
    expect(service).toHaveTextContent("The source's service credential");
    expect(service).toHaveTextContent("id: string, required, at most 64 chars");
    expect(person).toHaveTextContent("Each person's own account; POST attested as a read");
    expect(person).toHaveTextContent("query: string, required");
  });

  // Fails when a check item's subject is shown only for a failing item, or a pass or a
  // fail rests on its mark alone.
  it("shows each item's subject and says passed or failed in words", () => {
    detail(
      liveRow({
        checks: [
          { item: 1, code: "login", ok: true, sentence: "The login works.", subject: "reader" },
          {
            item: 2,
            code: "write_grants",
            ok: false,
            sentence: "The user may write.",
            subject: "analytics.events",
            statement: "REVOKE INSERT ON analytics.events FROM reader",
          },
          { item: 3, code: "tls", ok: true, sentence: "The connection is encrypted." },
        ],
      }),
    );
    const items = within(screen.getByRole("list", { name: "Checklist" })).getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("reader");
    expect(within(items[0]).getByText("Passed", { selector: ".sr-only" })).toBeInTheDocument();
    expect(items[1]).toHaveTextContent("analytics.events");
    expect(within(items[1]).getByText("Failed", { selector: ".sr-only" })).toBeInTheDocument();
    expect(within(items[1]).getByText("REVOKE INSERT ON analytics.events FROM reader").tagName).toBe("CODE");
    expect(items[2].querySelectorAll("div")).toHaveLength(0);
  });

  // Fails when a PromQL source's checklist hides the matchers or the caps it judged.
  it("shows a PromQL item's subject under its sentence", () => {
    detail(
      liveRow({
        engine: "promql",
        objects: [],
        checks: [
          {
            item: 6,
            code: "promql_matchers",
            ok: true,
            sentence: "Every enforced matcher is valid",
            subject: 'tenant="a"',
          },
          {
            item: 7,
            code: "promql_caps",
            ok: true,
            sentence: "The range, step, point and series caps are in range",
            subject: "range 7d, step at least 15s, 11000 points per series, 500 series",
          },
        ],
      }),
    );
    const items = within(screen.getByRole("list", { name: "Checklist" })).getAllByRole("listitem");
    // The subject is its own block right after the sentence.
    const under = (item: HTMLElement, subject: string) => {
      const block = within(item).getByText(subject);
      return [block.tagName, block.previousSibling?.textContent];
    };
    expect(under(items[0], 'tenant="a"')).toEqual(["DIV", "Every enforced matcher is valid"]);
    expect(under(items[1], "range 7d, step at least 15s, 11000 points per series, 500 series")).toEqual([
      "DIV",
      "The range, step, point and series caps are in range",
    ]);
  });

  // Fails when a spec an agent staged cannot be told from one an admin set, or Approve
  // names another digest than the pending one.
  it("shows who set a pending spec above its diff", () => {
    const row = liveRow({
      serving: "pending",
      active_spec: ACTIVE,
      pending_spec: DIGEST,
      pending: {
        digest: DIGEST,
        diff: {
          added: ["top"],
          changed: [],
          removed: [],
          changes: [
            {
              id: "top",
              change: "added",
              fields: ["audience"],
              before: null,
              after: { audience: [] },
              widens_audience: false,
            },
          ],
          header: null,
        },
        hosts_added: [],
        set_by: "agent:planner",
        set_at: "2026-12-01T10:00:00Z",
      },
    });
    const { onAction } = detail(row);
    const setBy = screen.getByText(/^Set by agent:planner/);
    const changes = screen.getByRole("list", { name: "Changes" });
    expect(setBy.compareDocumentPosition(changes) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(changes).getByText("New operation")).toBeInTheDocument();
    screen.getByRole("button", { name: `Approve spec ${DIGEST.slice(0, 12)}` }).click();
    expect(onAction).toHaveBeenCalledWith("approve");
  });

  it("asks a moved source's spec to be approved again in place of a diff", () => {
    const row = liveRow({
      serving: "pending",
      active_spec: DIGEST,
      pending_spec: DIGEST,
      pending: {
        digest: DIGEST,
        diff: { added: [], changed: [], removed: [], changes: [], header: null },
        hosts_added: [],
        set_by: "admin@example.com",
        set_at: null,
      },
    });
    detail(row);
    expect(screen.getAllByText(/^The connection changed; approve spec/).length).toBeGreaterThan(0);
    expect(screen.queryByRole("list", { name: "Changes" })).toBeNull();
  });

  // Fails when the health section repeats the org cap or shows an in-flight count.
  it("shows the breaker, outcomes and rate, and no cap or in-flight count", () => {
    detail(
      liveRow({
        breaker: "open",
        opened_at: "2026-12-01T10:00:00Z",
        outcomes_24h: { searched: 3, "unavailable:breaker_open": 2 },
        org_cap: 4,
        rate: null,
      }),
    );
    const health = screen.getByRole("heading", { name: "Health" }).parentElement as HTMLElement;
    expect(health).toHaveTextContent("Opened at");
    expect(health).not.toHaveTextContent(orgCapLine(4));
    expect(health).not.toHaveTextContent(/in flight/i);
  });
});

describe("a live source's entity catalogues", () => {
  it("shows one chip per catalogue in its state's words", () => {
    const states = ["awaiting_approval", "first_run", "fresh", "held", "stale", "removed"];
    detail(liveRow({ catalogues: states.map((state) => catalogue({ operation: `op_${state}`, state })) }));
    const list = screen.getByRole("list", { name: "Catalogues of events" });
    for (const words of ["Awaiting approval", "First run pending", "Fresh", "Held", "Stale", "Removed"]) {
      expect(within(list).getByText(words)).toBeInTheDocument();
    }
  });

  // Fails when an admin reads a bare failure code, or no line of what the catalogue reads.
  it("shows an admin what a catalogue reads, its partitions, its failure and what it left out", () => {
    detail(
      liveRow({
        catalogues: [
          catalogue({
            state: "stale",
            failures: 2,
            columns: { key: "id", names: ["name"], aliases: [], match_keys: {}, attributes: { region: "region" } },
            partition_column: "region",
            partitions: [{ name: "north", rows: 1200, accepted_at: "2026-12-01T10:00:00Z" }],
            last_error: "row_cap",
            last_error_text: "The operation returned too many rows.",
            dropped: { duplicate_key: 3 },
          }),
          catalogue({
            operation: "teams",
            columns: { key: "id", names: [], aliases: [], match_keys: {}, attributes: {} },
          }),
        ],
      }),
    );
    const list = screen.getByRole("list", { name: "Catalogues of events" });
    expect(
      within(list).getByText("Key id · names name · attributes region=region · partition column region"),
    ).toBeInTheDocument();
    expect(within(list).getByText("Key id · no names · no attributes · one partition")).toBeInTheDocument();
    expect(list).toHaveTextContent("Partitions: north 1,200");
    expect(list).toHaveTextContent("2 failed runs in a row");
    expect(within(list).getByText("The operation returned too many rows.")).toBeInTheDocument();
    expect(list).not.toHaveTextContent("row_cap");
    expect(list).toHaveTextContent("Left out: repeated keys 3");
    expect(list).not.toHaveTextContent("duplicate_key");
  });

  it("shows a viewer the chip, the records and the last accepted time only", () => {
    detail(
      liveRow({
        checks: null,
        catalogues: [
          catalogue({
            columns: { key: "id", names: [], aliases: [], match_keys: {}, attributes: {} },
            last_error_text: "The run failed.",
            dropped: { duplicate_key: 3 },
          }),
        ],
      }),
      { admin: false },
    );
    const list = screen.getByRole("list", { name: "Catalogues of events" });
    expect(within(list).getByText("Fresh")).toBeInTheDocument();
    expect(list).toHaveTextContent("1,200 records, last accepted");
    expect(list).not.toHaveTextContent("Key id");
    expect(list).not.toHaveTextContent("The run failed.");
    expect(list).not.toHaveTextContent("Left out");
  });

  const HELD = { accepted: 100, proposed: 30, first_held_at: "2026-12-01T11:00:00Z", agreeing_runs: 2 };
  const heldCatalogue = () =>
    catalogue({
      state: "held",
      partition_column: "region",
      partitions: [
        // Fewer records stored than the count the partition is held against.
        { name: "eu", rows: 97, accepted_at: "2026-12-01T10:00:00Z", held: HELD },
        { name: "us", rows: 150, accepted_at: "2026-12-01T10:00:00Z", held: null },
      ],
    });

  // Fails when a held partition is not listed with its counts, or offers no Confirm.
  it("lists an admin's held partitions with their counts and a Confirm each", () => {
    detail(liveRow({ catalogues: [heldCatalogue()] }));
    const [held, ...others] = within(screen.getByRole("list", { name: "Held partitions of accounts" })).getAllByRole(
      "listitem",
    );
    expect(others).toEqual([]);
    expect(held).toHaveTextContent("Held eu: 100 accepted, 30 proposed, since");
    expect(held).toHaveTextContent("2 agreeing runs");
    expect(within(held).getByRole("button", { name: "Confirm" })).toBeInTheDocument();
  });

  // Fails when Confirm does not open the dialog on the partition's dry run, or its outcome
  // is not shown once the dialog closes.
  it("opens the confirmation on the partition's dry run and shows its outcome", async () => {
    const preview = {
      source_name: "events",
      operation: "accounts",
      partition: "eu",
      accepted_rows: 100,
      proposed_rows: 30,
      would_retire: 70,
      preview_sha256: "ab".repeat(32),
      confirmed: false,
      refresh_requested: false,
    };
    confirmCatalogue.mockReset();
    confirmCatalogue.mockResolvedValueOnce(preview);
    confirmCatalogue.mockResolvedValueOnce({ ...preview, confirmed: true, refresh_requested: true });
    const { reload } = detail(liveRow({ catalogues: [heldCatalogue()] }));
    const held = screen.getByRole("list", { name: "Held partitions of accounts" });
    await userEvent.click(within(held).getByRole("button", { name: "Confirm" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("about 70 records")).toBeInTheDocument();
    expect(confirmCatalogue.mock.calls[0].slice(0, 5)).toEqual([ID, "events", "accounts", "eu", ""]);
    await userEvent.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(confirmCatalogue.mock.calls[1].slice(0, 5)).toEqual([ID, "events", "accounts", "eu", "ab".repeat(32)]);
    expect(reload).toHaveBeenCalled();
    expect(screen.getByText(/Confirmed: the catalogue refreshes/)).toBeInTheDocument();
  });

  it("shows a viewer no held partition", () => {
    detail(liveRow({ checks: null, catalogues: [heldCatalogue()] }), { admin: false });
    expect(screen.queryByRole("list", { name: "Held partitions of accounts" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
  });

  it("draws no section for a source without catalogues", () => {
    detail(liveRow());
    expect(screen.queryByRole("heading", { name: "Catalogues" })).toBeNull();
  });
});

describe("a live source's stored credential", () => {
  // Fails when the registration's row is not read for its admin, or is read past one call.
  it("reads the registration's row for an admin, below Health", async () => {
    detail(liveRow());
    expect(await screen.findByRole("heading", { name: "Stored credential" })).toBeInTheDocument();
    expect(credentials).toHaveBeenCalledTimes(1);
    expect(credentials.mock.calls[0][0]).toBe("acme");
    expect(credentials.mock.calls[0][1]).toMatchObject({
      holders: [{ kind: "registration", namespace: "team", name: liveRow().name }],
      kinds: ["live_registration"],
    });
  });

  // Fails when a viewer's detail calls credentials.list.
  it("makes no call for a reader below admin", async () => {
    detail(liveRow(), { admin: false });
    await act(async () => {});
    expect(credentials).not.toHaveBeenCalled();
    expect(screen.queryByRole("heading", { name: "Stored credential" })).toBeNull();
  });
});
