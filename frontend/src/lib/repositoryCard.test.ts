import { describe, expect, it } from "vitest";
import type { CodeRepoSummary } from "../api";
import { ApiError } from "./errors";
import {
  accessChangeSummary,
  branchState,
  buildCards,
  buildCodeFacet,
  buildRecordFacet,
  INHERIT_NEEDS_GRANT,
  inheritanceLine,
  inheritancePreviewMessage,
  inheritSwitch,
  keepsOwnReaders,
  takesTrunkReaders,
  leavable,
  maintainsOutOfScope,
  primaryAction,
  retireAllMessage,
  retireAllSummary,
  retireAllTargets,
  retireMessage,
  previewChanged,
  trunkOf,
  verbForState,
  waiting,
  wideningCutShort,
} from "./repositoryCard";
import type { TrackerSource, TrackerSourceNamespace } from "./trackerSources";
import { must } from "../test/must";

// One card per repository, two facets. The join key between a tracker namespace and a
// repository card is the namespace's `repos[]`.

function branch(over: Partial<CodeRepoSummary> = {}): CodeRepoSummary {
  return {
    org: "dev",
    namespace: "code-clickhouse",
    repo: "ClickHouse/ClickHouse",
    branch: "master",
    git_head: "abc123def456",
    clone_head: "abc123def456",
    fast_tier_lag: 0,
    scip_lag: 0,
    scip_py_lag: 0,
    indexed_at: "2026-09-16 12:00:00",
    last_refresh_at: "",
    counts: { code_files: 31539, code_symbols: 400000 },
    join_policy: "open",
    my_status: "none",
    my_role: "",
    source: "config",
    ...over,
  };
}

function ns(over: Partial<TrackerSourceNamespace> = {}): TrackerSourceNamespace {
  return {
    namespace: "tracker-clickhouse",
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
    origin: "config",
    host: "qa.example",
    port: 9440,
    database: "qa_intelligence",
    configured: true,
    contract: { ok: true, summary: "", checked_at: "2026-09-16T17:27:00Z", optional_present: [], features: {} },
    breaker: { state: "CLOSED", consecutive_failures: 0 },
    freshness: { issues: 22583, prs: 65334, last_refresh_at: "2026-09-16 17:24:59" },
    namespaces: [
      ns(),
      ns({ namespace: "tracker-example-private", classification: "restricted", join_policy: "approval" }),
    ],
    ...over,
  };
}

const TEN = Array.from({ length: 10 }, (_, i) =>
  branch({ namespace: `code-ch-${i}`, branch: i === 0 ? "master" : `25.${i}` }),
);

describe("verbForState: one verb per state, the same five words on both facets", () => {
  it("maps member → Open, open → Join, approval → Request access, pending → Withdraw request, closed/registering → nothing", () => {
    expect(verbForState("member")).toBe("Open");
    expect(verbForState("open")).toBe("Join");
    expect(verbForState("approval")).toBe("Request access");
    expect(verbForState("pending")).toBe("Withdraw request");
    expect(verbForState("closed")).toBeNull();
    expect(verbForState("registering")).toBeNull();
  });
});

