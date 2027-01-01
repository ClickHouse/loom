import { Suspense, useEffect, useId, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { IconButton } from "../components/IconButton";
import { Tip } from "../components/ui/Tooltip";
import { loadPath, useStore, viewHref, type AdminBadges, type View } from "../lib/state";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { membershipToken } from "../lib/sharedReads";
import { memoryReadLimits } from "../lib/readScope";
import { reviewBadge, reviewBadgeLabel, settles } from "../api/reviewWork";
import { runsBadgeLabel } from "../api/runsNeedYou";
import { readSession, writeSession } from "../lib/afterPaint";
import { optionalLazy } from "../lib/optionalLazy";
import { administersOrg, canAdministerOrgs, hasPlatformAdminClaim, isNamespaceAdmin } from "../lib/role";
import { useNamespaceRoleRead, type NamespaceRoleRead } from "../lib/namespaceRole";
import { DOCS_URL } from "../lib/docsLinks";
import { isMemoryNamespace } from "../lib/namespace";
import { LoomBrand } from "./LoomBrand";
import { useRunsBadge } from "./useRunsBadge";

// How long a remembered badge answer is shown before the idle refresh replaces it — one
// poll interval.
const BADGE_SESSION_TTL_MS = 60_000;

// The poll loads once with the signed-in sidebar. It never requests a chunk on a timer.
const SidebarPoll = optionalLazy(
  () => import("./SidebarPoll"),
  (m) => m.SidebarPoll,
);

export interface NavItem {
  id: View;
  /** Changes to its view's keys this item opens with (`navigate(id, { changes })`, a null
   *  drops the key); the view's other keys are kept. */
  changes?: Record<string, null>;
  label: string;
  icon: IconName;
  /** What the page is scoped by — the namespace picked in the header, the whole org
   *  (Repositories, Tasks), or the whole deployment (Deployment settings). Read out in the
   *  item's tooltip so a namespace switch never surprises. */
  scope?: "namespace" | "org" | "deployment";
  /** The tooltip's scope read-out, where the scope alone does not say it. */
  hint?: string;
  badge?: number;
  // Tone steers the dot's color so a warning (over-cap) reads
  // differently from a neutral count (review queue). Number >= 999
  // collapses to a dot rather than a numeric label.
  badgeTone?: "default" | "warn";
  /** The badge's accessible name, where the count alone does not say what it counts. */
  badgeLabel?: string;
}

// The phone's More dialog uses the same destinations so route labels stay in sync.
interface NavGroup {
  label: string;
  items: NavItem[];
}

export const RAIL_GROUPS: NavGroup[] = [
  {
    label: "Context",
    items: [
      { id: "memories", label: "Memories", icon: "clock", scope: "namespace" },
      // Every role reads review work, so the page is a rail entry; `railGroups` lists it by role.
      { id: "admin:review_queue", label: "Review queue", icon: "flash", scope: "namespace" },
      {
        id: "knowledge",
        label: "Documents",
        icon: "document",
        scope: "namespace",
        hint: "in the namespace picked above, or a collection you read",
        // Opened over the Sources panel, it closes the panel and keeps the place in view.
        changes: { sources: null, sources_tab: null },
      },
      {
        id: "skills",
        label: "Skills",
        icon: "puzzle-piece",
        scope: "namespace",
        hint: "in the namespace picked above and the others you read",
      },
      { id: "profile", label: "Profile", icon: "cards", scope: "namespace" },
    ],
  },
  {
    label: "Agent activity",
    items: [
      { id: "sessions", label: "Conversations", icon: "chat", scope: "namespace" },
      {
        id: "runs",
        label: "Runs",
        icon: "list-numbered",
        scope: "namespace",
        hint: "your runs in every namespace you read; History lists the namespace picked above",
      },
      { id: "tasks", label: "Tasks", icon: "email", scope: "org" },
      // Flow (route id "sharing"): where the caller's own memories go, across the namespaces
      // they hold a grant on, from a read every signed-in caller may make.
      {
        id: "sharing",
        label: "Flow",
        icon: "share-network",
        scope: "namespace",
        hint: "across the namespaces you hold a grant on; Tool activity lists the namespace picked above",
      },
    ],
  },
  {
    label: "Sources",
    items: [{ id: "code", label: "Repositories", icon: "code", scope: "org" }],
  },
];
export const MAIN: NavItem[] = RAIL_GROUPS.flatMap((g) => g.items);

/** The Memories section shares a single entry across its views. */
export function railActive(item: NavItem, view: View | null): boolean {
  if (item.id === "memories")
    return view === "memories" || view === "clean-up" || view === "recall" || view === "copy-rules";
  return view === item.id;
}

export function railHref(item: NavItem): string {
  return loadPath(item.id);
}

export function openRailItem(item: NavItem): void {
  useStore.getState().navigate(item.id, { changes: item.changes });
}

export const SETTINGS_ITEM: NavItem = { id: "setup", label: "Settings", icon: "gear", scope: "namespace" };

/** How the rail lists Review queue: not at all, as an entry, or as an entry with its count. */
export type ReviewEntry = "hidden" | "listed" | "counted";

/** Review queue's place in the rail for a caller. A namespace that holds no memory
 *  (`memory`, as `isMemoryNamespace` reads it) has no entry, unless the caller has labelled
 *  outputs to review (`whoami.declassifies`) or publication requests naming them
 *  (`whoami.publication_requests`), which the page's Labelled outputs tab lists there; a
 *  role still being read has none, so the rail never shows an entry it then takes away. A
 *  known role reads the count. A role that settled unknown (the membership read failed, or
 *  it holds no active grant here) keeps the entry, so the page stays reachable, and reads no
 *  count: an unknown role makes no request. Nor does a token known to hold no role here. */
export function reviewEntry(whoami: WhoAmI | null, read: NamespaceRoleRead, memory: boolean): ReviewEntry {
  if (!whoami || read.loading || (!memory && !whoami.declassifies && !whoami.publication_requests)) return "hidden";
  return read.role && read.role !== "none" ? "counted" : "listed";
}

/** The rail's groups for a caller: `RAIL_GROUPS` with Review queue left out, listed, or
 *  listed with its badge. The badge counts the decisions waiting that the caller's role
 *  settles (`reviewBadge`), the sum of those Review queue tabs' counts, with the labelled
 *  outputs waiting for the caller's review and the publication requests naming them, and its
 *  name says so; a count that is not known shows none. Runs
 *  counts the viewer's runs that need them (`runsNeedYou`). The sidebar and the phone's More
 *  sheet both list these. */
export function railGroups(
  entry: ReviewEntry,
  badges: AdminBadges | null,
  runsNeedYou: number | null = null,
): NavGroup[] {
  if (entry === "listed" && !runsNeedYou) return RAIL_GROUPS;
  return RAIL_GROUPS.map((g) => ({
    label: g.label,
    items: g.items.flatMap((item): NavItem[] => {
      if (item.id === "runs" && runsNeedYou)
        return [{ ...item, badge: runsNeedYou, badgeLabel: runsBadgeLabel(runsNeedYou) }];
      if (item.id !== "admin:review_queue" || entry === "listed") return [item];
      if (entry === "hidden") return [];
      // Open conflicts the role decides warn; otherwise the entry keeps its icon.
      const review = (badges?.review ?? 0) + (badges?.labelled ?? 0) + (badges?.publicationRequests ?? 0);
      return [
        {
          ...item,
          icon: badges?.conflicts ? "warning" : item.icon,
          badge: review,
          badgeLabel: reviewBadgeLabel(review),
        },
      ];
    }),
  }));
}

/** A rail entry that leaves the dashboard: its page opens in a new tab. */
export type NavLink = Omit<NavItem, "id"> & { href: string };
export const DOCS_LINK: NavLink = { label: "Documentation", icon: "book", href: DOCS_URL };

// Admin drawer items.
//
// Badges are layered on at render time by `adminItems` so the
// labels can come straight from the const while count / warning
// state stays reactive.
// The drawer reads as two workflows — Rules (what Loom refuses, keeps or must not break)
// and Observe (see what happened) — then Access and Deployment for the operators.
// ADMIN_GROUPS is the rendering order; ADMIN_BASE stays the flat list adminItems and the
// tests read.
export const ADMIN_GROUPS: NavGroup[] = [
  {
    label: "Rules",
    items: [
      // Guardrails: the org's extraction rules, model-call and public grants switches and
      // outbound screen terms, listed for an org admin alone. A namespace's never-save
      // patterns are on Settings › Memory.
      { id: "admin:guardrails", label: "Guardrails", icon: "line-in-circle", scope: "namespace" },
      // Policies: history rules over what an agent may do next — forbid / require an action
      // based on the caller's own recent trace. Listed while the deployment checks them.
      { id: "admin:policies", label: "Policies", icon: "secure", scope: "namespace" },
      // The documents a namespace admin preserves for a matter, and the erasures that skip them.
      { id: "admin:legal_holds", label: "Holds and erasures", icon: "lock", scope: "namespace" },
      // Regression suites: the cases a change to the namespace's memory keys and document
      // addresses must not break. The entry opens the picked namespace's suites, and
      // `adminItems` lists it for a memory namespace alone. A shared collection's suites
      // open from the collection's menu in the Library.
      { id: "admin:suites", label: "Regression suites", icon: "double-check", scope: "namespace" },
    ],
  },
  {
    label: "Observe",
    items: [
      { id: "admin:health", label: "Health", icon: "activity", scope: "namespace" },
      { id: "admin:activity", label: "Audit log", icon: "history", scope: "namespace" },
      // Spend, the daily cap, and on its Clients tab the AI clients that write to Loom.
      { id: "admin:usage", label: "Usage", icon: "dollar", scope: "namespace" },
    ],
  },
];
export const ADMIN_BASE: NavItem[] = ADMIN_GROUPS.flatMap((g) => g.items);

/** A view that lives in the admin drawer: the `admin:` ids. The drawer opens on a deep
 *  link to any of them. Review queue keeps its `admin:` id and address and is a rail entry. */
export function isDrawerView(v: View): boolean {
  return v.startsWith("admin:") && v !== "admin:review_queue";
}

// Operator-only items — shown only when the caller's JWT carries ORG_ADMIN in its own
// org, or PLATFORM_ADMIN, which opens the Credentials and Bots tabs alone. The Users view
// is the most-load-bearing of these (you can't manage who has access without seeing the
// list).
export const ADMIN_OPERATOR_ONLY: NavItem[] = [{ id: "admin:users", label: "Users", icon: "users", scope: "org" }];
// The deployment's orgs: the org ops serve a platform admin with auth on alone.
const ORGS_ITEM: NavItem = { id: "admin:orgs", label: "Orgs", icon: "building", scope: "deployment" };
/** Platform-admin-only items: the deployment's orgs; its own settings, which apply to every
 *  org and which `/v1/admin/settings.*` serves to a platform admin alone; its instance
 *  transfers, which move whole orgs; and its stores, moves and absorbs (`deployment.status`). */
export const ADMIN_PLATFORM_ONLY: NavItem[] = [
  ORGS_ITEM,
  { id: "admin:settings", label: "Deployment settings", icon: "settings", scope: "deployment" },
  { id: "admin:transfers", label: "Instance transfers", icon: "share-network", scope: "deployment" },
  { id: "admin:deployment", label: "Stores and moves", icon: "database", scope: "deployment" },
];
/** The drawer's Access group: the operator entries shown to org and platform admins. */
const ACCESS_GROUP: NavGroup = { label: "Access", items: ADMIN_OPERATOR_ONLY };
const DEPLOYMENT_GROUP: NavGroup = { label: "Deployment", items: ADMIN_PLATFORM_ONLY };

/** The operator entries the caller's claims open: Users for an org admin, and for a
 *  platform admin its deployment tabs; the Deployment pages for a platform admin, Orgs only
 *  with auth on. */
export function operatorItems(whoami: WhoAmI | null): NavItem[] {
  const platformAdmin = hasPlatformAdminClaim(whoami);
  const platform = ADMIN_PLATFORM_ONLY.filter((i) => i !== ORGS_ITEM || canAdministerOrgs(whoami));
  return [...(administersOrg(whoami) || platformAdmin ? ADMIN_OPERATOR_ONLY : []), ...(platformAdmin ? platform : [])];
}

/** The drawer items a caller may see, in their groups — Users in the Access group only for
 *  org and platform admins, the Deployment group only for platform admins. */
export function groupAdminItems(visible: NavItem[]): NavGroup[] {
  const byId = new Map(visible.map((i) => [i.id, i] as const));
  const out: NavGroup[] = [];
  for (const g of [...ADMIN_GROUPS, ACCESS_GROUP, DEPLOYMENT_GROUP]) {
    const items = g.items.map((i) => byId.get(i.id)).filter((i): i is NavItem => !!i);
    if (items.length > 0) out.push({ label: g.label, items });
  }
  return out;
}

/** The Usage badge's name: the clients new in the last 24 hours. */
export function newClientsLabel(n: number): string {
  return `${n} ${n === 1 ? "client" : "clients"} new in the last 24 hours`;
}

/** The Admin entries a caller sees, in the drawer's order, with their badges. Only the
 *  operator entries unless the caller admins the namespace (an admin role on its list_mine
 *  row, or an admin claim that reaches every namespace), so a viewer never sees an entry
 *  with a 403 behind it, except while the caller's roles cannot be read
 *  (`isNamespaceAdmin`): the drawer then stays and the server decides each call. Guardrails
 *  holds the org's rules and is listed for an org admin; Policies is listed while the
 *  deployment checks rules (`policiesOn`, from `/v1/health`). The operator entries follow
 *  the caller's claims alone: a platform admin, whose role is no namespace's, keeps the
 *  Deployment pages on any namespace. The sidebar and the phone's More sheet both list
 *  these. */
export function adminItems(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  namespace: string,
  badges: AdminBadges | null,
  policiesOn = false,
): NavItem[] {
  if (!isNamespaceAdmin(whoami, mine, namespace)) return operatorItems(whoami);
  const memory = isMemoryNamespace(namespace, mine);
  const orgAdmin = administersOrg(whoami);
  return (
    [...ADMIN_BASE, ...operatorItems(whoami)]
      // A suite covers memory keys and document addresses, and the entry opens the picked
      // namespace's: a code index or a tracker namespace has no entry for it.
      .filter((item) => memory || item.id !== "admin:suites")
      .filter((item) => orgAdmin || item.id !== "admin:guardrails")
      .filter((item) => policiesOn || item.id !== "admin:policies")
      .map((item): NavItem => {
        if (item.id !== "admin:usage") return item;
        // Over cap is a warning dot; otherwise the count of the clients new in the last 24 h.
        if (badges?.overCap) return { ...item, badge: 999, badgeTone: "warn" };
        if (badges?.newAgents)
          return { ...item, badge: badges.newAgents, badgeLabel: newClientsLabel(badges.newAgents) };
        return item;
      })
  );
}

/** Whether a `/v1/health` answer says the deployment checks history policies: `shadow` or
 *  `enforce`. An answer without the key (an older server) or no answer reads as off. */
export function policiesChecked(health: Record<string, unknown> | null): boolean {
  return health?.policy_mode === "shadow" || health?.policy_mode === "enforce";
}

export function Sidebar() {
  const view = useStore((s) => s.view);
  // The page in view, none on the page that says no page is at the address.
  const current = useStore((s) => (s.pageMissing ? null : s.view));
  const setView = useStore((s) => s.setView);
  const identity = useStore((s) => s.identity);
  const collapsed = useStore((s) => s.sidebarCollapsed);
  const toggleSidebar = useStore((s) => s.toggleSidebar);
  const [adminOpen, setAdminOpen] = useState(isDrawerView(view));
  const adminDrawerId = useId();
  useEffect(() => {
    if (isDrawerView(view)) setAdminOpen(true);
  }, [view]);
  // Lean notification surface: badge admin items that have actionable state right now. The
  // answer is kept in the store, where the phone's More sheet reads it too.
  const badges = useStore((s) => s.adminBadges);
  // A decision made while the poll loads still needs a count, even if its first read fails.
  const [initialDecisions] = useState(() => useStore.getState().reviewDecisions);

  const whoami = useStore((s) => s.whoami);
  const myNamespaces = useStore((s) => s.myNamespaces);
  // The drawer may stay fail-open (a transient list_mine failure must not hide an admin's
  // controls, and deep links still resolve), but the polls need a POSITIVE signal: a role
  // known from a claim or an active grant on this namespace. `isNamespaceAdmin` is true
  // when list_mine failed ("unknown"), and a token-only principal on a jwt-only namespace
  // has no user row, so its list_mine is empty or fails; polling on "unknown" would fire
  // namespace.worklist and cost.budget_status into AUTH_INSUFFICIENT. Unknown does not
  // poll.
  const namespaceHere = identity?.namespace ?? "";
  const roleRead = useNamespaceRoleRead(namespaceHere);
  const roleHere = roleRead.role;
  // The badges count the Review queue, the budget and the agents of the memory plane; a
  // code index or a tracker namespace has none, so it is counted only for its labelled
  // outputs.
  const memoryHere = isMemoryNamespace(namespaceHere, roleRead.rows);
  const review = reviewEntry(whoami, roleRead, memoryHere);
  const token = membershipToken();
  const pollsBadges = token !== undefined && review === "counted";
  // A blocked session read cannot establish access to the whole namespace.
  const wholeNamespace = token !== undefined && !memoryReadLimits(token, whoami).readScope;

  // How many of the viewer's runs need them, across the namespaces they read.
  useRunsBadge(wholeNamespace && whoami ? identity : null, myNamespaces);
  const runsNeedYou = useStore((s) => s.runsNeedYou);
  const rail = railGroups(review, badges, runsNeedYou);
  const policiesOn = useStore((s) => s.policiesOn);
  const visibleAdmin = adminItems(whoami, myNamespaces, namespaceHere, badges, policiesOn);
  // Show the saved badges immediately, even while the first poll is loading.
  const scope = identity ? `${identity.org}/${identity.namespace}` : "";
  const badgeKey = scope && `admin-badges:${scope}`;
  // A badge belongs to one namespace: on a switch, show the new namespace's remembered
  // answer or nothing — never the previous namespace's numbers — and make its first read
  // ask agents.connected, so no tick carries the old count into the new cache key.
  useEffect(() => {
    useStore.setState({
      adminBadges: wholeNamespace && badgeKey ? readSession<AdminBadges>(badgeKey, BADGE_SESSION_TTL_MS) : null,
    });
  }, [badgeKey, wholeNamespace]);
  // The Review queue's count draws the namespace's latest answer, whoever read it (this
  // poll or the page): the page's tabs draw the same one. A failed read hides it.
  const reviewWork = useStore((s) => s.reviewWork[scope]);
  useEffect(() => {
    if (reviewWork === undefined || !wholeNamespace) return;
    const conflict = reviewWork === "failed" ? undefined : reviewWork.counts.conflict;
    const counted = {
      review: reviewWork === "failed" ? null : reviewBadge(reviewWork, roleHere),
      conflicts: !!conflict && conflict.n > 0 && settles(roleHere, conflict.settleRole),
    };
    useStore.setState((s) => ({ adminBadges: { overCap: false, newAgents: 0, ...s.adminBadges, ...counted } }));
    const shown = useStore.getState().adminBadges;
    if (shown) writeSession(badgeKey, shown);
  }, [reviewWork, roleHere, badgeKey, wholeNamespace]);

  return (
    <aside
      className={`hidden md:flex shrink-0 border-r border-border flex-col ${collapsed ? "w-[60px]" : "w-[244px]"}`}
    >
      <Suspense fallback={null}>
        <SidebarPoll
          initialDecisions={initialDecisions}
          identity={identity}
          pollsBadges={pollsBadges}
          roleHere={roleHere}
          whoami={whoami}
          badgeKey={badgeKey}
          wholeNamespace={wholeNamespace}
          memoryHere={memoryHere}
        />
      </Suspense>
      {/* Brand + collapse — brand is an anchor: cmd-click opens Memories in a new tab. The
          toggle is one button in both states, so it keeps the focus when pressed. */}
      <div
        className={`workspace-rail-brand flex items-center justify-between ${collapsed ? "flex-col gap-2 px-2 py-3" : "min-h-14 px-4"}`}
      >
        <a
          href={viewHref("memories")}
          onClick={(e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
            e.preventDefault();
            setView("memories");
          }}
          className="rounded-sm no-underline hover:no-underline"
          aria-label="Loom — go to Memories"
        >
          <LoomBrand compact={collapsed} />
        </a>
        <IconButton
          icon={collapsed ? "slide-in" : "slide-out"}
          size="sm"
          label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
          aria-expanded={!collapsed}
          onClick={toggleSidebar}
        />
      </div>

      {/* Main nav — anchors so cmd-click opens in a new tab. Padded, not margined, so the
          scroll box leaves room for the first and last items' focus ring. */}
      <nav className="flex-1 px-3 pt-3 pb-2 overflow-y-auto" aria-label="Sections">
        {rail.map((g, gi) => (
          <div
            key={g.label}
            className={`${NAV_LIST} ${gi === 0 ? "" : collapsed ? "pt-2 mt-2 border-t border-border" : "pt-4"}`}
          >
            {!collapsed && <GroupLabel>{g.label}</GroupLabel>}
            {g.items.map((item) => (
              <NavBtn
                key={item.id}
                item={item}
                active={railActive(item, current)}
                collapsed={collapsed}
                onActivate={() => openRailItem(item)}
              />
            ))}
          </div>
        ))}

        {!collapsed && visibleAdmin.length > 0 && (
          <div className="pt-4">
            <button
              type="button"
              onClick={() => setAdminOpen((v) => !v)}
              className={`${NAV_ITEM} w-full justify-between`}
              aria-expanded={adminOpen}
              aria-controls={adminOpen ? adminDrawerId : undefined}
            >
              <span className={`flex items-center ${NAV_GAP}`}>
                <span className={NAV_ICON}>
                  <Icon name="secure" size="sm" aria-hidden="true" />
                </span>
                Admin
              </span>
              <Icon
                name="chevron-down"
                size="sm"
                aria-hidden="true"
                className={`transition-transform ${adminOpen ? "rotate-180" : ""}`}
              />
            </button>

            {adminOpen && (
              <div id={adminDrawerId} className="ml-1 pl-3 border-l border-border mt-0.5">
                {groupAdminItems(visibleAdmin).map((g, gi) => (
                  <div key={g.label} className={`${NAV_LIST} ${gi > 0 ? "pt-2" : ""}`}>
                    <GroupLabel>{g.label}</GroupLabel>
                    {g.items.map((item) => (
                      <NavBtn
                        key={item.id}
                        item={item}
                        active={current === item.id}
                        collapsed={false}
                        onActivate={() => setView(item.id)}
                      />
                    ))}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {/* Collapsed rail: admin items get a thin separator + icons so
            they don't disappear when the user collapses the sidebar.
            No dropdown — every icon is one click, tooltip on hover. */}
        {collapsed && visibleAdmin.length > 0 && (
          <div className={`pt-3 mt-2 border-t border-border ${NAV_LIST}`}>
            {visibleAdmin.map((item) => (
              <NavBtn
                key={item.id}
                item={item}
                active={current === item.id}
                collapsed={true}
                onActivate={() => setView(item.id)}
              />
            ))}
          </div>
        )}
      </nav>

      <nav aria-label="Workspace" className={`border-t border-border ${NAV_LIST} ${collapsed ? "p-2" : "p-3"}`}>
        <NavBtn item={DOCS_LINK} collapsed={collapsed} />
        <NavBtn
          item={SETTINGS_ITEM}
          active={current === "setup" || current === "connected-accounts"}
          collapsed={collapsed}
          onActivate={() => setView("setup")}
        />
      </nav>
    </aside>
  );
}

// Click UI's SidebarNavigationItem renders a div with onClick (no href, no cmd-click), so
// the rail keeps its anchors and draws them with that component's own variables: 400
// 14 px, 4.5 / 12 / 16 px padding, a 16 px muted icon 12 px from the label, 4 px corners,
// the hover and selected fills. Click UI gives the item no focus ring; Loom's is added.
const NAV_LIST = "flex flex-col gap-(--click-sidebar-navigation-item-global-gap)";
const NAV_GAP = "gap-(--click-sidebar-navigation-item-default-space-gap)";
const NAV_ITEM = [
  "workspace-nav-item relative flex items-center min-w-0 rounded-(--click-sidebar-navigation-item-radii-all)",
  "min-h-9 py-(--click-sidebar-navigation-item-default-space-y) px-3 pointer-coarse:min-h-11",
  NAV_GAP,
  "[font:var(--click-sidebar-navigation-item-typography-default)]",
  "no-underline hover:no-underline",
].join(" ");
const NAV_ICON = "inline-flex shrink-0 text-(--click-sidebar-main-navigation-item-color-icon-default)";
const NAV_TITLE =
  "pl-3 pb-1 select-none [font:var(--click-sidebar-navigation-title-typography-default)] text-text-muted";

function GroupLabel({ children }: { children: string }) {
  return <div className={NAV_TITLE}>{children}</div>;
}

/** The scope read-out for an item's tooltip / title. */
export function scopeHint(item: NavItem | NavLink): string {
  if (item.hint) return item.hint;
  if (item.scope === "org") return "across every namespace";
  if (item.scope === "deployment") return "for every org on this Loom";
  if (item.scope === "namespace") return "in the namespace picked above";
  return "";
}

/** A view's rail entry, or with `href` one that leaves the dashboard in a new tab. */
function NavBtn({
  item,
  active = false,
  onActivate,
  collapsed,
}: {
  item: NavItem | NavLink;
  active?: boolean;
  onActivate?: () => void;
  collapsed: boolean;
}) {
  const hint = scopeHint(item);
  const hintId = useId();
  const external = "href" in item;
  // Anchor (not button) so cmd/ctrl-click opens the view in a new tab,
  // middle-click works, and "Copy link" gives a usable URL.
  const anchor = (
    <a
      href={external ? item.href : railHref(item)}
      target={external ? "_blank" : undefined}
      rel={external ? "noreferrer" : undefined}
      onClick={(e) => {
        if (external || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
        e.preventDefault();
        onActivate?.();
      }}
      className={`${NAV_ITEM} ${collapsed ? "justify-center px-2!" : "justify-between"}`}
      aria-label={collapsed ? `${collapsedName(item)}${external ? " (opens in a new tab)" : ""}` : undefined}
      aria-current={active ? "page" : undefined}
      aria-describedby={hint ? hintId : undefined}
    >
      {/* The scope hint is the link's description, not part of its name. */}
      {hint && (
        <span id={hintId} hidden>
          {hint}
        </span>
      )}
      <span className={`flex items-center min-w-0 ${NAV_GAP}`}>
        <span className={NAV_ICON}>
          <Icon name={item.icon} size="sm" aria-hidden="true" />
        </span>
        {!collapsed && (
          <span className="truncate">
            {item.label}
            {external && (
              <>
                {" "}
                <span className="sr-only">(opens in a new tab)</span>
              </>
            )}
          </span>
        )}
      </span>
      {external && !collapsed && <Icon name="popout" size="xs" aria-hidden="true" className={NAV_ICON} />}
      {item.badge != null && item.badge > 0 && (
        <NavBadge count={item.badge} tone={item.badgeTone ?? "default"} collapsed={collapsed} label={item.badgeLabel} />
      )}
    </a>
  );
  // Collapsed, the tip says the item's name; expanded, where the label shows, what a named
  // badge counts. Either is already the link's name, so neither describes it.
  const named = !!item.badge && !!item.badgeLabel;
  return (
    <Tip
      content={collapsed ? collapsedName(item) : item.badgeLabel}
      side="right"
      disabled={!collapsed && !named}
      describes={false}
    >
      {anchor}
    </Tip>
  );
}

/** A collapsed item's name: its label, and its badge's count or name, which the name would
 *  otherwise hide. */
function collapsedName(item: NavItem | NavLink): string {
  if (!item.badge) return item.label;
  if (item.badgeLabel) return `${item.label}, ${item.badgeLabel}`;
  return item.badge >= 999 ? `${item.label}, attention required` : `${item.label}, ${item.badge}`;
}

/** A nav entry's count (Click UI's small solid badge), or a dot at 999+ for "attention".
 *  With `label`, the count is an image of that name ("2 runs need you"). */
export function NavBadge({
  count,
  tone,
  collapsed,
  label,
}: {
  count: number;
  tone: "default" | "warn";
  collapsed: boolean;
  label?: string;
}) {
  const pin = collapsed ? "absolute -top-0.5 -right-0.5" : "";
  if (count >= 999) {
    return (
      <span
        role="img"
        aria-label="Attention required"
        className={`shrink-0 w-2 h-2 rounded-full ${tone === "warn" ? "bg-warn" : "bg-accent"} ${pin}`}
      />
    );
  }
  const badge = (
    <Badge
      text={String(count)}
      type="solid"
      size="sm"
      state={tone === "warn" ? "warning" : "neutral"}
      className={label ? "tabular" : `shrink-0 tabular ${pin}`}
    />
  );
  if (!label) return badge;
  return (
    <span role="img" aria-label={label} className={`inline-flex shrink-0 ${pin}`}>
      {badge}
    </span>
  );
}
