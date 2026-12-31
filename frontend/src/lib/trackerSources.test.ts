import { describe, expect, it } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { joinState } from "./joinActions";
import {
  advancedSpecFields,
  advancedText,
  audienceOf,
  canAdminister,
  healthLines,
  keptLine,
  keptSpecFields,
  loomAddBody,
  readNamespaceChoices,
  sourceFormProblems,
  storeLine,
  storeSpecBody,
  switchedLine,
  trackerStatus,
  contractRows,
  danglingLine,
  FEED_ERROR_TEXT,
  feedErrorText,
  feedProviderLabel,
  feedUnfilled,
  trackerVerbs,
  freshnessOf,
  idBasisLine,
  mappingProblems,
  namespaceLabel,
  namespaceState,
  notProvidedRows,
  operatorOwned,
  samplesLine,
  sortSources,
  templatesLine,
  type TemplateReadiness,
  type TrackerContractReport,
  type TrackerSource,
  type TrackerSourceCheckResult,
  type TrackerSourceNamespace,
} from "./trackerSources";

// A tracker namespace's standing is the BranchChip rule with `member_role` /
// `pending_role` in place of `my_status`, and a namespace the leader has not registered
// yet is joinable by nobody.

function ns(over: Partial<TrackerSourceNamespace> = {}): TrackerSourceNamespace {
  return {
    namespace: "tracker-x",
    kind: "tracker",
    visibility: "private",
    repos: ["ClickHouse/ClickHouse"],
    classification: "standard",
    join_policy: "open",
    registered: true,
    member_role: "",
    pending_role: "",
    ...over,
  };
}

function source(over: Partial<TrackerSource> = {}): TrackerSource {
  return {
    name: "qa",
    host: "qa.example",
    port: 9440,
    database: "qa_intelligence",
    configured: true,
    contract: { ok: true, summary: "", checked_at: "2026-09-16T17:27:00Z", optional_present: [], features: {} },
    breaker: { state: "CLOSED", consecutive_failures: 0 },
    freshness: {},
    namespaces: [ns()],
    origin: "config",
    ...over,
  };
}

describe("namespaceState: member / pending / open / approval / closed × classification", () => {
  const roles = ["viewer", "writer", "admin"] as const;
  const classes = ["standard", "restricted"] as const;
  for (const c of classes) {
    for (const r of roles) {
      it(`a ${r} grant on a ${c} namespace is member whatever the rule`, () => {
        for (const p of ["open", "approval", "closed"] as const) {
          expect(namespaceState(ns({ classification: c, member_role: r, join_policy: p }))).toBe("member");
        }
      });
    }
    it(`a pending request on a ${c} namespace is pending, and a member with a pending elevation stays member`, () => {
      expect(namespaceState(ns({ classification: c, pending_role: "viewer", join_policy: "approval" }))).toBe(
        "pending",
      );
      expect(namespaceState(ns({ classification: c, member_role: "viewer", pending_role: "admin" }))).toBe("member");
    });
    it(`no grant on a ${c} namespace follows the rule: open → open, approval → approval, closed → closed`, () => {
      expect(namespaceState(ns({ classification: c, join_policy: "open" }))).toBe("open");
      expect(namespaceState(ns({ classification: c, join_policy: "approval" }))).toBe("approval");
      expect(namespaceState(ns({ classification: c, join_policy: "closed" }))).toBe("closed");
    });
  }
  it("a delegated token joins through its creator off a restricted namespace: closed there, the rule elsewhere", () => {
    for (const p of ["open", "approval", "closed"] as const) {
      expect(namespaceState(ns({ classification: "standard", join_policy: p }), true)).toBe("closed");
    }
    expect(namespaceState(ns({ classification: "restricted", join_policy: "approval" }), true)).toBe("approval");
    expect(namespaceState(ns({ classification: "standard", held_role: "viewer" }), true)).toBe("member");
    expect(namespaceState(ns({ classification: "standard", pending_role: "viewer" }), true)).toBe("pending");
  });
  it("the held role decides membership, an own grant included; a server without the field reads member_role", () => {
    expect(namespaceState(ns({ held_role: "viewer", join_policy: "open" }))).toBe("member");
    // A delegated token's own grant its gate never reads: held, which no join changes.
    expect(namespaceState(ns({ member_role: "viewer", held_role: "", join_policy: "open" }))).toBe("held");
    expect(namespaceState(ns({ member_role: "viewer", held_role: "", pending_role: "admin" }))).toBe("pending");
    expect(namespaceState(ns({ member_role: "viewer", join_policy: "open" }))).toBe("member");
    expect(namespaceState(ns({ join_policy: "open" }))).toBe("open");
  });
  it("an unregistered namespace is registering, even with a rule that would be open", () => {
    expect(namespaceState(ns({ registered: false, join_policy: "open" }))).toBe("registering");
  });
  it("is the same rule the Repositories page uses for a branch", () => {
    expect(joinState({ member: true, pending: false, join_policy: "closed" })).toBe("member");
    expect(joinState({ member: false, pending: true, join_policy: "open" })).toBe("pending");
    expect(joinState({ member: false, pending: false, join_policy: "open" })).toBe("open");
    expect(joinState({ member: false, pending: false, join_policy: "approval" })).toBe("approval");
    expect(joinState({ member: false, pending: false, join_policy: "closed" })).toBe("closed");
    expect(joinState({ member: false, pending: false })).toBe("approval");
  });
});