describe("buildCards joins code.repos and tracker.source.list by repository", () => {
  it("one card for ClickHouse/ClickHouse with both facets; the private namespace joins it too because its repos name it", () => {
    const cards = buildCards([branch()], [source()]);
    expect(cards).toHaveLength(1);
    const c = cards[0];
    expect(c.repo).toBe("ClickHouse/ClickHouse");
    expect(c.code?.branches.map((b) => b.branch)).toEqual(["master"]);
    expect(c.record?.namespaces.map((n) => n.ns.namespace)).toEqual(["tracker-clickhouse", "tracker-example-private"]);
    expect(c.record?.namespaces.map((n) => n.label)).toEqual(["Public", "Private"]);
    expect(c.record?.freshness).toMatchObject({ issues: 22583, prs: 65334 });
    expect(c.restricted).toBe(false);
  });

  it("a namespace naming two repositories sits on both cards", () => {
    const two = ns({ namespace: "qa-both", repos: ["ClickHouse/ClickHouse", "ClickHouse/example-private"] });
    const cards = buildCards([branch()], [source({ namespaces: [two] })]);
    expect(cards.map((c) => c.repo).sort()).toEqual(["ClickHouse/ClickHouse", "ClickHouse/example-private"]);
    expect(cards.every((c) => c.record?.namespaces[0].ns.namespace === "qa-both")).toBe(true);
  });

  it("two organizations indexing one repository name get a card each, which the tracker namespace both sit on", () => {
    const cards = buildCards(
      [
        branch({ org: "org-a", namespace: "a" }),
        branch({ org: "org-b", namespace: "b", repo: "clickhouse/clickhouse" }),
      ],
      [source({ namespaces: [ns()] })],
    );
    expect(cards.map((c) => c.code?.branches.map((b) => b.namespace)).sort()).toEqual([["a"], ["b"]]);
    expect(cards.map((c) => c.name).sort()).toEqual([
      "ClickHouse/ClickHouse, organization org-a",
      "clickhouse/clickhouse, organization org-b",
    ]);
    expect(cards.map((c) => c.record?.namespaces.length)).toEqual([1, 1]);
  });

  it("a fork listed beside its original in one organization gets its own card, told apart by its remote", () => {
    const cards = buildCards(
      [
        branch({ namespace: "a", repo_key: "github.com/clickhouse/clickhouse" }),
        branch({ namespace: "a-25-8", branch: "25.8", repo_key: "github.com/clickhouse/clickhouse" }),
        branch({ namespace: "f", repo_key: "github.com/fork/clickhouse" }),
      ],
      [],
    );
    expect(cards.map((c) => [c.name, c.code?.branches.length])).toEqual([
      ["ClickHouse/ClickHouse, github.com/clickhouse/clickhouse", 2],
      ["ClickHouse/ClickHouse, github.com/fork/clickhouse", 1],
    ]);
  });

  it("a row without a key joins the one repository of its organization and name, else has its own card", () => {
    const listed = (keys: string[]) =>
      buildCards(
        [...keys.map((k) => branch({ namespace: k, repo_key: k })), branch({ namespace: "unread", repo_key: "" })],
        [],
      ).map((c) => c.code?.branches.length);
    expect(listed(["h/a/b"])).toEqual([2]);
    expect(listed(["h/a/b", "h/c/d"])).toEqual([1, 1, 1]);
    expect(listed([])).toEqual([1]);
  });

  it("one remote configured under two names keeps its two cards", () => {
    const key = "github.com/clickhouse/clickhouse";
    const cards = buildCards(
      [branch({ repo_key: key }), branch({ namespace: "m", repo: "acme/mirror", repo_key: key })],
      [],
    );
    expect(cards.map((c) => c.repo).sort()).toEqual(["ClickHouse/ClickHouse", "acme/mirror"]);
  });

  it("one organization's cards say no organization", () => {
    const [c] = buildCards([branch(), branch({ namespace: "b", branch: "25.8" })], []);
    expect([c.sharedOrg, c.name]).toEqual([undefined, "ClickHouse/ClickHouse"]);
  });

  it("a tracker namespace whose repos match no configured repository gets its own card headed by the repository it declares", () => {
    const cards = buildCards([branch()], [source()]);
    expect(cards.map((c) => c.repo)).toEqual(["ClickHouse/ClickHouse"]);
    const withStranger = buildCards(
      [branch()],
      [source({ namespaces: [ns({ namespace: "tracker-other", repos: ["Acme/widgets"] })] })],
    );
    expect(withStranger.map((c) => c.repo).sort()).toEqual(["Acme/widgets", "ClickHouse/ClickHouse"]);
    const stranger = must(
      withStranger.find((c) => c.repo === "Acme/widgets"),
      "Acme/widgets card",
    );
    expect(stranger.code).toBeNull();
    expect(stranger.record?.namespaces[0].ns.namespace).toBe("tracker-other");
  });

  it("a namespace declaring no repository is headed by its source's name; the join is case-insensitive", () => {
    const cards = buildCards(
      [branch({ repo: "clickhouse/clickhouse" })],
      [source({ namespaces: [ns(), ns({ namespace: "tracker-loose", repos: [] })] })],
    );
    expect(cards.map((c) => c.repo).sort()).toEqual(["clickhouse/clickhouse", "qa"]);
    expect(cards.find((c) => c.repo === "clickhouse/clickhouse")?.record?.namespaces).toHaveLength(1);
  });

  it("a code-only repository has no record facet; a QA-less deployment yields code cards only", () => {
    const cards = buildCards([branch()], []);
    expect(cards[0].record).toBeNull();
    expect(cards[0].code?.branches).toHaveLength(1);
  });

  it("sorts repositories you read first, then joinable ones, then by name", () => {
    const cards = buildCards(
      [
        branch({ repo: "B/read", namespace: "b", my_status: "member", my_role: "viewer" }),
        branch({ repo: "A/restricted", namespace: "a", join_policy: "approval" }),
        branch({ repo: "C/open", namespace: "c" }),
      ],
      [],
    );
    expect(cards.map((c) => c.repo)).toEqual(["B/read", "C/open", "A/restricted"]);
  });

  it("restricted when every facet namespace needs approval", () => {
    const locked = buildCards(
      [branch({ join_policy: "approval" })],
      [source({ namespaces: [ns({ classification: "restricted", join_policy: "approval" })] })],
    );
    expect(locked[0].restricted).toBe(true);
    const mixed = buildCards([branch({ join_policy: "approval" })], [source({ namespaces: [ns()] })]);
    expect(mixed[0].restricted).toBe(false);
  });

  it("a member of a restricted repository still sees it as restricted", () => {
    // The server's class decides, not the caller's standing as a maintainer.
    const member = buildCards(
      [branch({ join_policy: "approval", classification: "restricted", my_status: "member", my_role: "admin" })],
      [],
    );
    expect(member[0].restricted).toBe(true);
    const openMember = buildCards(
      [branch({ join_policy: "open", classification: "standard", my_status: "member", my_role: "viewer" })],
      [],
    );
    expect(openMember[0].restricted).toBe(false);
    // without the field, approval alone is not restricted
    const noClass = buildCards([branch({ join_policy: "approval", my_status: "member", my_role: "viewer" })], []);
    expect(noClass[0].restricted).toBe(false);
  });

  it("maintained when the caller is admin on a branch or on a record namespace", () => {
    expect(buildCards([branch({ my_role: "admin", my_status: "member" })], [])[0].maintained).toBe(true);
    expect(buildCards([branch()], [source({ namespaces: [ns({ member_role: "admin" })] })])[0].maintained).toBe(true);
    expect(buildCards([branch()], [source()])[0].maintained).toBe(false);
  });
});

