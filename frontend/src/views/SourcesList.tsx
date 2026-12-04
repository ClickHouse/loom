/**
 * A namespace's document sources: the shared folders, project document stores, page
 * stores' pages and meeting transcripts its documents are pulled from, each with its
 * last sync. Shown on a repository's card (for its docs namespace) and on the Library
 * (for the namespace in view): a reader sees them. An admin manages the shared-credential
 * sources, and a writer manages the sources they added from their own connected account.
 * Read once when the card is opened (a folded card asks nothing) or the Library's place
 * view opens, the read deciding whether its button shows; the dialogs load on first
 * use. The counts are information only: nothing waits for a person to confirm a row.
 * Its Source workers menu opens the worker setup dialogs (`flows/SourceWorkerDialogs`).
 */
import { lazy, Suspense, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Dropdown } from "@clickhouse/click-ui/Dropdown";
import { Link } from "@clickhouse/click-ui/Link";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { useStore } from "../lib/state";
import { ExternalLink } from "../components/ui/ExternalLink";
import { ApiError } from "../lib/errors";
import { useAbortableEffect } from "../lib/hooks";
import {
  actorScope,
  detailsHidden,
  isWorkerSource,
  kindLabel,
  SYNC_OFF,
  syncBadge,
  syncCounts,
  unconvertedDetail,
  type KnowledgeSource,
  type SyncTone,
} from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/trackerSources";
import { PHONE_QUERY, useMedia } from "../lib/useMedia";
import { Skeleton } from "../components/Skeleton";
import { IconButton } from "../components/IconButton";
import { BusyButton } from "../components/ui/BusyButton";
import { toast } from "../components/Toast";
import { ListTime, LoadingSkeleton, TipTarget } from "../components/ui";
import { ListState } from "../components/ui/ListState";
import { RowMenu, type RowMenuItem } from "../components/ui/RowMenu";
import { MenuTrigger } from "../components/ui/Menu";
import type { WorkerSeed } from "../flows/SourceWorkerDialogs";

const AddSourceDialog = lazy(() =>
  import("../flows/KnowledgeSourceDialog").then((m) => ({ default: m.AddSourceDialog })),
);
const CheckSourceDialog = lazy(() =>
  import("../flows/KnowledgeSourceDialog").then((m) => ({ default: m.CheckSourceDialog })),
);
const SyncNowDialog = lazy(() => import("../flows/KnowledgeSourceDialog").then((m) => ({ default: m.SyncNowDialog })));
const RotateSourceDialog = lazy(() =>
  import("../flows/KnowledgeSourceDialog").then((m) => ({ default: m.RotateSourceDialog })),
);
const SourceDetailsDialog = lazy(() =>
  import("../flows/SourceDetailsDialog").then((m) => ({ default: m.SourceDetailsDialog })),
);
const EditSourceItemsDialog = lazy(() =>
  import("../flows/EditSourceItemsDialog").then((m) => ({ default: m.EditSourceItemsDialog })),
);
const SourcePushDialog = lazy(() => import("../flows/SourcePushDialog").then((m) => ({ default: m.SourcePushDialog })));
const RetireSourceDialog = lazy(() =>
  import("../flows/KnowledgeSourceDialog").then((m) => ({ default: m.RetireSourceDialog })),
);

const WorkerProfilesDialog = lazy(() =>
  import("../flows/SourceWorkerDialogs").then((m) => ({ default: m.WorkerProfilesDialog })),
);
const LinkWorkerAccountDialog = lazy(() =>
  import("../flows/SourceWorkerDialogs").then((m) => ({ default: m.LinkWorkerAccountDialog })),
);
const AddWorkerSourceDialog = lazy(() =>
  import("../flows/SourceWorkerDialogs").then((m) => ({ default: m.AddWorkerSourceDialog })),
);

type WorkerStep = "profiles" | "link" | "add";

/** The source worker setup steps, in one menu beside Add a source: an admin's profile
 *  approvals, a member's account link, and a worker source on that account. */