describe("sortSources, freshnessOf, namespaceLabel, canAdminister", () => {
  it("sorts sources you read first, then instantly joinable, then by name", () => {
    const read = source({ name: "z-read", namespaces: [ns({ member_role: "viewer" })] });
    const open = source({ name: "m-open", namespaces: [ns()] });
    const locked = source({
      name: "a-locked",
      namespaces: [ns({ join_policy: "approval", classification: "restricted" })],
    });
    expect(sortSources([locked, open, read]).map((s) => s.name)).toEqual(["z-read", "m-open", "a-locked"]);
  });
  it("freshness is the counts when present and null on {}", () => {
    expect(freshnessOf(source())).toBeNull();
    expect(
      freshnessOf(source({ freshness: { issues: 22579, prs: 65328, last_refresh_at: "2026-09-16 17:24:59" } })),
    ).toEqual({ issues: 22579, prs: 65328, last_refresh_at: "2026-09-16 17:24:59" });
  });
  it("labels a namespace by name and repos", () => {
    expect(namespaceLabel(ns())).toBe("tracker-x (ClickHouse/ClickHouse)");
    expect(namespaceLabel(ns({ repos: [] }))).toBe("tracker-x");
  });
  it("only a registry source is not operator-owned", () => {
    expect(operatorOwned(source({ origin: "config" }))).toBe(true);
    expect(operatorOwned(source({ origin: "registry" }))).toBe(false);
  });
  it("the admin menu needs a registry source, an admin grant AND the write ops on the server", () => {
    const s = source({ origin: "registry", namespaces: [ns({ member_role: "admin" })] });
    expect(canAdminister(s, false)).toBe(false);
    expect(canAdminister(s, true)).toBe(true);
    expect(canAdminister(source({ origin: "registry", namespaces: [ns({ member_role: "viewer" })] }), true)).toBe(
      false,
    );
    expect(canAdminister(source({ origin: "config", namespaces: [ns({ member_role: "admin" })] }), true)).toBe(false);
    expect(canAdminister(source({ namespaces: [ns({ member_role: "admin" })] }), true)).toBe(false);
  });
});

