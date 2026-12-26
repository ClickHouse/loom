/**
 * One live source, opened from its list row: its summary, the checklist with Check, the
 * active and pending spec, the approved operations with whose credential each reads and
 * their probe state, the entity catalogues its spec declares, and health.
 * Everything comes from the list row; only Check calls the server, and the actions open
 * the tab's dialogs, or for a held catalogue partition its confirmation. A reader below
 * namespace admin sees no checklist, pending spec, held partition, health or action, as the
 * row carries none.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { checkLiveSource, type LiveSourceRow } from "../../api/live";
import { ColumnValue } from "../../components/ColumnValue";
import { CredentialRows } from "../../components/CredentialRows";
import { Alert } from "../../components/ui/Alert";
import { BusyButton } from "../../components/ui/BusyButton";
import { Chip } from "../../components/ui/Chip";
import { ListTime } from "../../components/ui/ListTime";
import { MetaList, MetaRow } from "../../components/ui/Meta";
import { CatalogueHeldDialog, type HeldPartitionRef } from "../../flows/live/CatalogueHeldDialog";
import { TIER_LABEL, tierLine } from "../../lib/environmentTiers";
import { refusalLine } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import { rateWords } from "../../lib/knowledgeSources";
import {
  breakerLine,
  catalogueChip,
  catalogueDetailLine,
  catalogueDropWords,
  CHECKING,
  MAY_HAVE_FINISHED,
  modeLine,
  outcomeTitle,
  paramText,
  probeState,
  reapproveLine,
  reapproving,
  refusalReason,
  sealsCredential,
  shortDigest,
  stateLine,
  unanswered,
} from "../../lib/liveSources";
import { outcomeSummary } from "../../lib/sourceHealthWords";
import { CheckItems, SpecDiffView } from "./LiveParts";

/** What a detail's action opens: a dialog the tab holds. */
export type LiveAction = "edit" | "rotate" | "remove" | "set_spec" | "approve";

const ABSENT = "—";

