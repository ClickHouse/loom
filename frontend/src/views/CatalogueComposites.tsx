import { lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { listComposites, removeComposite, type CompositeEntry } from "../api/composites";
import { confirmAction } from "../components/ConfirmDialog";
import { Alert } from "../components/ui/Alert";
import { ListState } from "../components/ui/ListState";
import { Loading, Panel, SectionHeading } from "../components/ui";
import { digestShort, entryDiff, stateLabel } from "../lib/composites";
import { errorLine } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import type { PlaceNoun } from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/opAbsent";
import { ChangeList, ParamTable, PartList } from "./CompositeParts";

const CompositeApproveDialog = lazy(() =>
  import("../flows/CompositeApproveDialog").then((m) => ({ default: m.CompositeApproveDialog })),
);
const CompositeFromFileDialog = lazy(() =>
  import("../flows/CompositeFromFileDialog").then((m) => ({ default: m.CompositeFromFileDialog })),
);

/** What an admin's empty section says, before the op that adds one. */
export const compositesEmpty = (noun: PlaceNoun) =>
  `No composite read in this ${noun} yet. Add one from a file, or call`;

export const SERVING_UNCHANGED = "The serving version is unchanged.";
export const NOTHING_SERVES = "Nothing serves under this name.";
export const REMOVE_MESSAGE =
  "Its card is withdrawn, calls to it answer as an unknown operation, and its pending version is removed too.";
/** Why the section offers no change to a caller the tab took as admin and the list did not. */
export const adminRoleNeeded = (noun: PlaceNoun) =>
  `Changing composite reads needs the admin role on this ${noun}, which this read did not find for you.`;

type Read =
  | { kind: "loading" }
  | { kind: "error"; error: unknown }
  | { kind: "absent" }
  | { kind: "ready"; composites: CompositeEntry[]; notAdmin: boolean };

/**
 * The Catalogue tab's Composite reads: each approved composite read with its parameters,
 * parts and call, and, to a namespace admin, each pending version with its parts' requests
 * and what it changes from the serving one, to approve or discard. A namespace admin adds
 * one from a file and removes one, which withdraws its card. It reads when the tab shows it,
 * on each of the tab's reads (`refresh`), after a save, and after an approval or a removal,
 * which call `onChanged` so the tab reads the catalogue and this list again. A server that
 * does not serve the list hides the section, as does a reader's empty list. The pending
 * versions and the changes show only when the list's own answer took the caller as admin;
 * where the tab took the caller as admin and the list did not, a line says why, and the
 * section shows even with an empty list.
 */
export function CatalogueComposites({
  org,
  namespace,
  noun,
  admin,
  refresh,
  onChanged,
}: {
  org: string;
  namespace: string;
  noun: PlaceNoun;
  /** The catalogue's read took the caller as the namespace's admin: the list asks for the
   *  pending versions, and offers Add from file, Approve, Discard this version and Remove,
   *  which all need that grant, unless its own answer did not take the caller as admin. */
  admin: boolean;
  /** The tab's read count: Refresh and `onChanged` bump it, and the list is read again. */
  refresh: number;
  /** An approval or a removal changed the catalogue's cards. */
  onChanged: () => void;
}) {
  const id = { org, namespace };
  const [read, setRead] = useState<Read>({ kind: "loading" });
  const [nonce, setNonce] = useState(0);
  const [adding, setAdding] = useState(false);
  const [approving, setApproving] = useState<CompositeEntry | null>(null);
  const [saved, setSaved] = useState("");
  const [error, setError] = useState<string | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await listComposites({ org, namespace }, admin, { signal });
        // The list serves pending versions to the callers the composite changes admit, and
        // names `include_pending` in `applied` to any other who asks, such as a platform
        // admin the catalogue counts as admin on a namespace where those changes refuse them.
        const notAdmin = answer.applied?.some((a) => a.field === "include_pending") ?? false;
        if (live()) setRead({ kind: "ready", composites: answer.composites, notAdmin });
      } catch (e) {
        if (live()) setRead(isOpAbsent(e) ? { kind: "absent" } : { kind: "error", error: e });
      }
    },
    [org, namespace, admin, refresh, nonce],
  );
  const again = () => setNonce((n) => n + 1);

  const remove = async (entry: CompositeEntry, serving: boolean) => {
    const discard = entry.state === "pending";
    const ok = await confirmAction(
      discard
        ? {
            title: `Discard version ${digestShort(entry.digest)} of ${entry.name}?`,
            message: serving ? SERVING_UNCHANGED : NOTHING_SERVES,
            confirmLabel: "Discard",
            danger: true,
          }
        : { title: `Remove ${entry.name}?`, message: REMOVE_MESSAGE, confirmLabel: "Remove", danger: true },
    );
    if (!ok) return;
    setError(null);
    setSaved("");
    try {
      await removeComposite(id, entry.name, discard ? entry.digest : undefined);
      onChanged();
    } catch (e) {
      setError(errorLine(e));
    }
  };

  if (read.kind === "absent") return null;
  if (read.kind === "loading") return <Loading label="Loading composite reads" />;
  if (read.kind === "error")
    return <ListState kind="error" things="the composite reads" error={read.error} onRetry={again} />;
  const entries = [...read.composites].sort(
    (a, b) => a.name.localeCompare(b.name) || Number(b.state === "approved") - Number(a.state === "approved"),
  );
  // The tab's answer and the list's both took the caller as admin.
  const acts = admin && !read.notAdmin;
  // The tab's answer took the caller as admin and the list's did not: the line says why the
  // section offers no change. The tab passes no admin while its own notice shows.
  const refused = admin && read.notAdmin;
  if (!entries.length && !admin) return null;
  const serving = new Map(entries.filter((e) => e.state === "approved").map((e) => [e.name, e]));
  return (
    <section className="space-y-2" aria-label="Composite reads">
      <SectionHeading
        label="Composite reads"
        level={3}
        count={entries.length}
        actions={
          acts ? (
            <Button
              type="secondary"
              htmlType="button"
              iconLeft="upload"
              onClick={() => {
                setSaved("");
                setAdding(true);
              }}
            >
              Add from file
            </Button>
          ) : undefined
        }
      />
      {refused && <p className="text-sm text-text-muted">{adminRoleNeeded(noun)}</p>}
      {/* Mounted before it has text, so a saved line is announced. */}
      <div role="status" className="text-sm text-text-muted">
        {saved}
      </div>
      {error && <Alert role="alert" state="danger" text={error} />}
      {!entries.length ? (
        !refused && (
          <p className="text-sm text-text-muted">
            {compositesEmpty(noun)} <code>knowledge.composite.set</code>.
          </p>
        )
      ) : (
        <ul className="space-y-3">
          {entries.map((entry) => {
            const approved = serving.get(entry.name) ?? null;
            const pending = entry.state === "pending";
            return (
              <li key={`${entry.name}/${entry.digest}`}>
                <Panel as="section" aria-label={`${entry.name}, ${stateLabel(entry)}`} className="space-y-2 text-sm">
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    <span className="font-medium">{entry.name}</span>
                    <span className="text-text-muted">{stateLabel(entry)}</span>
                    {acts && (
                      <span className="ml-auto flex gap-2">
                        {pending ? (
                          <>
                            <Button type="primary" htmlType="button" onClick={() => setApproving(entry)}>
                              Approve
                            </Button>
                            <Button type="secondary" htmlType="button" onClick={() => void remove(entry, !!approved)}>
                              Discard this version
                            </Button>
                          </>
                        ) : (
                          <Button type="secondary" htmlType="button" onClick={() => void remove(entry, true)}>
                            Remove
                          </Button>
                        )}
                      </span>
                    )}
                  </div>
                  <p className="m-0">{entry.description}</p>
                  <ParamTable entry={entry} />
                  <PartList entry={entry} detail={pending} />
                  {pending && approved && <ChangeList lines={entryDiff(approved, entry)} />}
                  {!pending && (
                    <pre className="m-0 overflow-x-auto whitespace-pre-wrap break-words font-mono text-xs">
                      {JSON.stringify({ op: "live.query", arguments: { calls: [{ id: "1", ...entry.example }] } })}
                    </pre>
                  )}
                </Panel>
              </li>
            );
          })}
        </ul>
      )}
      {adding && (
        <Suspense fallback={null}>
          <CompositeFromFileDialog
            id={id}
            onClose={() => setAdding(false)}
            onSaved={(line) => {
              setAdding(false);
              setSaved(line);
              again();
            }}
          />
        </Suspense>
      )}
      {approving && (
        <Suspense fallback={null}>
          <CompositeApproveDialog
            id={id}
            entry={approving}
            approved={serving.get(approving.name) ?? null}
            onClose={() => setApproving(null)}
            onApproved={() => {
              setApproving(null);
              onChanged();
            }}
          />
        </Suspense>
      )}
    </section>
  );
}