describe("primaryAction: exactly one primary button", () => {
  it("Open the branch you read, before anything else", () => {
    const [c] = buildCards([branch({ my_status: "member", my_role: "viewer" })], [source()]);
    expect(primaryAction(c)).toMatchObject({ verb: "Open", branch: { branch: "master" } });
  });
  it("Open the record when only the record is read", () => {
    const [c] = buildCards(
      [branch({ join_policy: "approval" })],
      [source({ namespaces: [ns({ member_role: "viewer" })] })],
    );
    expect(primaryAction(c)).toMatchObject({ verb: "Open", record: expect.any(Object) });
  });
  it("Join the open branch first; the record's Join when the code is restricted; Request access when nothing is open", () => {
    expect(primaryAction(buildCards([branch()], [source()])[0])).toMatchObject({
      verb: "Join",
      branch: { branch: "master" },
    });
    expect(primaryAction(buildCards([branch({ join_policy: "approval" })], [source()])[0])).toMatchObject({
      verb: "Join",
      record: expect.any(Object),
    });
    expect(
      primaryAction(
        buildCards(
          [branch({ join_policy: "approval" })],
          [source({ namespaces: [ns({ classification: "restricted", join_policy: "approval" })] })],
        )[0],
      ),
    ).toMatchObject({ verb: "Request access", branch: expect.any(Object) });
  });
  it("Withdraw request when the only thing left is pending; nothing on a closed repository", () => {
    expect(primaryAction(buildCards([branch({ my_status: "pending", join_policy: "approval" })], [])[0])).toMatchObject(
      { verb: "Withdraw request" },
    );
    expect(primaryAction(buildCards([branch({ join_policy: "closed" })], [])[0])).toBeNull();
  });
  it("the primary branch (master) wins over another branch in the same state", () => {
    const [c] = buildCards(
      [branch({ namespace: "a", branch: "25.8" }), branch({ namespace: "b", branch: "master" })],
      [],
    );
    expect(primaryAction(c)?.branch?.branch).toBe("master");
  });
});

