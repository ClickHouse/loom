import { describe, expect, it } from "vitest";
import type { LiveCatalogueChange, LiveCheckItem, LiveOpChange } from "../api/live";
import { liveRow } from "../test/liveRows";
import { repositoryText } from "../test/opNames";
import {
  addBody,
  audienceLabel,
  breakerLine,
  catalogueChangeLines,
  catalogueChip,
  catalogueDetailLine,
  catalogueDropWords,
  changedFields,
  choosesMode,
  diffRows,
  emptyForm,
  formOf,
  formProblems,
  portProblem,
  LIMIT_DEFAULTS,
  lineProblem,
  mappedProblems,
  matcherProblem,
  MODE_LINES,
  modeLine,
  paramText,
  postOperations,
  probeLabel,
  probeState,
  stateLine,
  tierReasonField,
  unanswered,
  withEngine,
} from "./liveSources";
import { ApiError } from "./errors";

const DIGEST = "ab".repeat(32);

const failing = (item: number): LiveCheckItem => ({ item, code: `c${item}`, ok: false, sentence: "fails" });

describe("stateLine", () => {
  // Fails when a stale row reads by its check_state, or the two readers get each other's line.
  it("words a stale row whose check passed by who may run Check", () => {
    const row = liveRow({ serving: "stale", check_state: "ready", check_expires_at: "2026-12-02T10:00:00Z" });
    expect(stateLine(row, true)).toMatch(/^Check expired at .+; run Check$/);
    expect(stateLine(row, false)).toMatch(/^Check expired at .+; a namespace admin runs Check$/);
  });

  it("counts the failing checks for an admin and says who sees why to anyone else", () => {
    const admin = liveRow({ serving: "refused", checks: [failing(1), failing(2), { ...failing(3), ok: true }] });
    expect(stateLine(admin, true)).toBe("Refused: 2 checks fail");
    expect(stateLine(liveRow({ serving: "refused", checks: null }), false)).toBe(
      "Not serving: its checks failed; a namespace admin sees why",
    );
  });

  // Fails when a source moved to another target reads as a new one, or a new one as moved.
  it("tells a moved source from a new one", () => {
    const moved = liveRow({ serving: "pending", pending_spec: DIGEST, active_spec: DIGEST });
    expect(stateLine(moved, true)).toBe(
      `The connection changed; approve spec ${DIGEST.slice(0, 12)} again to run its check on the new target`,
    );
    expect(stateLine(liveRow({ serving: "pending", pending_spec: "", active_spec: "" }), true)).toBe(
      "Waiting for an approved spec",
    );
    expect(stateLine(liveRow({ serving: "ready" }), false)).toBe("Ready");
  });

  // Fails when a source held for its tier reads Ready, which the broker never serves, its
  // line leaves out either tier, or a reader below namespace admin is told to set the
  // tier, which only a namespace admin may.
  it("says a source held for its tier is not serving, whatever its checks say", () => {
    const held = liveRow({
      serving: "ready",
      tier: "production",
      tier_check: { state: "mismatch", tier: "production", deployment_tier: "staging" },
    });
    expect(stateLine(held, true)).toBe(
      "Not serving: tier production does not match this staging deployment. Set the tier, or have a namespace admin record an override reason.",
    );
    expect(stateLine(held, false)).toBe(
      "Not serving: tier production does not match this staging deployment; a namespace admin sets its tier",
    );
    const matched = liveRow({ tier_check: { state: "inherited", tier: "staging", deployment_tier: "staging" } });
    expect(stateLine(matched, false)).toBe("Ready");
  });
});

describe("the tier fields", () => {
  // Fails when an Edit sends a tier it did not change, or sends the deployment's as
  // anything but "", or a first add sends a tier it was not given.
  it("sends a tier only when it changed, the deployment's as an empty tier", () => {
    const tiered = liveRow({ tier: "production" });
    expect(changedFields(tiered, formOf(tiered))).toEqual({});
    expect(changedFields(tiered, { ...formOf(tiered), tier: "inherit" })).toEqual({ tier: "" });
    expect(changedFields(liveRow(), { ...formOf(liveRow()), tier: "staging" })).toEqual({ tier: "staging" });
    const form = { ...emptyForm(), name: "events", host: "db.example.com", login: "reader" };
    expect(addBody(form)).not.toHaveProperty("tier");
    expect(addBody({ ...form, tier: "development" })).toMatchObject({ tier: "development" });
    expect(addBody({ ...emptyForm("promql"), name: "m", host: "m.example.com", tier: "staging" })).toMatchObject({
      tier: "staging",
    });
  });

  // Fails when a reason left from another tier is sent, or a blank one is.
  it("sends the trimmed reason only while the field asks for one", () => {
    const form = { ...emptyForm(), tierReason: "  why  " };
    expect(tierReasonField(form, true)).toEqual({ tier_override_reason: "why" });
    expect(tierReasonField(form, false)).toEqual({});
    expect(tierReasonField({ ...form, tierReason: "   " }, true)).toEqual({});
  });
});

