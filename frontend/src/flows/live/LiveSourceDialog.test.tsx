import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { addLiveSource, rotateLiveSource, type LiveSourceRow } from "../../api/live";
import { LIVE_TIER_HINT, TIER_LABEL, TIER_REASON_LABEL, type TierCheck } from "../../lib/environmentTiers";
import { ApiError } from "../../lib/errors";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import {
  AD_HOC_OFF,
  ATTEST_LABEL,
  CHECKING,
  KEEP_CREDENTIAL,
  LIMIT_DEFAULTS,
  LIMIT_LABELS,
  MAPPED_LABELS,
  MAPPED_LINE,
  MATCHERS_LINE,
  MAY_HAVE_FINISHED,
  NOTHING_REGISTERED,
  OLD_CREDENTIAL_KEPT,
  ROTATE_LOGIN_LINE,
  TIER_NOT_STORED_THEN,
} from "../../lib/liveSources";
import { liveRow } from "../../test/liveRows";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { LiveSourceDialog, type LiveSourceDialogProps } from "./LiveSourceDialog";

vi.mock("../../api/live", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/live")>()),
  addLiveSource: vi.fn(),
  rotateLiveSource: vi.fn(),
}));

const add = vi.mocked(addLiveSource);
const rotate = vi.mocked(rotateLiveSource);
const ID = { org: "acme", namespace: "team" };

const refusal = (reason: string, message: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status: 422, code: "VALIDATION_FAILED", message, detail: { reason, ...detail } });

const CHECKLIST = refusal("checklist", "The user may write.", {
  checks: [
    { item: 1, code: "login", ok: true, sentence: "The login works." },
    {
      item: 2,
      code: "write_grants",
      ok: false,
      sentence: "The user may write.",
      subject: "analytics.events",
      statement: "REVOKE INSERT ON analytics.events FROM reader",
    },
  ],
});

function dialog(props: Partial<LiveSourceDialogProps> = {}) {
  const all = {
    id: ID,
    mode: "add" as const,
    reload: vi.fn(async (): Promise<LiveSourceRow[] | null> => []),
    onClose: vi.fn(),
    onSaved: vi.fn(),
    ...props,
  };
  render(<LiveSourceDialog {...all} />);
  return all;
}

const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const submit = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
const body = (mock: typeof add | typeof rotate) => mock.mock.calls.at(-1)?.[0];

// Click UI's Select: its label names the trigger; its items carry no option role and are
// addressed by value.
async function choose(label: string, value: string) {
  await userEvent.click(screen.getByLabelText(label));
  const item = () => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
  await waitFor(() => expect(item()).not.toBeNull());
  await userEvent.click(item() as HTMLElement);
}

const PROMQL = {
  path_prefix: "/prometheus",
  auth: "bearer" as const,
  tenant_header: "X-Scope-OrgID",
  tenant_value: "acme",
  enforced_matchers: [{ label: "tenant", op: "=" as const, value: "a" }],
};

const promqlRow = (over: Partial<LiveSourceRow> = {}) =>
  liveRow({
    name: "metrics",
    engine: "promql",
    objects: [],
    host: "metrics.example.com",
    login: "",
    port: 443,
    database: null,
    promql: PROMQL,
    ...over,
  });

function fillAdd() {
  type("Name", "events");
  type("Host", "db.example.com");
  type("Login", "reader");
  type("Credential", "s3cret-value");
  type("Table 1", "analytics.events");
}

beforeEach(() => {
  add.mockReset();
  rotate.mockReset();
});
afterEach(() => cleanup());