describe("what fills a source", () => {
  const empty = { issues: 0, prs: 0, last_refresh_at: "" };
  const run = { provider: "github", last_run_at: "2026-09-16T17:27:00+00:00", ok: true, error: "" };

  it("is unfilled only with no reported run, zero issues and zero pull requests, read through Loom's views", () => {
    expect(feedUnfilled(source({ feed: null, freshness: empty }))).toBe(true);
    expect(feedUnfilled(source({ feed: null, freshness: empty, mode: "views" }))).toBe(true);
    // A release behind, or an unread report: not known, so no warning.
    expect(feedUnfilled(source({ freshness: empty }))).toBe(false);
    // A run was reported, whether it succeeded or failed.
    expect(feedUnfilled(source({ feed: run, freshness: empty }))).toBe(false);
    expect(feedUnfilled(source({ feed: { ...run, ok: false, error: "provider" }, freshness: empty }))).toBe(false);
    // The team's own job filled it.
    expect(feedUnfilled(source({ feed: null, freshness: { ...empty, issues: 1 } }))).toBe(false);
    expect(feedUnfilled(source({ feed: null, freshness: { ...empty, prs: 1 } }))).toBe(false);
    // The counts were not read.
    expect(feedUnfilled(source({ feed: null, freshness: {} }))).toBe(false);
    // A feed cannot write a mapped source.
    expect(feedUnfilled(source({ feed: null, freshness: empty, mode: "mapping" }))).toBe(false);
  });

  it("names the provider as a person writes it", () => {
    expect(feedProviderLabel("github")).toBe("GitHub");
    expect(feedProviderLabel("linear")).toBe("Linear");
    expect(feedProviderLabel("")).toBe("Not reported");
    expect(feedProviderLabel("gitlab")).toBe("gitlab");
    // A name of an Object member is a provider this build does not know, shown as sent.
    expect(feedProviderLabel("constructor")).toBe("constructor");
  });

  it("has a sentence for each code, and falls back for one it does not hold", () => {
    const codes = ["credential", "provider", "capacity", "refused", "timeout", "internal"];
    expect(Object.keys(FEED_ERROR_TEXT).sort()).toEqual([...codes].sort());
    for (const code of codes) {
      expect(feedErrorText(code)).toBe(FEED_ERROR_TEXT[code]);
      expect(feedErrorText(code)).toMatch(/\.$/);
    }
    // "token or key" holds for a GitHub token, a GitHub application key and a Linear API key.
    expect(feedErrorText("credential")).toBe(
      "The provider refused the feed's credential. Give the feed a valid token or key.",
    );
    expect(feedErrorText("quota")).toBe("The feed failed (quota).");
    expect(feedErrorText("")).toBe("The feed failed.");
    // A code named like an Object member is still an unknown code.
    expect(feedErrorText("toString")).toBe("The feed failed (toString).");
  });
});

describe("trackerVerbs", () => {
  const pub = ns({ namespace: "tracker-pub", member_role: "admin" });
  const priv = ns({ namespace: "tracker-priv", classification: "restricted", member_role: "admin" });
  const writer = { org: "dev", roles: ["writer"] };
  const admin = { org: "dev", roles: ["admin"] };

  it("a writer session holding the grants manages a public tracker", () => {
    expect(trackerVerbs(source({ namespaces: [pub] }), "dev", writer)).toEqual({
      manage: true,
      reason: "",
      audience: [],
    });
  });
  it("a private namespace needs an admin-role token of the org, whatever the grant", () => {
    const mixed = source({ namespaces: [pub, priv] });
    const v = trackerVerbs(mixed, "dev", writer);
    expect(v.manage).toBe(false);
    expect(v.reason).toMatch(/admin-role token of this org/);
    expect(trackerVerbs(mixed, "dev", admin)).toEqual({ manage: true, reason: "", audience: ["tracker-priv"] });
    expect(trackerVerbs(mixed, "dev", { org: "other", roles: ["admin"] }).manage).toBe(false);
    expect(trackerVerbs(mixed, "dev", null).manage).toBe(false);
  });
  it("an admin role read through the creator manages a public tracker, as the server's gate admits it", () => {
    const inherited = ns({ namespace: "tracker-pub", held_role: "admin" });
    expect(trackerVerbs(source({ namespaces: [inherited] }), "clickhouse", null).manage).toBe(true);
    expect(canAdminister(source({ origin: "registry", namespaces: [inherited] }), true)).toBe(true);
    expect(canAdminister(source({ origin: "registry", namespaces: [ns({ held_role: "viewer" })] }), true)).toBe(false);
  });
  it("managing needs every namespace, public ones too", () => {
    const notPub = ns({ namespace: "tracker-pub2", member_role: "viewer" });
    for (const token of [admin, writer]) {
      const v = trackerVerbs(source({ namespaces: [pub, notPub, priv] }), "dev", token);
      expect(v.manage).toBe(false);
      expect(v.reason).toMatch(/every namespace/);
    }
  });
  it("offers a private namespace's audience to its admin, whatever the other namespaces say", () => {
    const notPub = ns({ namespace: "tracker-pub", member_role: "viewer" });
    const notPriv = ns({ namespace: "tracker-priv2", classification: "restricted", member_role: "writer" });
    const v = trackerVerbs(source({ namespaces: [notPub, priv, notPriv] }), "dev", admin);
    expect(v.manage).toBe(false);
    expect(v.audience).toEqual(["tracker-priv"]);
    // admin held without an admin-role token, or no private namespace: none
    expect(trackerVerbs(source({ namespaces: [notPub, priv] }), "dev", writer).audience).toEqual([]);
    expect(trackerVerbs(source({ namespaces: [pub] }), "dev", admin).audience).toEqual([]);
  });
});