describe("breakerLine", () => {
  it("words each breaker as Health → Sources does", () => {
    expect(breakerLine(liveRow({ breaker: "closed", outcomes_24h: {} }))).toEqual({ words: "Closed", since: null });
    expect(breakerLine(liveRow({ breaker: "half_open", outcomes_24h: {} }))).toEqual({
      words: "Half open",
      since: null,
    });
    const open = breakerLine(liveRow({ breaker: "open", opened_at: "2026-12-01T10:00:00Z", outcomes_24h: {} }));
    expect(open).toEqual({ words: "Open", since: "2026-12-01T10:00:00Z" });
    expect(breakerLine(liveRow({ breaker: null }))).toBeNull();
  });
});

describe("probe labels", () => {
  it("reads a code's own label, else its class's, else the code", () => {
    expect(probeLabel("upstream_error:columns_mismatch")).toBe("Columns differ from the spec");
    expect(probeLabel("upstream_error:other")).toBe("Upstream error");
    expect(probeLabel("something_new")).toBe("something_new");
    // An inherited key is no label.
    expect(probeLabel("constructor")).toBe("constructor");
  });

  it("keeps the stored code beside a failing probe's label", () => {
    const op = { probe_state: "failing" as const, probed_at: "2026-12-01T10:00:00Z", probe_reason: "deadline" };
    expect(probeState(op)).toEqual({ text: "Timed out", since: "2026-12-01T10:00:00Z", code: "deadline" });
    expect(probeState({ ...op, probe_state: "unknown" }).text).toBe("not probed yet");
    expect(probeState({ ...op, probe_state: "ok" }).text).toBe("ok");
  });
});

describe("paramText", () => {
  it("words each parameter type", () => {
    expect(paramText({ name: "service", type: "string", required: true, max_length: 128 })).toBe(
      "service: string, required, at most 128 chars",
    );
    expect(paramText({ name: "n", type: "int", min: 1, max: 10 })).toBe("n: int, 1 to 10");
    expect(paramText({ name: "n", type: "float", min: 0 })).toBe("n: float, at least 0");
    expect(paramText({ name: "level", type: "enum", values: ["info", "error"] })).toBe(
      "level: enum, one of info, error",
    );
    expect(paramText({ name: "window", type: "time_range", required: true, max_range_s: 3600 })).toBe(
      "window: time_range, required, range at most 3600 s",
    );
  });
});

describe("audienceLabel", () => {
  it("words each audience entry, never as JSON", () => {
    expect(audienceLabel([])).toBe("Every reader of this namespace");
    expect(audienceLabel(["role:writer"])).toBe("Writers and admins");
    expect(audienceLabel(["role:admin"])).toBe("Admins");
    expect(audienceLabel(["subject:u1"])).toBe("Subject u1");
    expect(audienceLabel(["role:admin", "subject:u1"])).toBe("Admins; Subject u1");
  });
});