describe("adding a live source", () => {
  // Fails when a refused add hides which check failed or how to fix it, or keeps the
  // credential it sent.
  it("lists a refused checklist, says nothing was registered, and drops the credential", async () => {
    add.mockRejectedValue(CHECKLIST);
    dialog();
    fillAdd();
    submit("Add");
    expect(await screen.findByRole("alert")).toHaveTextContent(NOTHING_REGISTERED);
    const items = within(screen.getByRole("list", { name: "Checklist" })).getAllByRole("listitem");
    expect(items[1]).toHaveTextContent("The user may write.");
    expect(within(items[1]).getByText("REVOKE INSERT ON analytics.events FROM reader")).toBeInTheDocument();
    expect(within(items[0]).getByText("Passed", { selector: ".sr-only" })).toBeInTheDocument();
    expect(within(items[1]).getByText("Failed", { selector: ".sr-only" })).toBeInTheDocument();
    expect(screen.getByLabelText("Credential")).toHaveValue("");
    expect(screen.getByLabelText("Host")).toHaveValue("db.example.com");
  });

  // Fails when an empty Port or Database is sent, which would store an empty value
  // instead of the engine default the placeholder shows.
  it("shows the engine defaults and sends neither field left empty", async () => {
    add.mockResolvedValue(liveRow());
    const { onSaved } = dialog();
    expect(screen.getByLabelText("Port")).toHaveAttribute("placeholder", "8443");
    expect(screen.getByLabelText("Database")).toHaveAttribute("placeholder", "default");
    fillAdd();
    submit("Add");
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith("events"));
    expect(body(add)).toEqual({
      ...ID,
      name: "events",
      engine: "clickhouse",
      host: "db.example.com",
      secure: true,
      login: "reader",
      credential: "s3cret-value",
      objects: ["analytics.events"],
    });
    expect(screen.queryByText("Who reads")).toBeNull();
  });

  // Fails when the table rows do not fill `objects` and `attested_objects`.
  it("takes tables as rows, each attested by its own checkbox", async () => {
    add.mockResolvedValue(liveRow());
    dialog();
    fillAdd();
    await userEvent.click(screen.getByRole("button", { name: "Add table" }));
    type("Table 2", "analytics.spans");
    await userEvent.click(screen.getByRole("button", { name: "Add table" }));
    type("Table 3", "analytics.extra");
    await userEvent.click(screen.getByRole("button", { name: "Remove analytics.extra" }));
    expect(screen.queryByLabelText("Table 3")).toBeNull();
    await userEvent.click(screen.getAllByRole("checkbox", { name: ATTEST_LABEL })[1]);
    submit("Add");
    await waitFor(() => expect(add).toHaveBeenCalled());
    expect(body(add)).toMatchObject({
      objects: ["analytics.events", "analytics.spans"],
      attested_objects: ["analytics.spans"],
    });
  });

  // Fails when a line the server would refuse is sent.
  it("shows a bad line's format at its field and sends nothing", async () => {
    dialog();
    fillAdd();
    type("Table 1", "events");
    submit("Add");
    expect(await screen.findByText("Use db.table")).toBeInTheDocument();
    type("Table 1", "analytics.events");
    type("Value columns (one db.table.column per line)", "events.service");
    type("Required filters (one db.table: column per line)", "analytics.other: day");
    submit("Add");
    expect(await screen.findByText("Use db.table.column")).toBeInTheDocument();
    expect(screen.getByText("analytics.other is not one of this source's tables")).toBeInTheDocument();
    expect(add).not.toHaveBeenCalled();
  });

  // Fails when a mistyped Port is sent, which the browser sends as null and the server
  // stores as the engine default.
  it("refuses a Port that is no port number at its field and sends nothing", async () => {
    dialog();
    fillAdd();
    type("Port", "84a3");
    submit("Add");
    const said = await screen.findByText("Use a port number");
    expect(screen.getByLabelText("Port")).toHaveAttribute("aria-describedby", said.id);
    expect(add).not.toHaveBeenCalled();
  });

  // Fails when an add with no credential sends an empty one, which the server refuses as
  // a malformed body instead of saying a first add needs one.
  it("sends no credential when none is typed and shows the server's sentence at its field", async () => {
    add.mockRejectedValue(refusal("credential_required", "credential: required on a first add"));
    dialog();
    fillAdd();
    type("Credential", "");
    submit("Add");
    const said = await screen.findByText(/required on a first add/);
    expect(screen.getByLabelText("Credential")).toHaveAttribute("aria-describedby", said.id);
    expect(body(add)).not.toHaveProperty("credential");
  });

  // Fails when a Postgres add sends a field the server refuses for it, or hides how to fix
  // a role that can write.
  it("adds a Postgres database and shows a refused role's privilege and its fix", async () => {
    add.mockRejectedValue(
      refusal("checklist", "The role can write.", {
        checks: [
          { item: 3, code: "login", ok: true, sentence: "The target accepts the login" },
          {
            item: 7,
            code: "pg_write_privileges",
            ok: false,
            sentence: "The role can write.",
            subject: "INSERT on public.orders",
            statement: 'REVOKE INSERT ON "public"."orders" FROM "loom_reader";',
          },
        ],
      }),
    );
    dialog();
    await userEvent.click(screen.getByLabelText("Engine"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(await within(options).findByText("Postgres"));
    expect(screen.getByLabelText("Port")).toHaveAttribute("placeholder", "5432");
    expect(screen.getByLabelText("Table 1")).toHaveAttribute("placeholder", "schema.table");
    expect(screen.queryByRole("checkbox", { name: ATTEST_LABEL })).toBeNull();
    expect(screen.queryByLabelText("Replica hosts (one per line)")).toBeNull();
    type("Name", "orders");
    type("Host", "pg.example.com");
    type("Database", "app");
    type("Login", "loom_reader");
    type("Credential", "s3cret-value");
    type("Table 1", "public.orders");
    submit("Add");
    expect(await screen.findByRole("alert")).toHaveTextContent(NOTHING_REGISTERED);
    expect(body(add)).toEqual({
      ...ID,
      name: "orders",
      engine: "postgres",
      host: "pg.example.com",
      database: "app",
      secure: true,
      login: "loom_reader",
      credential: "s3cret-value",
      objects: ["public.orders"],
    });
    const items = within(screen.getByRole("list", { name: "Checklist" })).getAllByRole("listitem");
    expect(items[1]).toHaveTextContent("The role can write.");
    expect(within(items[1]).getByText("INSERT on public.orders")).toBeInTheDocument();
    expect(within(items[1]).getByText('REVOKE INSERT ON "public"."orders" FROM "loom_reader";')).toBeInTheDocument();
  });

  it("shows a checklist that timed out in the server's words", async () => {
    add.mockRejectedValue(
      refusal("check_timeout", "the checklist did not finish within 40 seconds; nothing was stored"),
    );
    dialog();
    fillAdd();
    submit("Add");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "the checklist did not finish within 40 seconds; nothing was stored",
    );
  });

  // Fails when a refusal during an upgrade reads as load, closes the dialog, or is sent again.
  it("says an upgrade is finishing, stays open and sends once", async () => {
    add.mockRejectedValue(
      new ApiError({ status: 503, code: "OVERLOADED", message: "rollout", detail: { reason: "rollout_incomplete" } }),
    );
    const { onClose } = dialog();
    fillAdd();
    submit("Add");
    expect(await screen.findByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
    expect(onClose).not.toHaveBeenCalled();
    expect(add).toHaveBeenCalledTimes(1);
  });

  // Fails when Add drops the focus while the checklist runs, or its line is not announced.
  it("keeps Add focused and busy while the checklist runs", async () => {
    let release: (row: LiveSourceRow) => void = () => {};
    add.mockReturnValue(new Promise((r) => (release = r)));
    dialog();
    fillAdd();
    const button = screen.getByRole("button", { name: "Add" });
    const status = screen.getByRole("status");
    expect(status).toBeEmptyDOMElement();
    await userEvent.click(button);
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(status).toHaveTextContent(CHECKING);
    await act(async () => release(liveRow()));
  });

  // Fails when a call the server may have finished is reported before the list is read.
  it("reads the list again when the answer is lost", async () => {
    add.mockRejectedValue(new DOMException("timed out", "TimeoutError"));
    const order: string[] = [];
    const reload = vi.fn(async () => {
      order.push("reload");
      return [liveRow()];
    });
    dialog({ reload });
    fillAdd();
    submit("Add");
    expect(await screen.findByRole("alert")).toHaveTextContent(MAY_HAVE_FINISHED);
    expect(order).toEqual(["reload"]);
  });

  // Fails when the dialog writes anything to the console while it sends a credential.
  it("logs nothing while it sends", async () => {
    const spies = (["log", "info", "warn", "error", "debug"] as const).map((m) => vi.spyOn(console, m));
    add.mockRejectedValue(CHECKLIST);
    dialog();
    fillAdd();
    submit("Add");
    await screen.findByRole("alert");
    for (const spy of spies) expect(spy).not.toHaveBeenCalled();
    for (const spy of spies) spy.mockRestore();
  });
});

describe("editing a live source", () => {
  // Fails when an edit re-sends a field it did not change, or sends the credential.
  it("fills the row, keeps Save off until a change, and sends only the changed limits", async () => {
    add.mockResolvedValue(liveRow());
    dialog({ mode: "edit", row: liveRow() });
    expect(screen.getByLabelText("Host")).toHaveValue("db.example.com");
    expect(screen.getByLabelText("Credential")).toHaveValue("");
    expect(screen.getByText(KEEP_CREDENTIAL)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    type(LIMIT_LABELS.max_execution_s, "20");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    submit("Save");
    await waitFor(() => expect(add).toHaveBeenCalled());
    expect(body(add)).toEqual({ ...ID, name: "events", limits: { ...LIMIT_DEFAULTS, max_execution_s: 20 } });
  });

  // Fails when a cleared Port is not sent, which keeps the old port instead of the default.
  it("sends a cleared Port as null and shows a credential refusal at its field", async () => {
    add.mockRejectedValue(
      refusal("credential_required", "send the credential again to change where or as whom this source connects"),
    );
    dialog({ mode: "edit", row: liveRow({ port: 9440 }) });
    type("Port", "");
    submit("Save");
    const said = await screen.findByText(/send the credential again/);
    expect(screen.getByLabelText("Credential")).toHaveAttribute("aria-describedby", said.id);
    expect(body(add)).toEqual({ ...ID, name: "events", port: null });
  });

  // Fails when an edit sends the switch a caller cannot turn, or shows the effective flag.
  it("shows why Ad hoc SQL cannot be turned and never sends it then", async () => {
    add.mockResolvedValue(liveRow());
    dialog({
      mode: "edit",
      row: liveRow({ ad_hoc_sql: false, ad_hoc_sql_stored: true, ad_hoc_sql_off: "deployment" }),
    });
    const box = screen.getByRole("checkbox", { name: "Ad hoc SQL" });
    expect(box).toBeDisabled();
    expect(box).toBeChecked();
    expect(screen.getByText(AD_HOC_OFF.deployment)).toBeInTheDocument();
    type(LIMIT_LABELS.max_series, "100");
    submit("Save");
    await waitFor(() => expect(add).toHaveBeenCalled());
    expect(body(add)).not.toHaveProperty("ad_hoc_sql");
    cleanup();
    dialog({ mode: "edit", row: liveRow({ ad_hoc_sql_off: "role" }) });
    expect(screen.getByText(AD_HOC_OFF.role)).toBeInTheDocument();
  });

  it("sends each advanced list that changed", async () => {
    add.mockResolvedValue(liveRow());
    dialog({ mode: "edit", row: liveRow({ attested_objects: ["analytics.events"] }) });
    type("Replica hosts (one per line)", "r1.example.com\nr2.example.com");
    type("Required filters (one db.table: column per line)", "analytics.events: day");
    type("Value columns (one db.table.column per line)", "analytics.events.level");
    submit("Save");
    await waitFor(() => expect(add).toHaveBeenCalled());
    expect(body(add)).toEqual({
      ...ID,
      name: "events",
      replica_hosts: ["r1.example.com", "r2.example.com"],
      required_filters: { "analytics.events": "day" },
      value_columns: ["analytics.events.level"],
    });
  });
});

describe("a live source's environment tier", () => {
  const HELD: TierCheck = { state: "mismatch", tier: "production", deployment_tier: "staging" };
  const reasonField = () => screen.queryByLabelText(TIER_REASON_LABEL);

  // Fails when a tier refusal hides either tier, or the save after it does not send the
  // typed reason with the tier.
  it("names both tiers when the server refuses the tier, then sends the typed reason", async () => {
    add.mockRejectedValueOnce(
      refusal("tier_mismatch", "the server's own words", { tier: "production", deployment_tier: "staging" }),
    );
    add.mockResolvedValueOnce(liveRow());
    const { onSaved } = dialog();
    expect(screen.getByText(LIVE_TIER_HINT)).toBeInTheDocument();
    fillAdd();
    await choose(TIER_LABEL, "production");
    // The deployment's tier is not known yet: nothing asks for a reason.
    expect(reasonField()).toBeNull();
    submit("Add");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This source's tier is production and this deployment's tier is staging.",
    );
    expect(screen.queryByText("the server's own words")).toBeNull();
    expect(body(add)).toMatchObject({ tier: "production" });
    expect(body(add)).not.toHaveProperty("tier_override_reason");
    type(TIER_REASON_LABEL, "  a read-only replica for load tests  ");
    type("Credential", "s3cret-value");
    submit("Add");
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith("events"));
    expect(body(add)).toMatchObject({ tier: "production", tier_override_reason: "a read-only replica for load tests" });
  });

  // Fails when a save that a server a release behind stored without its tier shows as
  // saved: the source then takes the deployment's tier and may serve where the chosen one
  // would not.
  it("fails a save the server stored without its tier, and keeps the dialog open", async () => {
    add.mockResolvedValue({ ...liveRow(), ignored_args: ["tier", "tier_override_reason"] });
    const { onSaved, reload } = dialog({ mode: "edit", row: liveRow({ tier: "production", tier_check: HELD }) });
    await choose(TIER_LABEL, "staging");
    submit("Save");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      `Saved without the environment tier. ${TIER_NOT_STORED_THEN}`,
    );
    expect(body(add)).toEqual({ ...ID, name: "events", tier: "staging" });
    expect(onSaved).not.toHaveBeenCalled();
    expect(reload).toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  // Fails when a source held for its tier cannot record a reason without a change of tier,
  // or when that save sends its tier again.
  it("records a held source's override reason and sends nothing else", async () => {
    add.mockResolvedValue(liveRow());
    dialog({ mode: "edit", row: liveRow({ tier: "production", tier_check: HELD }) });
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    type(TIER_REASON_LABEL, "a read-only replica");
    submit("Save");
    await waitFor(() => expect(add).toHaveBeenCalled());
    expect(body(add)).toEqual({ ...ID, name: "events", tier_override_reason: "a read-only replica" });
  });

  // Fails when a source set back to the deployment's tier sends a reason, or a tier other
  // than the empty one that takes the deployment's.
  it("sends the deployment's tier as an empty tier and no reason", async () => {
    add.mockResolvedValue(liveRow());
    dialog({ mode: "edit", row: liveRow({ tier: "production", tier_check: HELD }) });
    type(TIER_REASON_LABEL, "left from the other tier");
    await choose(TIER_LABEL, "inherit");
    expect(reasonField()).toBeNull();
    submit("Save");
    await waitFor(() => expect(add).toHaveBeenCalled());
    expect(body(add)).toEqual({ ...ID, name: "events", tier: "" });
  });
});

describe("a PromQL live source", () => {
  // Fails when the form offers a mode control or a table field the server refuses for
  // PromQL, or sends either; the server derives the mode from Auth.
  it("adds with Auth, a path prefix, a tenant header and matchers, and no tables", async () => {
    add.mockResolvedValue(promqlRow());
    const { onSaved } = dialog();
    await choose("Engine", "promql");
    expect(screen.queryByLabelText("Database")).toBeNull();
    expect(screen.queryByLabelText("Table 1")).toBeNull();
    expect(screen.queryByLabelText("Login")).toBeNull();
    expect(screen.queryByLabelText("Replica hosts (one per line)")).toBeNull();
    expect(screen.queryByLabelText("Credential mode")).toBeNull();
    expect(screen.getByLabelText("Port")).toHaveAttribute("placeholder", "443");
    expect(screen.getByText(MATCHERS_LINE)).toBeInTheDocument();
    for (const cap of ["max_range_s", "min_step_s", "max_points_per_series", "max_series"] as const)
      expect(screen.getByLabelText(LIMIT_LABELS[cap])).toBeInTheDocument();
    expect(screen.queryByLabelText(LIMIT_LABELS.estimate_max_rows)).toBeNull();
    type("Name", "metrics");
    type("Host", "metrics.example.com");
    type("Credential", "token-value");
    type("Path prefix", "/prometheus");
    type("Tenant header", "X-Scope-OrgID");
    type("Tenant value", "acme");
    await userEvent.click(screen.getByRole("button", { name: "Add matcher" }));
    type("Matcher 1 label", "tenant");
    type("Matcher 1 value", "a");
    await userEvent.click(screen.getByRole("button", { name: "Add matcher" }));
    type("Matcher 2 label", "env");
    await choose("Matcher 2 operator", "=~");
    type("Matcher 2 value", "prod|stage");
    type(LIMIT_LABELS.max_series, "100");
    submit("Add");
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith("metrics"));
    expect(body(add)).toEqual({
      ...ID,
      name: "metrics",
      engine: "promql",
      host: "metrics.example.com",
      secure: true,
      credential: "token-value",
      promql: {
        ...PROMQL,
        enforced_matchers: [
          { label: "tenant", op: "=", value: "a" },
          { label: "env", op: "=~", value: "prod|stage" },
        ],
      },
      limits: { ...LIMIT_DEFAULTS, max_series: 100 },
    });
  });

  // Fails when basic auth sends no login, or auth none still asks for a credential.
  it("asks for a login with basic auth and for no credential with none", async () => {
    add.mockResolvedValue(promqlRow());
    dialog();
    await choose("Engine", "promql");
    await choose("Auth", "basic");
    type("Name", "metrics");
    type("Host", "metrics.example.com");
    type("Login", "reader");
    type("Credential", "pw");
    submit("Add");
    await waitFor(() => expect(add).toHaveBeenCalledTimes(1));
    expect(body(add)).toMatchObject({
      login: "reader",
      credential: "pw",
      promql: { auth: "basic" },
    });
    await choose("Auth", "none");
    expect(screen.queryByLabelText("Credential")).toBeNull();
    expect(screen.queryByLabelText("Login")).toBeNull();
    submit("Add");
    await waitFor(() => expect(add).toHaveBeenCalledTimes(2));
    expect(body(add)).not.toHaveProperty("credential");
    expect(body(add)).not.toHaveProperty("login");
  });

  // Fails when a matcher the server refuses is sent.
  it("shows a bad matcher label at its field and sends nothing", async () => {
    dialog();
    await choose("Engine", "promql");
    type("Name", "metrics");
    type("Host", "metrics.example.com");
    type("Credential", "token-value");
    await userEvent.click(screen.getByRole("button", { name: "Add matcher" }));
    type("Matcher 1 label", "__name__");
    submit("Add");
    expect(await screen.findByText("A matcher cannot name __name__")).toBeInTheDocument();
    type("Matcher 1 label", "1tenant");
    expect(await screen.findByText("Use a label name")).toBeInTheDocument();
    expect(add).not.toHaveBeenCalled();
  });

  // Fails when Edit loses the stored options, or a change to the limits alone re-sends
  // `promql` or a table field.
  it("pre-fills its matchers and tenant header, and a limits change sends no promql", async () => {
    add.mockResolvedValue(promqlRow());
    dialog({ mode: "edit", row: promqlRow() });
    expect(screen.getByLabelText("Tenant header")).toHaveValue("X-Scope-OrgID");
    expect(screen.getByLabelText("Tenant value")).toHaveValue("acme");
    expect(screen.getByLabelText("Path prefix")).toHaveValue("/prometheus");
    expect(screen.getByLabelText("Matcher 1 label")).toHaveValue("tenant");
    expect(screen.getByLabelText("Matcher 1 value")).toHaveValue("a");
    expect(screen.getByRole("checkbox", { name: "Ad hoc PromQL" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    type(LIMIT_LABELS.min_step_s, "30");
    submit("Save");
    await waitFor(() => expect(add).toHaveBeenCalledTimes(1));
    expect(body(add)).toEqual({
      ...ID,
      name: "metrics",
      limits: { ...LIMIT_DEFAULTS, min_step_s: 30 },
    });
    type("Matcher 1 value", "b");
    submit("Save");
    await waitFor(() => expect(add).toHaveBeenCalledTimes(2));
    expect(body(add)).toEqual({
      ...ID,
      name: "metrics",
      limits: { ...LIMIT_DEFAULTS, min_step_s: 30 },
      promql: { ...PROMQL, enforced_matchers: [{ label: "tenant", op: "=", value: "b" }] },
    });
  });
});

const WORKER = "83d061b4-2542-4db7-adc0-4b81b3280c08";
const PROFILE = "ab".repeat(32);

const mappedRow = (over: Partial<LiveSourceRow> = {}) =>
  liveRow({
    name: "status",
    engine: "mapped",
    objects: [],
    host: "",
    login: "",
    port: null,
    database: null,
    worker_id: WORKER,
    profile_digest: PROFILE,
    account_profile_digest: null,
    placement_values: ["team-a"],
    ...over,
  });

describe("a mapped live source", () => {
  // Fails when the form asks a mapped source for a host, a credential or a table, which the
  // server refuses for it, or sends one.
  it("takes the source worker and the live profile in place of a host and a credential", async () => {
    add.mockResolvedValue(mappedRow());
    const { onSaved } = dialog();
    await choose("Engine", "mapped");
    for (const gone of ["Host", "Port", "Database", "Login", "Credential", "Table 1"])
      expect(screen.queryByLabelText(gone)).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "Use TLS" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "Ad hoc SQL" })).toBeNull();
    expect(screen.queryByLabelText(LIMIT_LABELS.estimate_max_rows)).toBeNull();
    expect(screen.getByText(MAPPED_LINE)).toBeInTheDocument();
    type("Name", "status");
    type(MAPPED_LABELS.workerId, WORKER);
    type(MAPPED_LABELS.profileDigest, PROFILE);
    type(MAPPED_LABELS.placementValues, "team-a\nteam-b");
    submit("Add");
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith("status"));
    expect(body(add)).toEqual({
      ...ID,
      name: "status",
      engine: "mapped",
      worker_id: WORKER,
      profile_digest: PROFILE,
      placement_values: ["team-a", "team-b"],
    });
  });

  // Fails when a worker id or a digest the server refuses is sent.
  it("shows a bad worker id or digest at its field and sends nothing", async () => {
    dialog();
    await choose("Engine", "mapped");
    type("Name", "status");
    type(MAPPED_LABELS.workerId, "worker-1");
    type(MAPPED_LABELS.profileDigest, PROFILE.toUpperCase());
    submit("Add");
    expect(await screen.findByText("Use the worker's UUID")).toBeInTheDocument();
    expect(screen.getByText("Use the 64 hex characters of the digest")).toBeInTheDocument();
    expect(add).not.toHaveBeenCalled();
  });

  // Fails when Edit loses the stored options, or re-sends one that did not change.
  it("pre-fills its fields, and a change of placement values sends only that field", async () => {
    add.mockResolvedValue(mappedRow());
    dialog({ mode: "edit", row: mappedRow() });
    expect(screen.getByLabelText(MAPPED_LABELS.workerId)).toHaveValue(WORKER);
    expect(screen.getByLabelText(MAPPED_LABELS.profileDigest)).toHaveValue(PROFILE);
    expect(screen.getByLabelText(MAPPED_LABELS.accountProfileDigest)).toHaveValue("");
    expect(screen.getByLabelText(MAPPED_LABELS.placementValues)).toHaveValue("team-a");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    type(MAPPED_LABELS.placementValues, "team-a\nteam-c");
    submit("Save");
    await waitFor(() => expect(add).toHaveBeenCalledTimes(1));
    expect(body(add)).toEqual({ ...ID, name: "status", placement_values: ["team-a", "team-c"] });
  });
});