describe("audienceOf", () => {
  it("reads one entry per line, trimmed and once each, and declares none for two empty fields", () => {
    expect(audienceOf(" Acme/kj \n\nAcme/kj\nAcme/cases", "fleet\n  ")).toEqual({
      containers: ["Acme/kj", "Acme/cases"],
      values: ["fleet"],
    });
    expect(audienceOf("", "billing")).toEqual({ containers: [], values: ["billing"] });
    expect(audienceOf(" \n", "\n")).toBeNull();
  });
  it("types a check's audiences as the server sends them", () => {
    const check: TrackerSourceCheckResult = {
      name: "kj",
      database: "loom_tracker",
      reachable: true,
      contract: { ok: true, summary: "ok" },
      audiences: [
        {
          namespace: "tracker-priv",
          declared: false,
          ok: false,
          problem: "private namespace tracker-priv declares no audience",
          containers: 0,
          values: 0,
          tables: {},
          unmatched_containers: [],
          unmatched_count: 0,
          notes: [],
        },
      ],
    };
    expect(check.audiences?.map((a) => [a.namespace, a.ok])).toEqual([["tracker-priv", false]]);
  });
});

describe("idBasisLine and danglingLine", () => {
  it("says what item ids follow, and nothing for a server that does not say", () => {
    expect(idBasisLine({ id_basis: "upstream_id", id_note: "" })).toBe("ids follow upstream_id");
    const note = "ids follow source_id; moves need item_aliases";
    expect(idBasisLine({ id_basis: "source_id", id_note: note })).toBe(note);
    expect(idBasisLine({})).toBeNull();
  });

  it("counts the dangling edges by reason, or says why they are unchecked", () => {
    const d = { sampled: 9, dangling: 2, by_reason: { issue: 1, change: 1 }, note: "" };
    expect(danglingLine(d)).toBe("dangling edges: 2 of 9 sampled (change 1, issue 1)");
    expect(danglingLine({ ...d, dangling: 0, by_reason: {} })).toBe("dangling edges: 0 of 9 sampled");
    const unchecked = { sampled: 0, dangling: 0, by_reason: {}, note: "unchecked: TimeoutError" };
    expect(danglingLine(unchecked)).toBe("dangling edges: unchecked: TimeoutError");
  });
});

describe("mappingProblems", () => {
  it("names each mapped table's unmapped core fields in items, PRs, links order, skipping unmapped tables", () => {
    // Links inserted before items: the list still reads in role order.
    const problems = mappingProblems({
      version: 1,
      tables: {
        edges: { source: "links", final: false, columns: { from_ref: "a", to_ref: "b", rel_type: "", from_type: "c" } },
        github_issues: { source: "tickets", final: true, columns: { source_id: "ref", number: "n", title: "t" } },
      },
    });
    expect(problems).toEqual(["Items: map Opened.", "Links: map Relation.", "Links: map To kind."]);
  });
  it("asks for the items table first when it is absent, and nothing for no mapping", () => {
    expect(mappingProblems(null)).toEqual([]);
    expect(mappingProblems({ version: 1, tables: {} })).toEqual(["Pick the table that holds your items."]);
  });
});

