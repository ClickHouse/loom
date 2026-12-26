/**
 * The org's trackers in one place on the Repositories page — every tracker with its state
 * in plain words, the store it reads, the repositories it lists, its scopes and counts,
 * and a preview of one item as agents read it; when the deployment serves self-service,
 * Check for any caller of a registry tracker and, for its admin, Store… / Retire, Edit
 * mapping on an external database and Rotate on the one it reads or keeps for switching
 * back, and Edit audience for an admin of one of its private namespaces. Adding one
 * starts here too, for anyone signed in (not only a repository's maintainer), when the
 * deployment serves self-service. Reads the page's one `tracker.source.list`, and for an
 * admin of a namespace a tracker feeds, those trackers' stored credentials
 * (`credentials.list`, a call per hundred trackers).
 */
import { lazy, Suspense, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { checkTrackerSource, trackerItem, type TrackerItem } from "../api";
import { CredentialRows } from "../components/CredentialRows";
import { fmtInt, relativeTime } from "../lib/format";
import { humanizeError } from "../lib/errorWords";
import {
  canAdminister,
  feedUnfilled,
  freshnessOf,
  heldRole,
  keptLine,
  onLoom,
  operatorOwned,
  storeLine,
  TRACKER_PREVIEW_FIELDS,
  trackerAnchor,
  trackerStatus,
  trackerVerbs,
  UNFILLED_BADGE,
  UNFILLED_NOTE,
  type TrackerSource,
  type TrackerSourceCheckResult,
  type TrackerTone,
} from "../lib/trackerSources";
import { useStore } from "../lib/state";
import { toast } from "../components/Toast";
import { Loading, SectionHeading, TipTarget } from "../components/ui";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";

const ContractReportView = lazy(() =>
  import("../flows/TrackerSourceDialogs").then((m) => ({ default: m.ContractReportView })),
);
const RotateCredentialDialog = lazy(() =>
  import("../flows/TrackerSourceDialogs").then((m) => ({ default: m.RotateCredentialDialog })),
);
const RetireSourceDialog = lazy(() =>
  import("../flows/TrackerSourceDialogs").then((m) => ({ default: m.RetireSourceDialog })),
);
const EditMappingDialog = lazy(() =>
  import("../flows/TrackerSourceDialogs").then((m) => ({ default: m.EditMappingDialog })),
);
const EditAudienceDialog = lazy(() =>
  import("../flows/TrackerSourceDialogs").then((m) => ({ default: m.EditAudienceDialog })),
);
const EditStoreDialog = lazy(() =>
  import("../flows/TrackerSourceDialogs").then((m) => ({ default: m.EditStoreDialog })),
);
const AudienceChecks = lazy(() => import("../flows/TrackerSourceDialogs").then((m) => ({ default: m.AudienceChecks })));

const TONE_STATE: Record<TrackerTone, BadgeState> = {
  ok: "success",
  warn: "warning",
  danger: "danger",
  muted: "neutral",
};

export function TrackersPanel({
  org,
  sources,
  selfService,
  loading,
  onAdd,
  onChanged,
}: {
  org: string;
  sources: TrackerSource[];
  selfService: boolean;
  loading: boolean;
  onAdd: () => void;
  onChanged: () => void;
}) {
  // The trackers that feed a namespace the caller administers: their credentials' rows.
  const administered = sources.filter((s) => s.namespaces.some((n) => heldRole(n) === "admin"));
  return (
    <section aria-labelledby="trackers-heading" className="mt-8">
      <div className="flex flex-wrap items-end justify-between gap-3 mb-3">
        {/* A mentor hint about trackers lands here (data-focus-key, views/assistant/cards/planes.ts). */}
        <div className="min-w-0" data-focus-key="trackers-heading">
          <SectionHeading level={2} id="trackers-heading" label="Trackers" focusable />
          <p className="text-xs text-text-muted max-w-2xl">
            ClickHouse databases of issues, PRs and incidents that Loom reads live. A repository links to one, and
            agents in its checkout see its issues.
          </p>
        </div>
      </div>
      {loading && <Loading layout="inline" label="Loading the trackers" />}
      {!loading && sources.length === 0 && (
        <div className="rounded-lg border border-dashed border-border p-4 text-sm text-text-muted flex flex-wrap items-center gap-3">
          <span className="min-w-0 flex-1">
            No tracker is connected yet.
            {selfService
              ? " Add one: create a few views in your ClickHouse, give Loom a read-only user, and link the repositories it covers."
              : " Ask the operator to connect one."}
          </span>
          {selfService && org && (
            <Button type="secondary" htmlType="button" iconLeft="plus" onClick={onAdd}>
              Add a tracker
            </Button>
          )}
        </div>
      )}
      {sources.length > 0 && (
        <ul className="space-y-2" aria-label="Trackers">
          {sources.map((s) => (
            <TrackerRow
              key={s.name}
              org={org}
              s={s}
              checkable={selfService && s.origin === "registry"}
              admin={canAdminister(s, selfService)}
              onChanged={onChanged}
            />
          ))}
        </ul>
      )}
      {administered.length > 0 && (
        <div className="mt-3">
          <CredentialRows
            org={org}
            holders={administered.map((s) => ({ kind: "tracker_source" as const, name: s.name }))}
            label="Trackers' stored credentials"
          />
        </div>
      )}
    </section>
  );
}

function TrackerRow({
  org,
  s,
  checkable,
  admin,
  onChanged,
}: {
  org: string;
  s: TrackerSource;
  /** The dashboard can manage it at all: the server has the ops, and the registry holds it. */
  checkable: boolean;
  admin: boolean;
  onChanged: () => void;
}) {
  const status = trackerStatus(s);
  const whoami = useStore((st) => st.whoami);
  const verbs = trackerVerbs(s, org, whoami);
  const f = freshnessOf(s);
  const unfilled = feedUnfilled(s);
  const repos = [...new Set(s.namespaces.flatMap((n) => n.repos))];
  const [check, setCheck] = useState<{ busy: boolean; result?: TrackerSourceCheckResult; error?: string }>({
    busy: false,
  });
  const loom = onLoom(s);
  const kept = keptLine(s);
  const [dialog, setDialog] = useState<"rotate" | "retire" | "mapping" | "audience" | "store" | null>(null);
  const runCheck = async () => {
    setCheck({ busy: true });
    try {
      setCheck({ busy: false, result: await checkTrackerSource(org, s.name) });
    } catch (e) {
      setCheck({ busy: false, error: humanizeError(e) });
    }
  };
  return (
    <li id={trackerAnchor(s.name)} className="rounded-lg border border-border bg-surface p-3 scroll-mt-20">
      <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-medium">{s.name}</span>
            <TipTarget tip={status.detail}>
              <Badge text={status.label} state={TONE_STATE[status.tone]} size="sm" />
            </TipTarget>
            {unfilled && <Badge text={UNFILLED_BADGE} state="warning" size="sm" />}
            <span className="text-xs text-text-muted">
              {operatorOwned(s) ? "set up by the operator" : "added from the dashboard"}
            </span>
            {/* Loom's store, or how its external database is read: mapped tables or loom's views */}
            <span className="text-xs text-text-muted">
              · {storeLine(s)}
              {kept && ` · ${kept}`}
            </span>
          </div>
          {!loom && (
            <p className="text-xs text-text-muted mt-0.5 break-words">
              <span className="font-mono">{s.database || "—"}</span>
              {s.host ? (
                <>
                  {" "}
                  on <span className="font-mono">{s.host}</span>
                </>
              ) : null}
              {f && (
                <>
                  {" "}
                  · {fmtInt(f.issues)} issues · {fmtInt(f.prs)} PRs
                  {f.last_refresh_at ? ` · refreshed ${relativeTime(f.last_refresh_at)}` : ""}
                </>
              )}
            </p>
          )}
          {unfilled && <p className="text-xs text-text-muted mt-1">{UNFILLED_NOTE}</p>}
          {status.tone !== "ok" && (
            <p className={`text-xs mt-1 ${status.tone === "danger" ? "text-danger" : "text-text-muted"}`}>
              {status.detail}
            </p>
          )}
          <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-xs text-text-muted">
            <span>
              Lists:{" "}
              {repos.length
                ? repos.map((r) => (
                    <span key={r} className="font-mono text-text mr-2">
                      {r}
                    </span>
                  ))
                : "no repository"}
            </span>
            <span>
              Scopes:{" "}
              {s.namespaces.map((n) => (
                <span key={n.namespace} className="mr-2">
                  <span className="text-text">{n.classification === "restricted" ? "private" : "public"}</span>{" "}
                  <span className="font-mono">{n.namespace}</span>
                </span>
              ))}
            </span>
          </div>
        </div>
        {checkable && (
          <div className="flex flex-wrap items-center gap-2">
            {/* tracker.source.check is a viewer read: anyone may run it. */}
            <Button type="empty" htmlType="button" loading={check.busy} onClick={() => void runCheck()}>
              Check now
            </Button>
            {admin && (
              <>
                {/* A tracker on Loom's store has no tables to map; one that keeps its external
                    database rotates the credential it keeps for switching back */}
                {!loom && (
                  <Button type="empty" htmlType="button" disabled={!verbs.manage} onClick={() => setDialog("mapping")}>
                    Edit mapping
                  </Button>
                )}
                {(!loom || s.host) && (
                  <Button type="empty" htmlType="button" disabled={!verbs.manage} onClick={() => setDialog("rotate")}>
                    Rotate credential
                  </Button>
                )}
                <Button type="empty" htmlType="button" disabled={!verbs.manage} onClick={() => setDialog("store")}>
                  Store…
                </Button>
                <Button type="danger" htmlType="button" disabled={!verbs.manage} onClick={() => setDialog("retire")}>
                  Retire
                </Button>
                {verbs.reason && <span className="text-xs text-text-muted basis-full">{verbs.reason}</span>}
              </>
            )}
            {/* Admin of one private namespace is enough: the audience is that namespace's */}
            {verbs.audience.length > 0 && (
              <Button type="empty" htmlType="button" onClick={() => setDialog("audience")}>
                Edit audience
              </Button>
            )}
          </div>
        )}
      </div>
      {check.error && (
        <p className="mt-2 text-xs text-danger" role="alert">
          {check.error}
        </p>
      )}
      {check.result && (
        <div className="mt-3 border-t border-border pt-3" role="status">
          {!check.result.reachable ? (
            <>
              <p className="text-xs text-danger">Couldn't reach it: {check.result.contract.summary}</p>
              {check.result.audiences && check.result.audiences.length > 0 && (
                <Suspense fallback={null}>
                  <div className="mt-2">
                    <AudienceChecks checks={check.result.audiences} />
                  </div>
                </Suspense>
              )}
            </>
          ) : (
            <Suspense fallback={null}>
              <ContractReportView
                report={check.result.contract}
                templates={check.result.view_templates}
                audiences={check.result.audiences}
                readiness={check.result.readiness}
                ids={check.result}
                store={check.result}
              />
            </Suspense>
          )}
        </div>
      )}
      <ItemPreview org={org} s={s} />
      {dialog === "store" && (
        <Suspense fallback={null}>
          <EditStoreDialog
            open
            onOpenChange={(v) => {
              if (!v) setDialog(null);
            }}
            org={org}
            source={s}
            onSwitched={onChanged}
          />
        </Suspense>
      )}
      {dialog === "rotate" && (
        <Suspense fallback={null}>
          <RotateCredentialDialog
            open
            onOpenChange={(v) => {
              if (!v) setDialog(null);
            }}
            org={org}
            name={s.name}
            onRotated={() => {
              toast(`${s.name}: credential rotated; reads reconnect with it`, "ok");
              onChanged();
            }}
          />
        </Suspense>
      )}
      {dialog === "mapping" && (
        <Suspense fallback={null}>
          <EditMappingDialog
            open
            onOpenChange={(v) => {
              if (!v) setDialog(null);
            }}
            org={org}
            source={{
              name: s.name,
              database: s.database,
              mode: s.mode === "loom" ? undefined : s.mode,
              mapping: s.mapping,
              repos,
            }}
            onSaved={() => {
              toast(`${s.name}: mapping saved; reads follow within a minute`, "ok");
              onChanged();
            }}
          />
        </Suspense>
      )}
      {dialog === "audience" && (
        <Suspense fallback={null}>
          <EditAudienceDialog
            open
            onOpenChange={(v) => {
              if (!v) setDialog(null);
            }}
            org={org}
            name={s.name}
            namespaces={s.namespaces}
            choices={verbs.audience}
            onSaved={() => {
              toast(`${s.name}: audience saved`, "ok");
              onChanged();
            }}
          />
        </Suspense>
      )}
      {dialog === "retire" && (
        <Suspense fallback={null}>
          <RetireSourceDialog
            open
            onOpenChange={(v) => {
              if (!v) setDialog(null);
            }}
            org={org}
            name={s.name}
            namespaces={s.namespaces.map((n) => n.namespace)}
            onRetired={(ns) => {
              toast(`${s.name} retired${ns.length ? ` · ${ns.join(", ")}` : ""}`, "ok");
              onChanged();
            }}
          />
        </Suspense>
      )}
    </li>
  );
}

/** One item of the tracker as `tracker.item` returns it to agents: the namespace to read it
 *  in (the row's own, the first by default) and its number, then exactly the preview fields,
 *  and on Loom's store the source its document was synced from. */
function ItemPreview({ org, s }: { org: string; s: TrackerSource }) {
  const [open, setOpen] = useState(false);
  const [namespace, setNamespace] = useState(s.namespaces[0]?.namespace ?? "");
  const [number, setNumber] = useState("");
  // `asked`: the number the shown answer is for, whatever the field holds since
  const [state, setState] = useState<{
    busy: boolean;
    asked?: number;
    item?: TrackerItem | null;
    error?: string;
  }>({ busy: false });
  const n = Number(number);
  const valid = Number.isInteger(n) && n > 0;
  const read = async () => {
    setState({ busy: true });
    try {
      const out = await trackerItem({ org, namespace }, [n]);
      setState({
        busy: false,
        asked: n,
        ...(out.tracker_unavailable ? { error: "The tracker could not be read." } : { item: out.items[0] ?? null }),
      });
    } catch (e) {
      setState({ busy: false, error: humanizeError(e) });
    }
  };
  if (s.namespaces.length === 0) return null;
  if (!open)
    return (
      <Button type="empty" htmlType="button" className="mt-2" onClick={() => setOpen(true)}>
        Preview item
      </Button>
    );
  const synced = state.item?.evidence?.synced_from?.name;
  return (
    // biome-ignore lint/a11y/useSemanticElements: a labelled group of one read's controls and its answer
    <div
      role="group"
      aria-label={`Preview an item of ${s.name}`}
      className="mt-3 border-t border-border pt-3 space-y-2"
    >
      <ChoiceGroup
        label="Namespace"
        inline
        value={namespace}
        onChange={setNamespace}
        disabled={s.namespaces.length === 1}
        options={s.namespaces.map((ns) => ({ value: ns.namespace, label: ns.namespace }))}
      />
      <div className="flex flex-wrap items-end gap-2">
        <TextField
          label="Number"
          className="w-36"
          inputMode="numeric"
          value={number}
          onChange={(v) => setNumber(v.replace(/\D/g, ""))}
        />
        <Button
          type="secondary"
          htmlType="button"
          loading={state.busy}
          disabled={!valid || state.busy}
          onClick={() => void read()}
        >
          Preview
        </Button>
      </div>
      {state.error && (
        <p className="text-xs text-danger" role="alert">
          {state.error}
        </p>
      )}
      {state.item === null && <p className="text-xs text-text-muted">The tracker has no item {state.asked}.</p>}
      {state.item && (
        <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-0.5 text-xs" aria-label="Item preview">
          {TRACKER_PREVIEW_FIELDS.map((field) => (
            <div key={field} className="contents">
              <dt className="text-text-muted">{field}</dt>
              <dd className="m-0 break-words font-mono">{String(state.item?.[field] ?? "")}</dd>
            </div>
          ))}
          {onLoom(s) && (
            <div className="contents">
              <dt className="text-text-muted">synced from</dt>
              <dd className="m-0 break-words font-mono">{synced || "—"}</dd>
            </div>
          )}
        </dl>
      )}
    </div>
  );
}