describe("a delegated token's own grant its gate ignores", () => {
  // code.repos: the token's own row (`my_status`), and no role its gate admits (`my_role`).
  const own = branch({ my_status: "member", my_role: "", join_policy: "open", readable: false });
  it("is not read, offers no join that would change nothing, and a leave still ends it", () => {
    expect([branchState(own), leavable(own)]).toEqual(["held", true]);
    const [c] = buildCards([own], []);
    expect(c.code).toMatchObject({ joinedCount: 0, joinable: [] });
  });
});

describe("a delegated token where neither it nor its creator reads", () => {
  // Off a restricted namespace its gate reads only its creator's grant: a join of its own
  // admits nothing there, and the account that created it joins.
  const open = branch({ join_policy: "open", classification: "standard", readable: false });
  const asked = branch({ namespace: "code-ch-1", branch: "25.1", join_policy: "approval", readable: false });
  const restricted = branch({ namespace: "code-ch-r", join_policy: "approval", classification: "restricted" });
  it("offers no join or request off a restricted namespace", () => {
    expect([branchState(open, true), branchState(asked, true)]).toEqual(["closed", "closed"]);
    const c = must(buildCards([open, asked], [source({ namespaces: [ns()] })], true)[0], "card");
    expect(c.code).toMatchObject({ joinable: [], delegated: true });
    expect(c.record?.namespaces.map((n) => n.state)).toEqual(["closed"]);
    expect(primaryAction(c)).toBeNull();
  });
  it("keeps Join and Request on a restricted one, where its own grant is one factor of its gate", () => {
    expect(branchState(restricted, true)).toBe("approval");
    const record = ns({ classification: "restricted", join_policy: "approval" });
    expect(buildRecordFacet([{ ns: record, source: source() }], true).namespaces[0].state).toBe("approval");
  });
  it("keeps what it holds: a role, a request, its own grant", () => {
    expect(branchState({ ...open, my_role: "viewer" }, true)).toBe("member");
    expect(branchState({ ...open, my_status: "pending" }, true)).toBe("pending");
    expect(branchState({ ...open, my_status: "member" }, true)).toBe("held");
  });
  it("is the rule as before for any other caller, and on a branch the token reads with no role", () => {
    expect([branchState(open), branchState(asked)]).toEqual(["open", "approval"]);
    // An org-readable repository: its gate admits the read, so the row is not closed to it.
    expect(branchState({ ...open, readable: true }, true)).toBe("open");
  });
});

describe("a branch read with no role (an org-readable repository)", () => {
  it("is read, and a grant of the caller's own there is still one to leave", () => {
    const own = branch({ my_status: "member", my_role: "", join_policy: "open", readable: true });
    expect([branchState(own), leavable(own)]).toEqual(["member", true]);
  });
});

describe("a restricted branch the token does not name (`token_scope`)", () => {
  const unnamed = branch({
    join_policy: "approval",
    classification: "restricted",
    readable: false,
    unreadable_reason: "token_scope",
  });
  it("offers no join or request, which the token's claim would still refuse", () => {
    expect(branchState(unnamed)).toBe("closed");
    expect(buildCards([unnamed], [])[0].code).toMatchObject({ joinable: [] });
  });
  it("keeps a role or a request the caller holds", () => {
    expect(branchState({ ...unnamed, my_status: "member", my_role: "admin" })).toBe("member");
    expect(branchState({ ...unnamed, my_status: "pending" })).toBe("pending");
  });
});

describe("a branch read through an inheriting service account's creator", () => {
  // code.repos names the creator's role (`my_role`) where the account holds no grant of its own.
  const inherited = branch({ my_role: "admin" });
  it("is read, so the card offers no join; no grant of its own to leave", () => {
    expect(branchState(inherited)).toBe("member");
    expect(leavable(inherited)).toBe(false);
    expect(leavable(branch({ my_status: "member", my_role: "viewer" }))).toBe(true);
    // A request of its own for more waits beside the role it reads.
    const asking = branch({ my_status: "pending", my_role: "viewer", join_policy: "approval" });
    expect([branchState(asking), waiting(asking), leavable(asking)]).toEqual(["member", true, false]);
  });
  it("opens, and counts as read and maintained", () => {
    const [c] = buildCards([inherited], []);
    expect(primaryAction(c)).toMatchObject({ verb: "Open", branch: { branch: "master" } });
    expect(c.code).toMatchObject({ joinedCount: 1, maintained: true, joinable: [] });
  });
});