describe("diffRows", () => {
  const changed: LiveOpChange = {
    id: "errors_by_service",
    change: "changed",
    fields: ["params", "sql", "audience", "id"],
    before: { audience: ["role:admin"], sql: "SELECT 1", params: [] },
    after: { audience: [], sql: "SELECT 2", params: [{ name: "service" }] },
    widens_audience: true,
  };
  const added: LiveOpChange = {
    id: "top_errors",
    change: "added",
    fields: ["id", "audience", "sql"],
    before: null,
    after: { audience: ["role:writer"], sql: "SELECT 3" },
    widens_audience: false,
  };

  // Fails when a reader meets the parameters before who may run the operation and what it runs.
  it("puts the audience and the statement first", () => {
    const [block] = diffRows({ changes: [changed] });
    expect(block.fields.map((f) => f.field)).toEqual(["audience", "sql", "params"]);
    expect(block.fields[0]).toEqual({
      field: "audience",
      before: "Admins",
      after: "Every reader of this namespace",
      statement: false,
    });
    expect(block.fields[1]).toMatchObject({ before: "SELECT 1", after: "SELECT 2", statement: true });
    expect(block.widens).toBe(true);
  });

  it("shows an added operation's audience and marks no widening on it", () => {
    const [block] = diffRows({ changes: [{ ...added, widens_audience: true }] });
    expect(block.change).toBe("added");
    expect(block.widens).toBe(false);
    expect(block.fields[0]).toMatchObject({ field: "audience", before: null, after: "Writers and admins" });
  });

  it("shows a PromQL template as a statement, right after the audience, then its query kind", () => {
    const promql = {
      ...changed,
      fields: ["params", "query", "promql"],
      before: { promql: "up", query: "range" },
      after: { promql: 'up{a="b"}', query: "instant" },
    };
    const [block] = diffRows({ changes: [promql] });
    expect(block.fields.map((f) => f.field)).toEqual(["promql", "query", "params"]);
    expect(block.fields[0]).toMatchObject({ before: "up", after: 'up{a="b"}', statement: true });
  });

  it("cuts a long value", () => {
    const long = { ...changed, fields: ["columns"], before: { columns: "x".repeat(500) }, after: { columns: [] } };
    const [block] = diffRows({ changes: [long] });
    expect(block.fields[0].before?.length).toBe(200);
  });
});

describe("entity catalogues", () => {
  const declaration = {
    operation: "accounts",
    entity_kind: "instance",
    columns: { key: "id", names: ["name"], aliases: [], match_keys: {}, attributes: { region: "region" } },
    partition_column: null,
    identity_attributes: ["region"],
  };

  it("words each state as its chip, and a state it does not know as it is", () => {
    const states = ["awaiting_approval", "first_run", "fresh", "held", "stale", "removed", "paused"];
    expect(states.map(catalogueChip)).toEqual([
      "Awaiting approval",
      "First run pending",
      "Fresh",
      "Held",
      "Stale",
      "Removed",
      "paused",
    ]);
  });

  it("names what a catalogue reads, with one partition when it declares no partition column", () => {
    const columns = { key: "id", names: ["name", "title"], aliases: [], match_keys: {}, attributes: { tier: "tier" } };
    expect(catalogueDetailLine({ columns, partition_column: "region" })).toBe(
      "Key id · names name, title · attributes tier=tier · partition column region",
    );
    expect(catalogueDetailLine({ columns: { ...columns, names: [], attributes: {} }, partition_column: "" })).toBe(
      "Key id · no names · no attributes · one partition",
    );
    expect(catalogueDetailLine({ columns: null, partition_column: "" })).toBeNull();
  });

  // Fails when the card shows a bare reason code where it names what a run left out.
  it("words each reason a run left records out for, and a reason it does not know as it is", () => {
    expect(catalogueDropWords({ duplicate_key: 3, foreign_origin: 1200, person_excluded: 1, later_reason: 2 })).toBe(
      "repeated keys 3, keys another source owns 1,200, erased people 1, later_reason 2",
    );
    expect(catalogueDropWords({})).toBe("");
    expect(catalogueDropWords(undefined)).toBe("");
  });

  // Fails when an approval could add, change or remove a catalogue its reader never saw.
  it("words an added, a changed and a removed catalogue", () => {
    const changes: LiveCatalogueChange[] = [
      { operation: "accounts", change: "added", fields: Object.keys(declaration), before: null, after: declaration },
      {
        operation: "hosts",
        change: "changed",
        fields: ["partition_column"],
        before: { partition_column: "region" },
        after: { partition_column: "zone" },
      },
      {
        operation: "teams",
        change: "removed",
        fields: [],
        before: { ...declaration, entity_kind: "team" },
        after: null,
      },
    ];
    expect(catalogueChangeLines(changes)).toEqual([
      {
        operation: "accounts",
        line: "New catalogue: accounts -> instance · key id · names name · attributes region=region · one partition",
        fields: [],
      },
      { operation: "hosts", line: "Changed catalogue: hosts", fields: ["partition_column: region -> zone"] },
      { operation: "teams", line: "Removed catalogue: teams -> team", fields: [] },
    ]);
    expect(catalogueChangeLines(undefined)).toEqual([]);
  });

  it("cuts a long value of a changed catalogue and marks a side without one", () => {
    const [block] = catalogueChangeLines([
      {
        operation: "hosts",
        change: "changed",
        fields: ["columns", "partition_column"],
        before: { columns: { key: "x".repeat(500) }, partition_column: null },
        after: { columns: { key: "id" }, partition_column: "zone" },
      },
    ]);
    expect(block.fields[0].length).toBeLessThan(230);
    expect(block.fields[0]).toContain("…");
    expect(block.fields[1]).toBe("partition_column: - -> zone");
  });
});