describe("contractRows", () => {
  it("says which columns of a present optional table are read another way or as a default", () => {
    const report: TrackerContractReport = {
      ok: true,
      summary: "ok",
      optional_present: ["core_incidents", "slack_threads"],
      aliased: { core_incidents: { has_test: "toUInt8(metadata.has_test.:Bool)" } },
      defaulted: { core_incidents: { url: "''", closed_at: "toDateTime(0)" } },
    };
    expect(contractRows(report).filter((r) => !r.required)).toEqual([
      {
        table: "core_incidents",
        required: false,
        state: "aliased",
        detail: "optional, present; read another way: has_test; not provided: url, closed_at",
      },
      { table: "slack_threads", required: false, state: "ok", detail: "optional, present" },
    ]);
  });

  it("says how a present snapshot table's rows are counted", () => {
    const report: TrackerContractReport = {
      ok: true,
      summary: "ok",
      optional_present: ["component_risk_snapshot", "release_items"],
      defaulted: { component_risk_snapshot: { bugs_without_test: "0" } },
      current: { component_risk_snapshot: "latest per component in 7 days" },
    };
    expect(contractRows(report).filter((r) => !r.required)).toEqual([
      {
        table: "component_risk_snapshot",
        required: false,
        state: "aliased",
        detail: "optional, present; not provided: bugs_without_test; counted: latest per component in 7 days",
      },
      { table: "release_items", required: false, state: "ok", detail: "optional, present" },
    ]);
  });

  it("tells a refused optional table and the undescribed ones from absent ones", () => {
    const report: TrackerContractReport = {
      ok: true,
      summary: "ok",
      optional_present: ["release_items"],
      refused: ["checks"],
      undescribed: ["component_risk_snapshot", "core_incidents"],
    };
    expect(contractRows(report).filter((r) => !r.required)).toEqual([
      { table: "release_items", required: false, state: "ok", detail: "optional, present" },
      { table: "checks", required: false, state: "refused", detail: "optional, not read: access refused to this user" },
      {
        table: "component_risk_snapshot",
        required: false,
        state: "unknown",
        detail: "optional, not described: reads that need it run",
      },
      {
        table: "core_incidents",
        required: false,
        state: "unknown",
        detail: "optional, not described: reads that need it run",
      },
    ]);
  });
});

describe("readiness", () => {
  const row = (over: Partial<TemplateReadiness>): TemplateReadiness => ({
    template: "item",
    access: "public",
    status: "ready",
    not_provided: [],
    parts_not_provided: {},
    when_not_provided: {},
    inputs: [],
    ...over,
  });

  it("lists each template not provided, then each part a ready one leaves out", () => {
    const rows = [
      row({ template: "escalation_context", status: "not_provided", not_provided: ["support_cases"] }),
      row({ template: "incident_context", parts_not_provided: { rca: ["core_incidents.rca_confidence"] } }),
      row({ template: "flaky", status: "unchecked", parts_not_provided: { x: ["y"] } }),
      row({}),
    ];
    expect(notProvidedRows(rows)).toEqual([
      { template: "escalation_context", part: "", missing: ["support_cases"] },
      { template: "incident_context", part: "rca", missing: ["core_incidents.rca_confidence"] },
    ]);
    expect(templatesLine(18, 4)).toBe("18 ready · 4 not provided");
  });

  it("says what each table's sample held", () => {
    expect(samplesLine({ github_issues: "zero", github_prs: "empty" })).toBe("github_issues zero, github_prs empty");
    expect(samplesLine(undefined)).toBe("");
  });
});