describe("the Code facet keeps the group shape", () => {
  it("master first, release branches newest first; primary is master; head is the first read branch", () => {
    const f = buildCodeFacet(
      "ClickHouse/ClickHouse",
      [...TEN].reverse().map((b, i) => (i === 3 ? { ...b, my_status: "member" as const, my_role: "viewer" } : b)),
    );
    expect(f.branches[0].branch).toBe("master");
    expect(f.branches[1].branch).toBe("25.9");
    expect(f.primary.branch).toBe("master");
    expect(f.head.branch).toBe("25.6");
    expect(f.joinedCount).toBe(1);
    expect(f.joinable).toHaveLength(9);
  });
});

describe("the record facet", () => {
  it("labels by scope, public first; falls back to the namespace name when two share a scope", () => {
    const f = buildRecordFacet([
      { ns: ns({ namespace: "tracker-p", classification: "restricted", join_policy: "approval" }), source: source() },
      { ns: ns({ namespace: "tracker-a" }), source: source() },
      { ns: ns({ namespace: "tracker-b" }), source: source() },
    ]);
    expect(f.namespaces.map((n) => n.label)).toEqual(["tracker-a", "tracker-b", "Private"]);
  });
  it("unconfigured when every source lacks a credential; freshness from the first source with counts", () => {
    const dry = source({
      configured: false,
      breaker: { state: "unconfigured", consecutive_failures: 0 },
      freshness: {},
    });
    expect(buildRecordFacet([{ ns: ns(), source: dry }]).unconfigured).toBe(true);
    expect(buildRecordFacet([{ ns: ns(), source: dry }]).freshness).toBeNull();
    expect(
      buildRecordFacet([
        { ns: ns(), source: dry },
        { ns: ns({ namespace: "x" }), source: source() },
      ]).freshness,
    ).toMatchObject({ issues: 22583 });
  });
  it("is unfilled when the source whose counts it shows holds nothing and reported no feed run", () => {
    const empty = { issues: 0, prs: 0, last_refresh_at: "" };
    const unread = source({ name: "dry", freshness: {}, feed: null });
    const nothing = source({ name: "new", freshness: empty, feed: null });
    const facet = (...sources: TrackerSource[]) =>
      buildRecordFacet(sources.map((s, i) => ({ ns: ns({ namespace: `tracker-${i}` }), source: s })));
    expect(facet(nothing)).toMatchObject({ unfilled: true, freshness: empty });
    // The counts shown are the first counted source's, and so is the warning.
    expect(facet(unread, nothing)).toMatchObject({ unfilled: true, freshness: empty });
    expect(facet(source({ feed: null }), nothing)).toMatchObject({ unfilled: false, freshness: { issues: 22583 } });
    // No source carries counts: nothing is known.
    expect(facet(unread)).toMatchObject({ unfilled: false, freshness: null });
    // A server that sends no report.
    expect(facet(source({ freshness: empty }))).toMatchObject({ unfilled: false });
  });
});

describe("maintaining out of scope (`unreadable_reason`)", () => {
  it("maintainsOutOfScope: an admin whose token does not name the repository is told to sign in with one, not offered adopt", () => {
    expect(maintainsOutOfScope({ unreadable_reason: "token_scope", my_role: "admin" })).toBe(true);
    expect(maintainsOutOfScope({ unreadable_reason: "token_scope", my_role: "viewer" })).toBe(false);
    expect(maintainsOutOfScope({ unreadable_reason: "not_member", my_role: "admin" })).toBe(false);
    expect(maintainsOutOfScope({ my_role: "admin" })).toBe(false);
  });
});

describe("retireMessage", () => {
  it("a configured index's confirmation says its configuration still lists it", () => {
    const added = retireMessage({ namespace: "code-w", source: "registry" }, "branch");
    expect(added).toContain("The index code-w is retired now");
    expect(added).not.toContain("deployment config");
    const configured = retireMessage({ namespace: "code-w", source: "config" }, "repository");
    expect(configured).toContain("adding the repository again re-indexes from scratch");
    expect(configured).toContain("The deployment config still lists this index");
    expect(configured).toContain("an operator should remove its entry there");
  });
});