describe("lineProblem", () => {
  it("accepts each line shape on a table among the objects", () => {
    const objects = ["db.events"];
    expect(lineProblem("object", "db.events", [])).toBeNull();
    expect(lineProblem("value_column", "db.events.service", objects)).toBeNull();
    expect(lineProblem("filter", "db.events: day", objects)).toBeNull();
  });

  it("refuses a bad shape and a table not among the objects", () => {
    expect(lineProblem("object", "events", [])).toBe("Use db.table");
    expect(lineProblem("value_column", "events.service", ["db.events"])).toBe("Use db.table.column");
    expect(lineProblem("filter", "db.other: day", ["db.events"])).toBe("db.other is not one of this source's tables");
    expect(lineProblem("filter", "db.events day", ["db.events"])).toBe("Use db.table: column");
  });

  it("checks value columns and filters against the tables read, not the attest-only ones", () => {
    const form = {
      ...emptyForm(),
      objects: [
        { table: "db.events", attested: true, attestOnly: false },
        { table: "db.raw", attested: true, attestOnly: true },
      ],
      valueColumns: "db.raw.level",
      requiredFilters: "db.events: day",
    };
    expect(formProblems(form)).toEqual({
      port: null,
      objects: [null, null],
      valueColumns: "db.raw is not one of this source's tables",
      filters: null,
      matchers: [],
    });
  });

  // Fails when a matcher the server refuses passes, or an empty new line is flagged.
  it("checks a PromQL form's matchers and no table line", () => {
    expect(matcherProblem({ label: "tenant", op: "=", value: "a" })).toBeNull();
    expect(matcherProblem({ label: "__name__", op: "=", value: "up" })).toBe("A matcher cannot name __name__");
    expect(matcherProblem({ label: "a-b", op: "=", value: "x" })).toBe("Use a label name");
    const form = emptyForm("promql");
    form.promql.enforced_matchers = [
      { label: "", op: "=", value: "" },
      { label: "9x", op: "=", value: "v" },
    ];
    expect(formProblems(form)).toEqual({
      port: null,
      objects: [],
      valueColumns: null,
      filters: null,
      matchers: [null, "Use a label name"],
    });
  });
});

describe("withEngine", () => {
  // Fails when a switch to Postgres keeps a field the server refuses for it.
  it("keeps what both engines take and empties ClickHouse's own fields", () => {
    const form = {
      ...emptyForm(),
      name: "orders",
      host: "db.example.com",
      port: "8123",
      login: "reader",
      objects: [
        { table: "app.orders", attested: true, attestOnly: false },
        { table: "app.raw", attested: true, attestOnly: true },
      ],
      replicaHosts: "db2.example.com",
      requiredFilters: "app.orders: day",
      valueColumns: "app.orders.state",
    };
    expect(withEngine(form, "postgres")).toEqual({
      ...form,
      engine: "postgres",
      port: "",
      objects: [{ table: "app.orders", attested: false, attestOnly: false }],
      replicaHosts: "",
      requiredFilters: "",
      valueColumns: "",
    });
    expect(
      formProblems({ ...emptyForm("postgres"), objects: [{ table: "orders", attested: false, attestOnly: false }] }),
    ).toMatchObject({ objects: ["Use schema.table"] });
  });
});

describe("engine modes", () => {
  it("offers no mode choice for an engine with one mode or none", () => {
    expect(choosesMode("clickhouse")).toBe(false);
    expect(choosesMode("promql")).toBe(false);
    expect(choosesMode("mapped")).toBe(true);
  });
});

describe("modeLine", () => {
  // Fails when an operation's mode is not worded, or a server a release behind, which sends
  // none, reads as anything but the service.
  it("words each credential mode and an attested POST", () => {
    expect(modeLine({ credential_mode: "service" })).toBe("The source's service credential");
    expect(modeLine({ credential_mode: "connected" })).toBe("Each person's own account");
    expect(modeLine({ credential_mode: "obo" })).toBe("Each person's own account, also for an agent acting for them");
    expect(modeLine({ credential_mode: "none" })).toBe("No credential");
    expect(modeLine({})).toBe(MODE_LINES.service);
    expect(modeLine({ credential_mode: "none", attested: true })).toBe("No credential; POST attested as a read");
  });
});