describe("a tracker on Loom's store", () => {
  const loom = (over: Partial<TrackerSource> = {}) =>
    source({
      store: "loom",
      mode: "loom",
      host: "",
      port: 0,
      database: "",
      origin: "registry",
      store_spec: { read_namespaces: ["a", "b"] },
      ...over,
    });

  it("says the store it reads, and the external database it keeps for switching back", () => {
    expect(storeLine(loom())).toBe("Loom's store · reads a, b");
    expect(storeLine(loom({ store_spec: undefined }))).toBe("Loom's store");
    expect(storeLine(source({ mode: "mapping" }))).toBe("your tables, mapped");
    expect(storeLine(source({ mode: "views" }))).toBe("Loom's views");
    expect(keptLine(loom())).toBe("");
    expect(keptLine(loom({ host: "db.example.com", database: "team_db" }))).toBe(
      "keeps team_db on db.example.com for switching back",
    );
    expect(keptLine(source())).toBe("");
    expect(switchedLine("acme", "loom")).toBe(
      "Every tracker op of acme answers from Loom's store on the next request.",
    );
  });

  it("is failing only by its spec, and never reads as without a credential or paused", () => {
    const failing = {
      ok: false,
      summary: "store_spec does not parse",
      checked_at: "",
      optional_present: [],
      features: {},
    };
    for (const s of [loom({ contract: failing }), loom({ configured: false, contract: failing })]) {
      const st = trackerStatus(s);
      expect([st.tone, st.label]).toEqual(["danger", "store spec failing"]);
      expect(st.detail).toContain("store_spec does not parse");
    }
    const open = trackerStatus(loom({ breaker: { state: "OPEN", consecutive_failures: 9 } }));
    expect([open.tone, open.label, open.detail]).toEqual([
      "ok",
      "ready",
      "Read from Loom's store, within each reader's own access.",
    ]);
    const unconfigured = trackerStatus(loom({ breaker: { state: "unconfigured", consecutive_failures: 0 } }));
    expect(unconfigured.label).toBe("ready");
    const registering = trackerStatus(loom({ namespaces: [ns({ registered: false })] }));
    expect(registering.label).toBe("setting up");
  });

  it("counts what it holds, the address-following ids only when some are, and no unread namespace's name", () => {
    const health = {
      items: { issue: 6, change: 4 },
      ids_follow_addresses: 0,
      columns: { state: 0.984 },
      links: { fixes: 3, references: 1 },
      unreadable_namespaces: 0,
    };
    expect(healthLines(health)).toEqual([
      "Items: 6 issues, 4 change requests",
      "state: 98% of items",
      "fixes: 3 links",
      "references: 1 link",
    ]);
    const more = healthLines({ ...health, ids_follow_addresses: 2, unreadable_namespaces: 1 });
    expect(more).toContain("2 items have no stable id yet; their ids follow their addresses until the next sync");
    expect(more.at(-1)).toBe("1 read namespace is outside your access");
  });

  it("sends the read namespaces and only the Advanced fields edited, each parsed", () => {
    const { value, problems } = advancedSpecFields({ columns: '{"state": "status"}', relations: "  ", kinds: "{" });
    expect(value).toEqual({ columns: { state: "status" } });
    expect(problems).toEqual(["Advanced: kinds is not JSON."]);
    expect(storeSpecBody(["a"], value)).toEqual({ read_namespaces: ["a"], columns: { state: "status" } });
    expect(advancedText(null, "kinds")).toBe("");
    expect(advancedText({ read_namespaces: ["a"], relations: { fixes: "fixes" } }, "relations")).toBe(
      '{\n  "fixes": "fixes"\n}',
    );
  });

  it("keeps each field of the spec a tracker keeps that the person did not edit or empty", () => {
    const kept = {
      read_namespaces: ["a"],
      kinds: { issue: { kind: "github", address: "github://{container}/issues/{number}" } },
      columns: { state: "status" },
      relations: null,
      tables: {},
    };
    expect(keptSpecFields(kept, {})).toEqual({ kinds: kept.kinds, columns: kept.columns, tables: {} });
    expect(keptSpecFields(kept, { kinds: "", columns: '{"state": "state"}' })).toEqual({ tables: {} });
    expect(keptSpecFields(null, {})).toEqual({});
  });

  it("adds with no endpoint or credential, and offers the namespaces the caller administers", () => {
    const form = {
      name: "acme",
      host: "",
      port: 8443,
      secure: true,
      database: "",
      user: "",
      password: "",
      namespace: "tracker-acme",
      repos: ["Acme/widgets"],
      restricted: false,
      join_policy: "open" as const,
      audience_containers: "",
      audience_values: "",
    };
    expect(sourceFormProblems(form, "loom", ["a"])).toEqual([]);
    expect(sourceFormProblems(form, "loom", [])).toEqual(["Choose at least one namespace to read."]);
    expect(sourceFormProblems(form)).toContain("Host is required.");
    expect(loomAddBody("dev", form, { read_namespaces: ["a"] }, true)).toEqual({
      org: "dev",
      name: "acme",
      store: "loom",
      store_spec: { read_namespaces: ["a"] },
      namespaces: [{ namespace: "tracker-acme", repos: ["Acme/widgets"], restricted: false, join_policy: "open" }],
      dry_run: true,
    });
    const row = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
      namespace,
      role: "admin",
      visibility: "private",
      description: "",
      joined_at: null,
      is_new: false,
      ...over,
    });
    const person: WhoAmI = { authenticated: true, subject: "ann", org: "dev", roles: ["writer"] };
    const mine = [
      row("team"),
      row("docs", { kind: "memory" }),
      row("tracker-acme", { kind: "tracker" }),
      row("ops", { role: "viewer" }),
      row("later", { status: "pending" }),
    ];
    expect(readNamespaceChoices(person, mine, ["kept"], "dev")).toEqual(["docs", "kept", "team"]);
    expect(readNamespaceChoices(null, mine, ["kept"], "dev")).toEqual(["kept"]);
  });

  it("offers a read namespace by the role the server's gate gives the token there", () => {
    const row = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
      namespace,
      role: "admin",
      visibility: "private",
      description: "",
      joined_at: null,
      is_new: false,
      ...over,
    });
    // a token scoped per namespace acts as its own role, which can be below the grant's
    const scoped: WhoAmI = {
      authenticated: true,
      subject: "ann",
      org: "dev",
      ns_roles: { team: "writer", docs: "admin" },
    };
    // list_mine says it read the token's roles (`token_roles_read`) where it answers them
    const answered = (rows: MyNamespaceEntry[]) => Object.assign(rows, { token_roles_read: true });
    const granted = answered([row("team", { token_role: "writer" }), row("docs", { token_role: "admin" })]);
    expect(readNamespaceChoices(scoped, granted, [], "dev")).toEqual(["docs"]);
    // an org admin's own token, which the server admits past its claim and grants, administers
    // every namespace the list shows, a claim-only row too
    const orgAdmin: WhoAmI = { authenticated: true, subject: "ann", org: "dev", roles: ["org_admin"], reads_org: true };
    const claimed = [row("team", { role: "jwt" }), row("ops", { role: "viewer" }), row("t", { kind: "qa" })];
    expect(readNamespaceChoices(orgAdmin, claimed, [], "dev")).toEqual(["ops", "team"]);
    // a flat admin claim over named namespaces is read per row: its claim-only row, not a
    // namespace where its subject holds a lower grant
    const flat: WhoAmI = { ...orgAdmin, roles: ["admin"], namespaces: ["team"], reads_org: false };
    expect(readNamespaceChoices(flat, claimed, [], "dev")).toEqual(["team"]);
    // a delegated token's admin claim is capped at its creator's grants, read per row
    const delegated: WhoAmI = { ...orgAdmin, delegated: true, reads_org: false };
    expect(
      readNamespaceChoices(
        delegated,
        answered([row("team", { token_role: "viewer" }), row("docs", { token_role: "admin" })]),
        [],
        "dev",
      ),
    ).toEqual(["docs"]);
    // a scoped token's roles list_mine did not read are unknown, not none: the server decides
    const unread = Object.assign(
      [
        row("team", { token_role: null }),
        row("ops", { role: "viewer", token_role: null }),
        row("t", { kind: "tracker" }),
      ],
      { token_roles_read: false },
    );
    expect(readNamespaceChoices(scoped, unread, [], "dev")).toEqual(["ops", "team"]);
    expect(readNamespaceChoices(scoped, [...unread], [], "dev")).toEqual(["ops", "team"]);
    expect(readNamespaceChoices(scoped, answered([...unread]), [], "dev")).toEqual([]);
    // a `*` admin claim on a token that also names a namespace is capped there at its grant
    const star: WhoAmI = { ...orgAdmin, roles: ["admin"], namespaces: ["*", "ops"] };
    expect(
      readNamespaceChoices(star, [row("team", { role: "viewer" }), row("ops", { role: "viewer" })], [], "dev"),
    ).toEqual(["team"]);
  });

  // An org or platform admin's own reach covers no repository: a tracker reads one only
  // where the caller is its maintainer.
  it("offers a repository by the repository's own role, never by an admin's reach alone", () => {
    const row = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
      namespace,
      role: "admin",
      visibility: "private",
      description: "",
      joined_at: null,
      is_new: false,
      ...over,
    });
    const answered = (rows: MyNamespaceEntry[]) => Object.assign(rows, { token_roles_read: true });
    const orgAdmin: WhoAmI = { authenticated: true, subject: "ann", org: "dev", roles: ["org_admin"], reads_org: true };
    const mine = answered([
      row("team", { role: "viewer" }),
      row("code-read", { role: "viewer", kind: "code" }),
      row("code-kept", { kind: "code" }),
      // the gate's own answer on a restricted namespace the token holds no direct grant on
      row("sealed", { role: "jwt", token_role: null }),
    ]);
    expect(readNamespaceChoices(orgAdmin, mine, [], "dev")).toEqual(["code-kept", "team"]);
    // a `*` admin claim covers a repository of the token's org at the gate's claim step
    const star: WhoAmI = { ...orgAdmin, roles: ["admin"], namespaces: ["*"] };
    expect(readNamespaceChoices(star, mine, [], "dev")).toEqual(["code-kept", "code-read", "team"]);
  });
});