describe("retireAllMessage and retireAllSummary", () => {
  it("names every branch's namespace, and the configured ones' operator step", () => {
    const branches = [
      { namespace: "code-w", branch: "main", source: "registry" },
      { namespace: "code-w-1-2", branch: "1.2", source: "config" },
    ] as const;
    const text = retireAllMessage("acme/w", branches);
    expect(text).toContain("Every branch of acme/w you maintain is retired now: code-w (main), code-w-1-2 (1.2).");
    expect(text).toContain("an operator should remove their entries there");
    expect(retireAllMessage("acme/w", [branches[0]])).not.toContain("deployment config");
  });

  it("reports what was retired, then each branch that was not", () => {
    expect(retireAllSummary({ repo: "acme/w", removed: [{ namespace: "code-w" }], refused: [] })).toBe(
      "Retired 1 branch of acme/w · its rows are purging in the background",
    );
    expect(
      retireAllSummary({
        repo: "acme/w",
        removed: [{ namespace: "code-w" }],
        refused: [{ namespace: "code-w-1-2", message: "refused", retired: false }],
      }),
    ).toBe("Retired 1 branch of acme/w · code-w-1-2: refused");
  });

  it("counts a branch retired and not erased as retired", () => {
    // The erasure did not start: the server answers every retired branch in `refused`.
    expect(
      retireAllSummary({
        repo: "acme/w",
        removed: [],
        refused: [
          { namespace: "code-w-2", message: "retired, and not erased", retired: true },
          { namespace: "code-w", message: "retired, and not erased", retired: true },
        ],
      }),
    ).toBe("Retired 2 branches of acme/w · code-w-2: retired, and not erased; code-w: retired, and not erased");
  });

  it("retires the branches the caller administers, under the anchor's exact name", () => {
    const b = (namespace: string, repo: string, my_role: string) => ({ namespace, repo, my_role });
    const branches = [
      b("code-w-1-1", "acme/w", "viewer"),
      b("code-w", "acme/w", "admin"),
      b("code-w-2", "Acme/W", "admin"),
      b("code-w-1-2", "acme/w", "admin"),
    ];
    expect(retireAllTargets(branches).map((r) => r.namespace)).toEqual(["code-w", "code-w-1-2"]);
    expect(retireAllTargets([b("code-w", "acme/w", "writer")])).toEqual([]);
  });

  it("retires nothing where the page manages no repository", () => {
    const branches = [
      { namespace: "code-w", repo: "acme/w", my_role: "admin", source: "config" },
      { namespace: "code-w-1-2", repo: "acme/w", my_role: "admin", source: "config" },
    ];
    expect(retireAllTargets(branches, false)).toEqual([]);
    expect(retireAllTargets(branches).map((r) => r.namespace)).toEqual(["code-w", "code-w-1-2"]);
  });

  it("leaves out a branch this token does not name, which the server refuses", () => {
    const branches = [
      { namespace: "code-w", repo: "acme/w", my_role: "admin", unreadable_reason: "token_scope" },
      { namespace: "code-w-1-2", repo: "acme/w", my_role: "admin" },
    ];
    expect(retireAllTargets(branches).map((r) => r.namespace)).toEqual(["code-w-1-2"]);
  });
});

describe("inheritanceLine", () => {
  it("says whether a branch takes its trunk's readers, now or after the upgrade", () => {
    expect(inheritanceLine({ inheritance: "inherits" })).toBe("Takes the trunk's readers");
    expect(inheritanceLine({ inheritance: "from_upgrade" })).toBe(
      "Will take the trunk's readers once the upgrade completes",
    );
  });

  it("names why a branch keeps its own readers", () => {
    expect(inheritanceLine({ inheritance: "off", inheritance_blocked_by: "field", inherits_trunk_access: false })).toBe(
      "Keeps its own readers: set not to take them",
    );
    // No value set: the rule gave a restricted operator entry false.
    expect(inheritanceLine({ inheritance: "off", inheritance_blocked_by: "field", inherits_trunk_access: null })).toBe(
      "Keeps its own readers: restricted, and not set to take them",
    );
    expect(inheritanceLine({ inheritance: "off", inheritance_blocked_by: "several_trunks" })).toBe(
      "Keeps its own readers: more than one entry could be the repository's trunk",
    );
    expect(inheritanceLine({ inheritance: "off", inheritance_blocked_by: "newer_trunk" })).toBe(
      "Keeps its own readers: its trunk was added after it",
    );
    expect(inheritanceLine({ inheritance: "off", inheritance_blocked_by: "join_policy" })).toBe(
      "Keeps its own readers: stricter join rule",
    );
    expect(inheritanceLine({ inheritance: "off", inheritance_blocked_by: "unknown" })).toBe(
      "Keeps its own readers: could not be read; reload",
    );
    expect(inheritanceLine({ inheritance: "off" })).toBe("Keeps its own readers");
  });

  it("shows no line on a trunk, or from a server without inheritance", () => {
    expect(inheritanceLine({ inheritance: "" })).toBeNull();
    expect(inheritanceLine({})).toBeNull();
  });
});