describe("postOperations", () => {
  it("names a mapped spec's POST operations and nothing of other text", () => {
    const spec = {
      live_ops: [
        { name: "find_incidents", call: { method: "POST", path: ["v1", "search"] } },
        { name: "service_status", call: { path: ["v1", "status"] } },
        { name: "tool", call: null },
      ],
    };
    expect(postOperations(JSON.stringify(spec))).toEqual(["find_incidents"]);
    expect(postOperations('{"operations": []}')).toEqual([]);
    expect(postOperations("{")).toEqual([]);
    expect(postOperations("null")).toEqual([]);
  });
});

describe("a mapped source's form", () => {
  const WORKER = "83d061b4-2542-4db7-adc0-4b81b3280c08";
  const mapped = liveRow({
    name: "status",
    engine: "mapped",
    host: "",
    login: "",
    port: null,
    database: null,
    objects: [],
    worker_id: WORKER,
    profile_digest: DIGEST,
    account_profile_digest: null,
    placement_values: ["team-a"],
  });

  it("adds with the worker and the profile, and no database field", () => {
    const form = { ...emptyForm("mapped"), name: "status", workerId: WORKER, profileDigest: DIGEST, host: "h" };
    expect(addBody(form)).toEqual({ name: "status", engine: "mapped", worker_id: WORKER, profile_digest: DIGEST });
    form.accountProfileDigest = "cd".repeat(32);
    form.placementValues = "team-a\n\nteam-b";
    expect(addBody(form)).toMatchObject({
      account_profile_digest: "cd".repeat(32),
      placement_values: ["team-a", "team-b"],
    });
  });

  // Fails when an Edit of a mapped source re-sends what did not change or a field the
  // engine refuses.
  it("sends only the mapped fields that changed", () => {
    const form = formOf(mapped);
    expect(form).toMatchObject({ workerId: WORKER, profileDigest: DIGEST, placementValues: "team-a" });
    expect(changedFields(mapped, form)).toEqual({});
    expect(changedFields(mapped, { ...form, placementValues: "team-a\nteam-b", adHocSql: true })).toEqual({
      placement_values: ["team-a", "team-b"],
    });
    expect(changedFields(mapped, { ...form, accountProfileDigest: "cd".repeat(32) })).toEqual({
      account_profile_digest: "cd".repeat(32),
    });
  });

  // Fails when a mapped source's tier, which the server holds it by as any source's, is
  // left out of its first add or of an Edit that changed it.
  it("sends the tier like any source's", () => {
    const form = { ...emptyForm("mapped"), name: "status", workerId: WORKER, profileDigest: DIGEST };
    expect(addBody({ ...form, tier: "staging" })).toMatchObject({ tier: "staging" });
    expect(changedFields(mapped, { ...formOf(mapped), tier: "production" })).toEqual({ tier: "production" });
  });

  it("checks the worker id and each digest as the server does", () => {
    expect(mappedProblems({ ...emptyForm("mapped"), workerId: WORKER, profileDigest: DIGEST })).toEqual({
      workerId: null,
      profileDigest: null,
      accountProfileDigest: null,
      placementValues: null,
    });
    expect(
      mappedProblems({ ...emptyForm("mapped"), workerId: "w-1", profileDigest: "AB", accountProfileDigest: "x" }),
    ).toEqual({
      workerId: "Use the worker's UUID",
      profileDigest: "Use the 64 hex characters of the digest",
      accountProfileDigest: "Use the 64 hex characters of the digest",
      placementValues: null,
    });
  });
});