describe("rotating a credential", () => {
  // Fails when rotate offers a field its op refuses, or sends an unchanged login.
  it("shows only Credential and Login and sends the login only when changed", async () => {
    rotate.mockResolvedValue(liveRow());
    dialog({ mode: "rotate", row: liveRow() });
    expect(screen.queryByLabelText("Host")).toBeNull();
    expect(screen.getByLabelText("Login")).toHaveValue("reader");
    expect(screen.getByText(ROTATE_LOGIN_LINE)).toBeInTheDocument();
    type("Credential", "new-secret");
    submit("Rotate");
    await waitFor(() => expect(rotate).toHaveBeenCalledTimes(1));
    expect(body(rotate)).toEqual({ ...ID, name: "events", credential: "new-secret" });
    type("Login", "reader2");
    type("Credential", "new-secret");
    submit("Rotate");
    await waitFor(() => expect(rotate).toHaveBeenCalledTimes(2));
    expect(body(rotate)).toEqual({ ...ID, name: "events", credential: "new-secret", login: "reader2" });
  });

  it("says the old credential is still in use when the checklist refuses", async () => {
    rotate.mockRejectedValue(CHECKLIST);
    dialog({ mode: "rotate", row: liveRow() });
    type("Credential", "wrong");
    submit("Rotate");
    expect(await screen.findByRole("alert")).toHaveTextContent(OLD_CREDENTIAL_KEPT);
    expect(screen.getByLabelText("Credential")).toHaveValue("");
  });

  // Fails when a rotate refused for the source's tier asks for a tier choice the rotate
  // form does not offer, rather than saying what comes first.
  it("reads the server's words when the source is held for its tier", async () => {
    const words = "A namespace admin adds it again with tier 'staging', or with an override reason, first.";
    rotate.mockRejectedValue(refusal("tier_mismatch", words, { tier: "production", deployment_tier: "staging" }));
    dialog({ mode: "rotate", row: liveRow() });
    type("Credential", "new-secret");
    submit("Rotate");
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
    expect(screen.queryByText(/Choose tier staging/)).toBeNull();
    expect(screen.queryByLabelText(TIER_LABEL)).toBeNull();
  });
});