describe("inheritSwitch", () => {
  const admin = { my_role: "admin" as const, classification: "standard" as const };
  it("lets a branch admin turn it off, and on where the field alone blocks it", () => {
    expect(inheritSwitch({ ...admin, inheritance: "inherits" })).toEqual({ on: true, enabled: true, note: "" });
    expect(inheritSwitch({ ...admin, inheritance: "from_upgrade" })).toEqual({ on: true, enabled: true, note: "" });
    expect(inheritSwitch({ ...admin, inheritance: "off", inheritance_blocked_by: "field" })).toEqual({
      on: false,
      enabled: true,
      note: "",
    });
  });

  it("on a restricted repository needs may_turn_on_inheritance, and says so only for the field", () => {
    const restricted = { ...admin, classification: "restricted" as const, inheritance: "off" as const };
    expect(
      inheritSwitch({ ...restricted, inheritance_blocked_by: "field", may_turn_on_inheritance: true }).enabled,
    ).toBe(true);
    expect(inheritSwitch({ ...restricted, inheritance_blocked_by: "field" })).toEqual({
      on: false,
      enabled: false,
      note: INHERIT_NEEDS_GRANT,
    });
    for (const blocked of ["classification", "join_policy", "undecided", "unknown"] as const)
      expect(inheritSwitch({ ...restricted, inheritance_blocked_by: blocked })).toEqual({
        on: false,
        enabled: false,
        note: "",
      });
  });

  it("is never enabled for a reader", () => {
    expect(inheritSwitch({ my_role: "viewer", inheritance: "inherits" }).enabled).toBe(false);
  });
});

describe("a trunk access change", () => {
  const trunk = branch({
    repo: "acme/widgets",
    namespace: "code-widgets",
    branch: "main",
    primary_namespace: "code-widgets",
    trunk_namespace: "code-widgets",
  });
  const kept = branch({ ...trunk, namespace: "code-widgets-1-0", branch: "1.0", inheritance: "off" });
  const taking = branch({ ...trunk, namespace: "code-widgets-1-1", branch: "1.1", inheritance: "inherits" });

  it("finds the trunk the server names, and the branches a trunk change reaches and leaves", () => {
    expect(trunkOf({ branches: [kept, trunk, taking] })?.namespace).toBe("code-widgets");
    expect(takesTrunkReaders([trunk, kept, taking], "code-widgets").map((b) => b.branch)).toEqual(["1.1"]);
    expect(keepsOwnReaders([trunk, kept, taking], "code-widgets").map((b) => b.branch)).toEqual(["1.0"]);
    // No listed trunk, or a server that names none: no row gets the trunk's controls.
    expect(trunkOf({ branches: [kept, taking] })).toBeUndefined();
    expect(trunkOf({ branches: [branch({ ...trunk, trunk_namespace: undefined })] })).toBeUndefined();
    // A branch registered before its trunk names none, though it is the primary namespace.
    expect(trunkOf({ branches: [branch({ ...trunk, trunk_namespace: "" })] })).toBeUndefined();
    // The trunk the server names wins over the page's branch order: an entry the operator
    // marks the trunk off `main`.
    const develop = branch({
      ...trunk,
      namespace: "code-widgets-develop",
      branch: "develop",
      trunk_namespace: "code-widgets-develop",
    });
    const release = branch({
      ...trunk,
      namespace: "code-widgets-2-0",
      branch: "2.0",
      trunk_namespace: "code-widgets-develop",
      inheritance: "inherits",
    });
    expect(trunkOf({ branches: [release, develop] })?.namespace).toBe("code-widgets-develop");
    expect(keepsOwnReaders([kept, release, develop], "code-widgets-develop")).toEqual([]);
  });

  it("says how many branches it changed, and that an older server changed the trunk alone", () => {
    const out = { classification: "standard" as const, join_policy: "approval" as const };
    expect(accessChangeSummary(trunk, { ...out, applied_to: ["a", "b"] }, true)).toBe(
      "acme/widgets: standard, approval — the trunk and the 2 branches it changed; every process follows within a minute",
    );
    expect(accessChangeSummary(trunk, { ...out, applied_to: ["a"] }, true)).toBe(
      "acme/widgets: standard, approval — the trunk and the 1 branch it changed; every process follows within a minute",
    );
    expect(accessChangeSummary(trunk, { ...out, applied_to: [] }, true)).toBe(
      "acme/widgets: standard, approval — the trunk; every process follows within a minute",
    );
    expect(accessChangeSummary(trunk, out, true)).toBe(
      "acme/widgets: standard, approval — branches were not changed; repeat once the upgrade completes",
    );
  });

  it("counts a branch a restriction reached under the branch's own stricter join rule", () => {
    // The branch is restricted and keeps its `closed` rule: it takes none of the trunk's readers.
    const out = { classification: "restricted" as const, join_policy: "approval" as const };
    expect(accessChangeSummary(trunk, { ...out, applied_to: [kept.namespace] }, true)).toBe(
      "acme/widgets: restricted, approval — the trunk and the 1 branch it changed; every process follows within a minute",
    );
    expect(accessChangeSummary(trunk, { ...out, applied_to: [taking.namespace, kept.namespace] }, true)).toBe(
      "acme/widgets: restricted, approval — the trunk and the 2 branches it changed; every process follows within a minute",
    );
  });

  it("says when a branch change set it apart from its trunk", () => {
    const out = { classification: "restricted" as const, join_policy: "approval" as const };
    expect(accessChangeSummary(taking, { ...out, inheritance_turned_off: true }, false)).toBe(
      "acme/widgets @ 1.1: restricted, approval — 1.1 no longer takes its trunk's readers; every process follows within a minute",
    );
    expect(accessChangeSummary(taking, out, false)).toBe(
      "acme/widgets @ 1.1: restricted, approval; every process follows within a minute",
    );
  });
});