describe("changedFields", () => {
  const row = liveRow();

  it("sends nothing for an unchanged form, whatever order its lists come in", () => {
    expect(changedFields(row, formOf(row))).toEqual({});
    const many = liveRow({ objects: ["a.b", "a.c"], attested_objects: ["a.c", "a.b"] });
    expect(changedFields(many, formOf(many))).toEqual({});
  });

  it("sends every limit when one changes", () => {
    const form = formOf(row);
    form.limits = { ...form.limits, max_execution_s: "20" };
    expect(changedFields(row, form)).toEqual({ limits: { ...LIMIT_DEFAULTS, max_execution_s: 20 } });
  });

  it("sends a cleared Port or Database as null", () => {
    expect(changedFields(row, { ...formOf(row), port: "" })).toEqual({ port: null });
    expect(changedFields(row, { ...formOf(row), database: "" })).toEqual({ database: null });
  });

  it("never sends the ad hoc switch the caller cannot turn, nor a blank credential", () => {
    const off = liveRow({ ad_hoc_sql_off: "deployment" });
    expect(changedFields(off, { ...formOf(off), adHocSql: true })).toEqual({});
    expect(changedFields(row, { ...formOf(row), adHocSql: true })).toEqual({ ad_hoc_sql: true });
    expect(changedFields(row, { ...formOf(row), credential: "" })).not.toHaveProperty("credential");
    expect(changedFields(row, { ...formOf(row), credential: "s" })).toEqual({ credential: "s" });
  });

  // Fails when an Edit sends a field the other engine refuses.
  it("sends each engine's own fields alone", () => {
    expect(changedFields(row, formOf(row))).not.toHaveProperty("promql");
    const promql = liveRow({
      engine: "promql",
      objects: [],
      database: null,
      promql: {
        path_prefix: "",
        auth: "bearer",
        tenant_header: "",
        tenant_value: "",
        enforced_matchers: [],
      },
    });
    const form = { ...formOf(promql), database: "other", replicaHosts: "r.example.com" };
    expect(changedFields(promql, form)).toEqual({});
    form.promql = { ...form.promql, tenant_header: "X-Tenant", tenant_value: "acme" };
    expect(changedFields(promql, form)).toEqual({
      promql: {
        path_prefix: "",
        auth: "bearer",
        tenant_header: "X-Tenant",
        tenant_value: "acme",
        enforced_matchers: [],
      },
    });
  });

  it("sends an attestation with the objects only when the rows changed", () => {
    const form = formOf(row);
    form.objects = [{ ...form.objects[0], attested: true }];
    expect(changedFields(row, form)).toEqual({ attested_objects: ["analytics.events"] });
  });
});

describe("addBody", () => {
  // Fails when an empty field is sent and stored as empty instead of the engine default.
  it("leaves out each empty field", () => {
    const form = { ...emptyForm(), name: "events", host: "db.example.com", login: "reader", credential: "s" };
    form.objects = [{ table: "analytics.events", attested: false, attestOnly: false }];
    expect(addBody(form)).toEqual({
      name: "events",
      engine: "clickhouse",
      host: "db.example.com",
      secure: true,
      login: "reader",
      credential: "s",
      objects: ["analytics.events"],
    });
    expect(addBody({ ...form, credential: "" })).not.toHaveProperty("credential");
  });
});

describe("portProblem", () => {
  // Fails when a mistyped Port passes, which the browser sends as null and the server
  // stores as the engine default.
  it("takes an empty Port or a port number, and nothing else", () => {
    for (const ok of ["", " ", "1", "8443", "65535"]) expect(portProblem(ok)).toBeNull();
    for (const bad of ["84a3", "0", "65536", "-1", "8443.5", "1e3"]) expect(portProblem(bad)).toBe("Use a port number");
  });

  // Fails when a PromQL add sends a table, a database or a credential its auth refuses.
  it("sends a PromQL source's options and no table field", () => {
    const form = {
      ...emptyForm("promql"),
      name: "metrics",
      host: "m.example.com",
      login: "x",
      credential: "t",
    };
    expect(addBody(form)).toEqual({
      name: "metrics",
      engine: "promql",
      host: "m.example.com",
      secure: true,
      credential: "t",
      promql: {
        path_prefix: "",
        auth: "bearer",
        tenant_header: "",
        tenant_value: "",
        enforced_matchers: [],
      },
    });
    form.promql = { ...form.promql, auth: "none" };
    expect(addBody(form)).not.toHaveProperty("credential");
    expect(addBody(form)).not.toHaveProperty("login");
  });
});

describe("unanswered", () => {
  it("is a call that ended with no answer, never a refusal", () => {
    expect(unanswered(new DOMException("x", "AbortError"))).toBe(true);
    expect(unanswered(new DOMException("x", "TimeoutError"))).toBe(true);
    expect(unanswered(new TypeError("Failed to fetch"))).toBe(true);
    expect(unanswered(new ApiError({ status: 422, code: "VALIDATION_FAILED" }))).toBe(false);
    expect(unanswered(new Error("other"))).toBe(false);
  });
});

describe("the module", () => {
  // The tab words a leg outcome only through Health → Sources' `outcomeSummary`.
  it("declares no outcome words of its own", async () => {
    const text = await repositoryText("frontend", "src/lib/liveSources.ts");
    expect(text).not.toBeNull();
    expect(text).not.toMatch(/searched|breaker_open|rate_limited/);
  });
});