function WorkerSetupMenu({
  admin,
  adds,
  disabled,
  onPick,
}: {
  admin: boolean;
  adds: boolean;
  disabled: boolean;
  onPick: (step: WorkerStep) => void;
}) {
  return (
    <Dropdown modal={false}>
      <MenuTrigger disabled={disabled}>
        <Button type="empty" htmlType="button" iconRight="chevron-down" disabled={disabled}>
          Source workers
        </Button>
      </MenuTrigger>
      <Dropdown.Content align="start" aria-label="Source workers">
        {admin && <Dropdown.Item onSelect={() => onPick("profiles")}>Worker profiles</Dropdown.Item>}
        <Dropdown.Item onSelect={() => onPick("link")}>Link a worker account</Dropdown.Item>
        {adds && <Dropdown.Item onSelect={() => onPick("add")}>Add a worker source</Dropdown.Item>}
      </Dropdown.Content>
    </Dropdown>
  );
}

const TONE_STATE: Record<SyncTone, BadgeState> = { ok: "success", warn: "warning", danger: "danger", muted: "neutral" };

type State =
  | { kind: "loading" }
  | { kind: "ready"; sources: KnowledgeSource[]; enabled: boolean; accepts: boolean; selfService: boolean }
  | { kind: "absent" }
  | { kind: "refused" }
  | { kind: "error"; error: unknown };

type Verb = "check" | "sync" | "rotate" | "retire" | "push" | "edit";

function SourceRow({ s, items, onOpen }: { s: KnowledgeSource; items: RowMenuItem[]; onOpen: () => void }) {
  const badge = syncBadge(s.sync, s.credential_mode);
  // The server shows a connected source's sync state only to its verified owner, a
  // crawl source's only to a current operator, and a worker source's to nobody.
  const worker = isWorkerSource(s);
  const privateSync = detailsHidden(s) || worker;
  const counts = syncCounts(s.sync);
  const reasons = unconvertedDetail(s.sync.unconverted_reasons);
  return (
    <li className="flex items-start gap-2 text-sm min-w-0">
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
          {/* The name opens the source's details: its settings and the documents it wrote. */}
          <Link component="button" size="sm" className="font-mono" onClick={onOpen}>
            {s.name}
          </Link>
          <span className="text-xs text-text-muted">{kindLabel(s.kind)}</span>
          {privateSync ? (
            <span className="text-xs text-text-muted">
              {worker
                ? "Sync state is not shown for worker sources"
                : s.owned_by_caller
                  ? "Your access to this source could not be verified"
                  : "Sync state is not available to you"}
            </span>
          ) : (
            <TipTarget tip={badge.tip}>
              <Badge text={badge.text} state={TONE_STATE[badge.tone]} size="sm" />
            </TipTarget>
          )}
          {s.sync.last_synced_at && (
            <span className="text-xs text-text-muted">
              synced <ListTime time={s.sync.last_synced_at} quiet />
            </span>
          )}
          {s.sync.requested_at && (
            <span className="text-xs text-text-muted">
              sync requested <ListTime time={s.sync.requested_at} quiet />
            </span>
          )}
        </div>
        {counts && (
          <div className="text-xs text-text-muted tabular-nums">
            {reasons ? (
              <TipTarget tip={`Not converted: ${reasons}`} underline>
                {counts}
              </TipTarget>
            ) : (
              counts
            )}
          </div>
        )}
        {s.sync.error && s.sync.status !== "ok" && (
          <div className="text-xs text-text-muted break-words">{s.sync.error}</div>
        )}
      </div>
      {items.length > 0 && <RowMenu name={s.name} items={items} />}
    </li>
  );
}

/** The place a list belongs to: what the add dialog's title names, and what the copy calls it. */
export type SourcesPlace = { label: string; noun: "repository" | "namespace" | "collection" };