describe("the inheritance preview", () => {
  it("counts who would read the branch, and says when the trunk's readers changed", () => {
    const preview = { trunk: "code-widgets", direct_grant_holders: 1, preview_sha256: "h" };
    expect(inheritancePreviewMessage("1.0", preview, false)).toBe(
      "1 person or account with a direct grant on the trunk code-widgets would read 1.0.",
    );
    expect(inheritancePreviewMessage("1.0", { ...preview, direct_grant_holders: 4 }, true)).toBe(
      "The trunk's readers changed since the last preview. 4 people and accounts with a direct grant on the trunk code-widgets would read 1.0.",
    );
  });

  it("tells a changed preview from another refusal", () => {
    const refusal = (status: number, reason: string) =>
      new ApiError({ status, code: "PRECONDITION_FAILED", detail: { reason } });
    expect(previewChanged(refusal(409, "preview_changed"))).toBe(true);
    expect(previewChanged(refusal(409, "other"))).toBe(false);
    expect(previewChanged(refusal(422, "preview_changed"))).toBe(false);
    expect(previewChanged(new Error("x"))).toBe(false);
  });
});

describe("a trunk change the server cut short", () => {
  const failed = (status: number) => new ApiError({ status, code: "GRANT_BUSY" });
  const restricted = { classification: "restricted" as const, join_policy: "approval" as const };
  const standard = { classification: "standard" as const, join_policy: "approval" as const };

  it("may have left branches apart only when it opened or loosened the trunk", () => {
    expect(wideningCutShort(restricted, "standard", "closed", failed(503))).toBe(true);
    expect(wideningCutShort(standard, "standard", "open", failed(503))).toBe(true);
    expect(wideningCutShort(restricted, "restricted", "closed", failed(503))).toBe(false);
    // A restriction narrows whatever its join rule: the branches go first.
    expect(wideningCutShort(standard, "restricted", "approval", failed(503))).toBe(false);
    expect(wideningCutShort({ ...standard, join_policy: undefined }, "standard", "open", failed(503))).toBe(false);
  });

  it("is not told for a refusal, which writes nothing", () => {
    expect(wideningCutShort(restricted, "standard", "approval", failed(422))).toBe(false);
    expect(wideningCutShort(restricted, "standard", "approval", new Error("x"))).toBe(false);
  });
});