export function LiveSourceDetail({
  id,
  row,
  admin,
  reload,
  onAction,
}: {
  id: { org: string; namespace: string };
  row: LiveSourceRow;
  admin: boolean;
  /** Reads the list again; answers its rows, or null when the read failed. */
  reload: () => Promise<LiveSourceRow[] | null>;
  onAction: (action: LiveAction) => void;
}) {
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<HeldPartitionRef | null>(null);
  const [heldNote, setHeldNote] = useState<string | null>(null);
  const mounted = useMounted();
  const breaker = breakerLine(row);

  const check = async () => {
    setChecking(true);
    setError(null);
    const before = row.checked_at;
    try {
      await checkLiveSource(id, row.name);
      await reload();
    } catch (e) {
      if (unanswered(e)) {
        // The server may have finished: the row read again says whether it did.
        const now = (await reload())?.find((r) => r.name === row.name);
        if (mounted.current) setError(now && now.checked_at !== before ? MAY_HAVE_FINISHED : refusalLine(e));
      } else {
        // A check that timed out still moved `checked_at`: the row is read again.
        if (refusalReason(e) === "check_timeout") void reload();
        if (mounted.current) setError(refusalLine(e));
      }
    } finally {
      if (mounted.current) setChecking(false);
    }
  };

  const pending = row.pending ?? null;
  return (
    <div className="space-y-4 py-2">
      <MetaList>
        <MetaRow label="Engine">{row.engine}</MetaRow>
        <MetaRow label="State">{stateLine(row, admin)}</MetaRow>
        {row.tier_check && row.tier_check.state !== "mismatch" && (
          <MetaRow label={TIER_LABEL}>
            {tierLine(row.tier_check, "registration") || ABSENT}
            {row.tier_check.override?.reason && (
              <span className="block text-xs text-text-muted">{`Override reason: ${row.tier_check.override.reason}`}</span>
            )}
          </MetaRow>
        )}
        <MetaRow label="Last passing check">
          {row.check_ok_at ? <ListTime time={row.check_ok_at} quiet /> : ABSENT}
        </MetaRow>
        {row.host && (
          <MetaRow label="Host" mono>
            {`${row.host}${row.port != null ? `:${row.port}` : ""}`}
          </MetaRow>
        )}
        {row.login && (
          <MetaRow label="Login" mono>
            {row.login}
          </MetaRow>
        )}
        {row.worker_id && (
          <MetaRow label="Source worker" mono>
            {row.worker_id}
          </MetaRow>
        )}
        {row.profile_digest && (
          <MetaRow label="Live profile" mono>
            <span title={row.profile_digest}>{shortDigest(row.profile_digest)}</span>
          </MetaRow>
        )}
        {row.account_profile_digest && (
          <MetaRow label="Account profile" mono>
            <span title={row.account_profile_digest}>{shortDigest(row.account_profile_digest)}</span>
          </MetaRow>
        )}
        {row.placement_values?.length ? (
          <MetaRow label="Placement values" mono>
            {row.placement_values.join(", ")}
          </MetaRow>
        ) : null}
        {row.engine !== "mapped" && (
          <MetaRow label="Tables" mono>
            {row.objects.join(", ") || ABSENT}
          </MetaRow>
        )}
      </MetaList>

      {admin && (
        <section className="space-y-2">
          <h3 className="m-0 text-sm font-semibold">Checklist</h3>
          {row.checks?.length ? (
            <CheckItems checks={row.checks} />
          ) : (
            <p className="m-0 text-sm text-text-muted">No checklist recorded.</p>
          )}
          <div className="flex flex-wrap items-center gap-2">
            <BusyButton type="secondary" htmlType="button" busy={checking} onClick={() => void check()}>
              Check
            </BusyButton>
            {/* Mounted before it has text, so the line is announced. */}
            <span role="status" className="text-sm text-text-muted">
              {checking ? CHECKING : ""}
            </span>
          </div>
          {error && <Alert role="alert" state="danger" text={error} />}
        </section>
      )}

      <section className="space-y-2">
        <h3 className="m-0 text-sm font-semibold">Spec</h3>
        <MetaList>
          <MetaRow label="Active spec" mono>
            {row.active_spec ? <span title={row.active_spec}>{shortDigest(row.active_spec)}</span> : "none"}
          </MetaRow>
          {row.pending_spec && row.pending_spec !== row.active_spec && (
            <MetaRow label="Pending spec" mono>
              <span title={row.pending_spec}>{shortDigest(row.pending_spec)}</span>
            </MetaRow>
          )}
        </MetaList>
        {admin && pending && (
          <div className="space-y-2">
            {pending.set_by && (
              <p className="m-0 text-sm">
                {`Set by ${pending.set_by}`}
                {pending.set_at && (
                  <>
                    {", "}
                    <ListTime time={pending.set_at} quiet />
                  </>
                )}
              </p>
            )}
            {reapproving(row) ? (
              <p className="m-0 text-sm">{reapproveLine(pending.digest)}</p>
            ) : (
              <SpecDiffView diff={pending.diff} hostsAdded={pending.hosts_added} />
            )}
          </div>
        )}
        {admin && (
          <div className="flex flex-wrap gap-2">
            {pending && (
              <Button type="primary" htmlType="button" onClick={() => onAction("approve")}>
                {`Approve spec ${shortDigest(pending.digest)}`}
              </Button>
            )}
            <Button type="secondary" htmlType="button" onClick={() => onAction("set_spec")}>
              Set spec
            </Button>
          </div>
        )}
      </section>

      <section className="space-y-2">
        <h3 className="m-0 text-sm font-semibold">Operations</h3>
        {row.operations.length === 0 ? (
          <p className="m-0 text-sm text-text-muted">No approved operations.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="native-table text-xs" aria-label={`Operations of ${row.name}`}>
              <thead>
                <tr>
                  <th scope="col">Operation</th>
                  <th scope="col">Kind</th>
                  <th scope="col">Reads as</th>
                  <th scope="col">Parameters</th>
                  <th scope="col">Columns</th>
                  <th scope="col">Probe</th>
                </tr>
              </thead>
              <tbody>
                {row.operations.map((op) => {
                  const probe = probeState(op);
                  return (
                    <tr key={op.id} className="border-t border-border align-top">
                      <td>
                        <div className="font-mono break-all">{op.address}</div>
                        {op.title && <div className="text-text-muted">{op.title}</div>}
                      </td>
                      <td>{op.kind}</td>
                      <td>{modeLine(op)}</td>
                      <td>
                        {op.params.length ? (
                          <ul className="m-0 list-none p-0">
                            {op.params.map((p) => (
                              <li key={p.name}>{paramText(p)}</li>
                            ))}
                          </ul>
                        ) : (
                          ABSENT
                        )}
                      </td>
                      <td className="font-mono">
                        {op.columns.length ? op.columns.map((c) => `${c.name} ${c.type}`).join(", ") : ABSENT}
                      </td>
                      <td>
                        {probe.since !== null ? (
                          <>
                            {"failing since "}
                            <ListTime time={probe.since} quiet />
                            {": "}
                            <span title={probe.code}>{probe.text}</span>
                          </>
                        ) : (
                          <span title={probe.code || undefined}>{probe.text}</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {(row.catalogues?.length ?? 0) > 0 && (
        <section className="space-y-2">
          <h3 className="m-0 text-sm font-semibold">Catalogues</h3>
          <ul aria-label={`Catalogues of ${row.name}`} className="m-0 list-none space-y-3 p-0">
            {(row.catalogues ?? []).map((c) => {
              const reads = admin ? catalogueDetailLine(c) : null;
              const dropped = catalogueDropWords(c.dropped);
              const held = c.partitions.flatMap((p) => (p.held ? [{ ...p, held: p.held }] : []));
              return (
                <li key={c.operation} className="space-y-1 text-sm">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono">{c.operation}</span>
                    <span className="text-text-muted">{`→ ${c.entity_kind || ABSENT}`}</span>
                    <Chip label={catalogueChip(c.state)} />
                  </div>
                  <div className="text-xs">
                    <span className="tabular">{`${c.rows.toLocaleString()} records`}</span>
                    {", last accepted "}
                    {c.last_accepted_at ? <ListTime time={c.last_accepted_at} quiet /> : "never"}
                    {c.failures > 0 && `, ${c.failures} failed ${c.failures === 1 ? "run" : "runs"} in a row`}
                  </div>
                  {reads && <div className="font-mono text-xs break-words">{reads}</div>}
                  {admin && c.partitions.length > 0 && (
                    <div className="text-xs">
                      {"Partitions: "}
                      {c.partitions.map((p) => `${p.name || "one partition"} ${p.rows.toLocaleString()}`).join(", ")}
                    </div>
                  )}
                  {admin && held.length > 0 && (
                    <ul aria-label={`Held partitions of ${c.operation}`} className="m-0 list-none space-y-1 p-0">
                      {held.map(({ name, held: h }) => (
                        <li key={name} className="flex flex-wrap items-center gap-2 text-xs">
                          <span>
                            {`Held ${name || "one partition"}: ${h.accepted.toLocaleString()} accepted, `}
                            {`${h.proposed.toLocaleString()} proposed, since `}
                            <ListTime time={h.first_held_at} quiet />
                            {h.agreeing_runs > 0 &&
                              `, ${h.agreeing_runs} agreeing ${h.agreeing_runs === 1 ? "run" : "runs"}`}
                          </span>
                          <Button
                            type="secondary"
                            htmlType="button"
                            onClick={() => {
                              setHeldNote(null);
                              setConfirming({ source: row.name, operation: c.operation, partition: name });
                            }}
                          >
                            Confirm
                          </Button>
                        </li>
                      ))}
                    </ul>
                  )}
                  {admin && c.last_error_text && <p className="m-0 text-xs text-warn">{c.last_error_text}</p>}
                  {admin && dropped && <div className="text-xs text-text-muted">{`Left out: ${dropped}`}</div>}
                </li>
              );
            })}
          </ul>
          {/* Mounted before it has text, so a confirmation's outcome is announced. */}
          <span role="status" className="text-sm text-text-muted">
            {heldNote ?? ""}
          </span>
        </section>
      )}
      {confirming && (
        <CatalogueHeldDialog
          id={id}
          held={confirming}
          reload={reload}
          onClose={(note) => {
            setConfirming(null);
            if (note) setHeldNote(note);
          }}
        />
      )}

      {admin && (breaker || row.outcomes_24h || row.rate) && (
        <section className="space-y-2">
          <h3 className="m-0 text-sm font-semibold">Health</h3>
          <MetaList>
            <MetaRow label="Breaker">{breaker?.words ?? ABSENT}</MetaRow>
            <MetaRow label="Opened at">{row.opened_at ? <ListTime time={row.opened_at} quiet /> : ABSENT}</MetaRow>
            <MetaRow label="Outcomes (24 h)">
              {row.outcomes_24h ? (
                <span title={outcomeTitle(row.outcomes_24h)}>
                  {outcomeSummary(row.outcomes_24h, Object.keys(row.outcomes_24h).length)}
                </span>
              ) : (
                ABSENT
              )}
            </MetaRow>
            <MetaRow label="Rate">{row.rate ? <ColumnValue value={rateWords(row.rate)} /> : ABSENT}</MetaRow>
          </MetaList>
        </section>
      )}

      {admin && (
        <CredentialRows
          org={id.org}
          holders={[{ kind: "registration", namespace: id.namespace, name: row.name }]}
          label="Stored credential"
        />
      )}

      {admin && (
        <div className="flex flex-wrap gap-2">
          <Button type="secondary" htmlType="button" onClick={() => onAction("edit")}>
            Edit
          </Button>
          {sealsCredential(row) && (
            <Button type="secondary" htmlType="button" onClick={() => onAction("rotate")}>
              Rotate credential
            </Button>
          )}
          <Button type="danger" htmlType="button" onClick={() => onAction("remove")}>
            Remove
          </Button>
        </div>
      )}
    </div>
  );
}