interface SourcesListProps {
  org: string;
  /** The namespace the sources live in. */
  namespace: string;
  place: SourcesPlace;
  /** The caller is the namespace's admin: they add and manage shared-credential sources. */
  manageable: boolean;
  /** The caller may add a source from their own connected account and manage the ones they own. */
  connectedManageable?: boolean;
  /** The caller may link their own worker account here (a member of the namespace under
   *  their own sign-in): the Source workers menu shows even without an Add. */
  workerLinkable?: boolean;
  /** Another change on the page is running: Add waits for it. */
  busy?: boolean;
  /** Render as the Library's own section under this heading: a button named for it, in
   *  the header's actions, that opens the section in `panel`, so the closed list takes no
   *  room above the rows. It shows only once the list has answered, and to a caller who
   *  can neither add nor link a worker account, only while it lists a source. */
  section?: string;
  /** Where the open section goes (below the page header). */
  panel?: HTMLElement | null;
}

export function SourcesList(props: SourcesListProps) {
  const scope = useStore(actorScope);
  return (
    <ScopedSourcesList
      key={JSON.stringify([
        props.org,
        props.namespace,
        props.manageable,
        props.connectedManageable,
        props.workerLinkable,
        scope,
      ])}
      {...props}
    />
  );
}

function ScopedSourcesList({
  org,
  namespace,
  place,
  manageable,
  connectedManageable = false,
  workerLinkable = false,
  busy = false,
  section,
  panel,
}: SourcesListProps) {
  const subject = useStore((s) => s.whoami?.subject);
  const canAdd = manageable || connectedManageable;
  // Linking a worker account needs only membership; adding a worker source needs Add's role.
  const canSetupWorkers = canAdd || workerLinkable;
  const [state, setState] = useState<State>({ kind: "loading" });
  const headingId = useId();
  const panelId = useId();
  const [open, setOpen] = useState(false);
  const phone = useMedia(PHONE_QUERY);
  const heading = useRef<HTMLHeadingElement>(null);
  const listFocus = useRef<HTMLElement>(null);
  // The panel sits below the header, past the page's other controls: opening it moves
  // the focus to its heading, so the list is next in the tab order.
  useEffect(() => {
    if (open) heading.current?.focus();
  }, [open]);
  const [nonce, setNonce] = useState(0);
  const [reading, setReading] = useState(true);
  const [reloadingItems, setReloadingItems] = useState(false);
  // Set whenever an item editor closes: Edit items waits for a read that succeeds, so it
  // never opens on items the server may no longer hold.
  const [itemsStale, setItemsStale] = useState(false);
  const [adding, setAdding] = useState(false);
  const [workerStep, setWorkerStep] = useState<WorkerStep | null>(null);
  // The profile and account a person just linked prefill their next worker source.
  const [workerSeed, setWorkerSeed] = useState<WorkerSeed>({});
  const [acting, setActing] = useState<{ verb: Verb; source: KnowledgeSource } | null>(null);
  // An ended session keeps open dialogs and their input; no new action starts until sign-in.
  const expired = useStore((s) => s.sessionExpired);
  const blocked = busy || reloadingItems || expired;
  // Each pick sets a new object, so picking the note's source again moves the focus again.
  const [connection, setConnection] = useState<{ kind: string } | null>(null);
  const connectionKind = connection?.kind ?? null;
  const connectionNote = useRef<HTMLDivElement>(null);
  // The note appears at the list's end, away from the menu that opened it: its link takes
  // focus so a keyboard or screen-reader user lands on what appeared.
  useEffect(() => {
    if (connection) requestAnimationFrame(() => connectionNote.current?.querySelector("a")?.focus());
  }, [connection]);
  // Details is a read: any reader may open it.
  const [details, setDetails] = useState<string | null>(null);
  const id = { org, namespace };
  const reload = () => {
    // A fresh read shows the source's current state, so the connection hint has done its job.
    setConnection(null);
    setReading(true);
    setNonce((n) => n + 1);
  };

  // Signing in again after an ended session reads the list again, so a read the session's
  // end refused does not leave the section hidden.
  useAbortableEffect(
    async (signal, live) => {
      if (expired) {
        // A read the session's end cut short clears its busy marks; sign-in reads again.
        setReading(false);
        setReloadingItems(false);
        return;
      }
      setReading(true);
      try {
        const r = await listKnowledgeSources(id, { signal });
        if (!live()) return;
        setItemsStale(false);
        setState({
          kind: "ready",
          sources: r.sources,
          enabled: r.enabled,
          accepts: r.accepts_sources !== false,
          selfService: r.self_service !== false,
        });
      } catch (e) {
        if (!live()) return;
        if (isOpAbsent(e)) setState({ kind: "absent" });
        else if (e instanceof ApiError && e.status === 403) setState({ kind: "refused" });
        // An ended session keeps the list it showed; the read after sign-in replaces it.
        else if (e instanceof ApiError && e.status === 401)
          setState((prior) => (prior.kind === "ready" ? prior : { kind: "error", error: e }));
        else setState({ kind: "error", error: e });
      } finally {
        if (live()) {
          setReading(false);
          setReloadingItems(false);
        }
      }
    },
    [org, namespace, nonce, expired],
  );

  const menu = (s: KnowledgeSource): RowMenuItem[] => {
    // The server serves only removal for a worker source; the dashboard offers none.
    if (isWorkerSource(s)) return [];
    const connected = s.credential_mode === "connected";
    const owned = !!subject && connected && s.owned_by_caller === true;
    const act = (verb: Verb) => () => setActing({ verb, source: s });
    const check: RowMenuItem = { label: "Check", icon: "check", onSelect: act("check") };
    const sync: RowMenuItem = { label: "Sync now", icon: "refresh", onSelect: act("sync") };
    const rotate: RowMenuItem = { label: "Rotate credential", icon: "key", onSelect: act("rotate") };
    const retire: RowMenuItem = { label: "Retire", icon: "trash", danger: true, onSelect: act("retire") };
    // A place that takes no new source refuses a sync and a rotation: Check and Retire remain.
    const closed = state.kind === "ready" && !state.accepts;
    // An ended session gives every item a reason, which keeps each focusable; otherwise
    // another change on the page, or the read after an item editor closes, disables them.
    const disable = (items: RowMenuItem[]) =>
      items.map((item) => ({
        ...item,
        disabled: busy || reloadingItems,
        reason: item.reason ?? (expired ? "Sign in again to use this." : null),
      }));
    // The namespace's admin may check, sync or retire another person's connected source; only
    // its owner edits its items or manages its connection.
    if (connected && !(connectedManageable && owned))
      return manageable ? disable(closed ? [check, retire] : [check, sync, retire]) : [];
    // Apart from a connected source, the dashboard acts only on a shared source its
    // namespace reads. A crawl source's ops need an org admin and options the dashboard
    // does not edit, and a mode or access a later build wrote is not served, so only Retire
    // remains.
    const served = s.credential_mode === "shared" && s.access === "namespace";
    if (!connected) {
      if (!manageable) return [];
      if (!served) return disable([retire]);
    }
    // With self-service off the deployment refuses a rotation too; a sync still runs.
    const rotates = state.kind === "ready" && state.selfService && served;
    const items = closed ? [check, retire] : [check, sync, ...(rotates ? [rotate] : []), retire];
    // Editing items needs the source's details, which the server may withhold from an owner
    // whose account standing it cannot confirm; check, sync, retire and the connection stay.
    if (!closed && !detailsHidden(s) && ["gdrive", "notion", "linear"].includes(s.kind))
      items.splice(1, 0, {
        label: "Edit items",
        icon: "pencil",
        onSelect: act("edit"),
        reason: expired
          ? "Sign in again to edit items."
          : itemsStale && reading
            ? "Loading the current items."
            : itemsStale
              ? "Refresh sources to load the current items."
              : null,
      });
    if (!closed && owned)
      items.splice(items.indexOf(sync), 0, {
        label: "Manage connection",
        icon: "connect",
        onSelect: () => setConnection({ kind: s.kind }),
      });
    // Push notifications serve only a shared-credential source read by the whole namespace.
    if (!closed && served && ["gdrive", "notion", "linear"].includes(s.kind)) {
      items.splice(items.indexOf(sync) + 1, 0, { label: "Push notifications", icon: "refresh", onSelect: act("push") });
    }
    return disable(items);
  };
  const close = (v: boolean) => {
    if (!v) setActing(null);
  };

  // The Library's section hides while its list loads, on an empty place that takes
  // no source or that this caller can neither add to nor link a worker account in, and from
  // a non-admin when the list failed.
  const empty = state.kind === "ready" && state.sources.length === 0;
  const closedAndEmpty = empty && (!state.accepts || !state.selfService);
  const nothingForReader = empty && !canSetupWorkers;
  const loading = state.kind === "loading";
  const failedForReader = state.kind !== "ready" && !loading && !canAdd;
  if (section && (closedAndEmpty || nothingForReader || loading || failedForReader)) return null;
  const list = (
    <section ref={listFocus} aria-label={`Document sources · ${place.label}`} tabIndex={-1} className="space-y-1.5">
      {state.kind === "loading" && (
        <LoadingSkeleton label={`Loading the ${place.noun}'s document sources`}>
          <Skeleton className="h-4 w-1/2" />
        </LoadingSkeleton>
      )}
      {state.kind === "absent" && (
        <p className="text-xs text-text-muted">Document sources are not available on this deployment yet.</p>
      )}
      {state.kind === "refused" && (
        <p className="text-xs text-text-muted">Join the {place.noun} to see where its documents come from.</p>
      )}
      {state.kind === "error" && (
        <ListState kind="error" things="document sources" error={state.error} onRetry={reload} />
      )}
      {state.kind === "ready" && !state.enabled && <p className="text-xs text-text-muted">{SYNC_OFF}</p>}
      {state.kind === "ready" && !state.accepts && (
        <p className="text-xs text-text-muted">
          This {place.noun} takes no new document sources
          {manageable && state.sources.length > 0 ? "; retire these when they are no longer needed." : "."}
        </p>
      )}
      {state.kind === "ready" && state.accepts && !state.selfService && (
        <p className="text-xs text-text-muted">Adding document sources is turned off on this deployment.</p>
      )}
      {state.kind === "ready" && state.accepts && state.selfService && state.sources.length === 0 && (
        <p className="text-xs text-text-muted">
          No document sources.{" "}
          {canAdd
            ? `Add a source and Loom keeps the ${place.noun}'s documents in step with it.`
            : `The ${place.noun}'s writers and admins add them.`}
        </p>
      )}
      {state.kind === "ready" && state.sources.length > 0 && (
        <ul className="space-y-1.5" aria-label="Document sources" aria-busy={reading || reloadingItems || undefined}>
          {state.sources.map((s) => (
            <SourceRow key={s.name} s={s} items={menu(s)} onOpen={() => setDetails(s.name)} />
          ))}
        </ul>
      )}
      {canSetupWorkers && state.kind === "ready" && (
        <div className="flex flex-wrap gap-2">
          {canAdd && state.accepts && state.selfService && (
            <Button type="empty" htmlType="button" iconLeft="plus" disabled={blocked} onClick={() => setAdding(true)}>
              Add a source
            </Button>
          )}
          <WorkerSetupMenu
            admin={manageable}
            adds={canAdd && state.accepts && state.selfService}
            disabled={blocked}
            onPick={setWorkerStep}
          />
        </div>
      )}
      {workerStep && (
        <Suspense fallback={null}>
          {workerStep === "profiles" && (
            <WorkerProfilesDialog
              org={org}
              namespace={namespace}
              label={place.label}
              onClose={() => setWorkerStep(null)}
            />
          )}
          {workerStep === "link" && (
            <LinkWorkerAccountDialog
              org={org}
              namespace={namespace}
              label={place.label}
              seed={workerSeed}
              onClose={() => setWorkerStep(null)}
              onLinked={(seed) => {
                setWorkerSeed(seed);
                toast("Linked your worker account: add a worker source to read through it", "ok");
              }}
            />
          )}
          {workerStep === "add" && (
            <AddWorkerSourceDialog
              org={org}
              namespace={namespace}
              label={place.label}
              seed={workerSeed}
              canListProfiles={manageable}
              onClose={() => setWorkerStep(null)}
              onAdded={(name) => {
                toast(`Added ${name}`, "ok");
                reload();
              }}
            />
          )}
        </Suspense>
      )}
      {details && (
        <Suspense fallback={null}>
          <SourceDetailsDialog org={org} namespace={namespace} name={details} onClose={() => setDetails(null)} />
        </Suspense>
      )}
      {adding && (
        <Suspense fallback={null}>
          <AddSourceDialog
            open
            org={org}
            namespace={namespace}
            label={place.label}
            allowShared={manageable}
            onOpenChange={(v) => {
              if (!v) setAdding(false);
            }}
            onAdded={(name) => {
              toast(`Added ${name}`, "ok");
              reload();
            }}
          />
        </Suspense>
      )}
      {connectionKind && (
        <div ref={connectionNote} className="text-sm">
          <ExternalLink href={`/settings/connected-accounts?kind=${connectionKind}`}>
            Manage your connection
          </ExternalLink>{" "}
          Reconnecting replaces your connection and retires the sources that use it, with their imported copies: add
          them again afterwards.
        </div>
      )}
      {state.kind === "ready" && (
        <BusyButton type="secondary" htmlType="button" busy={reading} disabled={blocked} onClick={reload}>
          Refresh sources
        </BusyButton>
      )}
      {acting && (
        <Suspense fallback={null}>
          {acting.verb === "edit" && (
            <EditSourceItemsDialog
              org={org}
              namespace={namespace}
              source={acting.source}
              canManage={acting.source.credential_mode === "connected" ? connectedManageable : manageable}
              onCloseAutoFocus={(event) => {
                event.preventDefault();
                listFocus.current?.focus();
              }}
              onClose={() => {
                setActing(null);
                setReloadingItems(true);
                setItemsStale(true);
                reload();
              }}
              onUpdated={() => {
                toast(`Updated ${acting.source.name}`, "ok");
              }}
            />
          )}
          {acting.verb === "push" && (
            <SourcePushDialog
              org={org}
              namespace={namespace}
              name={acting.source.name}
              kind={acting.source.kind}
              onClose={() => setActing(null)}
            />
          )}
          {acting.verb === "check" && (
            <CheckSourceDialog
              open
              org={org}
              namespace={namespace}
              name={acting.source.name}
              connected={acting.source.credential_mode === "connected"}
              onOpenChange={close}
            />
          )}
          {acting.verb === "sync" && (
            <SyncNowDialog
              open
              org={org}
              namespace={namespace}
              name={acting.source.name}
              onOpenChange={close}
              onRequested={reload}
            />
          )}
          {acting.verb === "rotate" && (
            <RotateSourceDialog
              open
              org={org}
              namespace={namespace}
              name={acting.source.name}
              kind={acting.source.kind}
              onOpenChange={close}
              onRotated={() => {
                toast(`Replaced the credential of ${acting.source.name}`, "ok");
                reload();
              }}
            />
          )}
          {acting.verb === "retire" && (
            <RetireSourceDialog
              open
              org={org}
              namespace={namespace}
              name={acting.source.name}
              enabled={state.kind === "ready" && state.enabled}
              access={acting.source.access}
              onOpenChange={close}
              onRetired={reload}
            />
          )}
        </Suspense>
      )}
    </section>
  );
  if (!section) return list;
  const count = state.kind === "ready" ? state.sources.length : 0;
  const name = count > 0 ? `${section} (${count})` : section;
  const toggle = { "aria-expanded": open, "aria-controls": panelId, onClick: () => setOpen((v) => !v) };
  return (
    <>
      {/* A disclosure toggle; its icon alone, with a tooltip, on a phone, where the header
          has no room for another label. */}
      {phone ? (
        <IconButton icon="connect" label={name} {...toggle} />
      ) : (
        <Button type="empty" htmlType="button" iconRight={open ? "chevron-up" : "chevron-down"} {...toggle}>
          {name}
        </Button>
      )}
      {open &&
        panel &&
        createPortal(
          <section id={panelId} aria-labelledby={headingId} className="mb-6">
            <h2 id={headingId} ref={heading} tabIndex={-1} className="mb-2 text-sm font-semibold text-text">
              {section}
            </h2>
            {list}
          </section>,
          panel,
        )}
    </>
  );
}
