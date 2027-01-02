import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  consolidateSources,
  type ConsolidateAnswer,
  type ConsolidateOffer,
  type ConsolidateRetiring,
  type OrgDuplicateRow,
  type SourceAt,
} from "../../api/knowledgeSources";
import { createGrant } from "../../api/grants";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { humanizeError } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { isOpAbsent } from "../../lib/opAbsent";

const NOT_SERVED = "This server does not consolidate registrations yet. Try again once the upgrade completes.";
// What a dry run notes when it could not check a namespace for the caller: its offers list
// none of that namespace's sources.
const OPENS_UNVERIFIED_NOTE = "identity: source_opens_unverified";
const OPENS_UNVERIFIED =
  "Loom couldn't check whether you can read every namespace, so a grant may open more sources than listed. Reopen this dialog to retry.";
// The people the dialog names before it counts the rest.
const NAMED = 20;
// What a dry run whose counts are withheld says, in place of the confirm.
const WITHHELD =
  "Your labels may hide copies these registrations count, so Loom shows no counts and you can't consolidate them. An org admin whose labels hide no copy here can.";
// What a dry run withheld because a registration is read per item says when it answers a
// hash: the confirm retires every registration picked without counting their copies.
const RETIRE_UNCOUNTED =
  "A registration of this upstream is read per item, where each item's list decides who reads a copy, so Loom shows no counts. Consolidate still retires each registration picked, with its copies, without counting them; grant the readers listed above who lose reach first. The labels and decisions that cite their copies of items the survivor holds move to the survivor's copies. Items only they hold go with them, and labelled rows carrying those are served to nobody and listed label_item_gone. The survivor's copies per item are not checked.";
// What such a dry run says when it answers no hash: a server that retires them without
// counts does so only with neither option set, and a registration read per item only into a
// survivor read per item; one that does not never does. So the dialog gives the steps that
// finish it by hand.
const READ_PER_ITEM =
  "A registration of this upstream is read per item, where each item's list decides who reads a copy, so Loom shows no counts. A server that consolidates without counts does so only with neither option set, and retires a registration read per item only into a survivor read per item, since a label names only a per-item copy. To finish by hand, grant the readers listed above who lose reach first. Then, to a survivor that reads an item list, add the entries of the duplicate's item list it lacks (knowledge.source.update with add_items), and after the survivor's next complete listing remove the duplicate with its documents (knowledge.source.remove). Or record why it stays (knowledge.source.update with duplicate_reason). By hand, the survivor's readiness is not checked, and once the duplicate is removed, labelled rows carrying its copies are served to nobody and listed label_item_gone, where a consolidation moves them to the survivor's copies.";
// What a dry run notes when it could not read the caller's labels, and what the dialog says.
const LABELS_UNREAD_NOTE = "knowledge.source.consolidate: label_scope_unread";
const LABELS_UNREAD =
  "Loom couldn't read your labels, so it shows no counts and you can't consolidate yet. Reopen this dialog to retry.";
// What a dry run notes when the org holds more label removal entries than the server
// reads, which hide copies from every admin, and what the dialog says.
const PAST_BOUND_NOTE = "knowledge.source.consolidate: label_removals_past_bound";
const PAST_BOUND =
  "The organization holds more label removal entries than LOOM_LABEL_REMOVALS_MAX, so Loom shows no counts and no one can consolidate these registrations until it holds fewer entries, or an operator raises LOOM_LABEL_REMOVALS_MAX above them.";

const path = (s: SourceAt) => `${s.namespace}/${s.name}`;
const people = (n: number) => `${fmtInt(n)} ${n === 1 ? "person" : "people"}`;
// How the dialog names the subjects that stand for more than one person.
const WIDE: Readonly<Record<string, string>> = {
  everyone: "everyone in the org",
  public: "the public",
};
const who = (subject: string) => WIDE[subject] ?? subject;

/** What the confirm does with one retiring registration, and what it holds; its counts and
 *  an outcome they decide are null when withheld. */
function retiringLine(r: ConsolidateRetiring): string {
  const held =
    r.items === null
      ? "counts withheld"
      : `${fmtInt(r.items)} items, ${fmtInt(r.shared)} also in the survivor, ${fmtInt(r.only_here)} only here`;
  const what =
    r.outcome === null
      ? "retired, or kept as you chose for items only it holds"
      : r.outcome === "keep"
        ? "kept with your reason"
        : r.outcome === "extend"
          ? "kept until the survivor's next listing holds its items, which are added to the survivor's"
          : "retired, with its copies";
  return `${path(r)}: ${held}; ${what}.`;
}

function decisionsLine(r: ConsolidateRetiring): string {
  return `${fmtInt(r.decisions)} decisions mined from its copies; ${fmtInt(r.decisions_kept)} that people confirmed, pinned or recorded an outcome for stay.`;
}

function labelledLine(r: ConsolidateRetiring): string | null {
  if (!r.labelled_rows || r.outcome !== "retire") return null;
  const n = `${fmtInt(r.labelled_rows)}${r.labelled_rows_truncated ? "+" : ""}`;
  return `${n} labelled or kept rows carry an item only it holds: after it retires they are served to nobody and listed for deletion.`;
}

/** Why a dry run answered no count: a registration is read per item, which a hash still
 *  lets the admin retire without counts, the caller's labels could not be read, the org
 *  holds more removal entries than the server reads, or the caller's labels may hide a
 *  copy. */
function withheldLine(a: ConsolidateAnswer): string {
  if (a.read_per_item) return a.preview_sha256 ? RETIRE_UNCOUNTED : READ_PER_ITEM;
  const degraded = a.degraded ?? [];
  if (degraded.some((note) => note.startsWith(LABELS_UNREAD_NOTE))) return LABELS_UNREAD;
  if (degraded.some((note) => note.startsWith(PAST_BOUND_NOTE))) return PAST_BOUND;
  return WITHHELD;
}

/** Who loses reach: how many people, then those named, `everyone` and `public` in words;
 *  null when no one does. */
function losingLine(a: ConsolidateAnswer): string | null {
  if (!a.losing_reach.length && !a.losing_reach_count) return null;
  const named = a.losing_reach.slice(0, NAMED).map(who);
  if (a.losing_reach_truncated || a.losing_reach.length > NAMED) named.push("others you are not shown");
  return `${a.losing_reach_count ? `${people(a.losing_reach_count)} would lose reach` : "Would lose reach"}: ${named.join(", ")}.`;
}

/** The other sources an offered grant opens, and the acknowledgements it renews. */
function opensWords(o: ConsolidateOffer): { opens: string; renewals: string } {
  const opens = o.opens.map((s) =>
    s.items === null ? `${s.namespace}/${s.name}` : `${s.namespace}/${s.name} (${fmtInt(s.items)} items)`,
  );
  if (o.opens_truncated) opens.push("more");
  const renewals = o.renewal.renewals.length
    ? ` Renews the acknowledgement of ${o.renewal.renewals.map((r) => `${r.namespace}/${r.name}`).join(", ")}.`
    : "";
  return { opens: opens.join(", "), renewals };
}

function offerLine(o: ConsolidateOffer): string {
  const { opens, renewals } = opensWords(o);
  return `Grant ${who(o.subject)} reader on ${o.namespace}: keeps ${people(o.keeps)} reading.${opens ? ` Also opens ${opens}.` : ""}${renewals}`;
}

/** What the prompt before an offered grant says it opens, and to whom. */
function grantMessage(o: ConsolidateOffer): string {
  const { opens, renewals } = opensWords(o);
  const reader = o.subject === "everyone" ? "Everyone in the org" : o.subject;
  return `${reader} will read ${o.namespace} and every collection under it${opens ? `, which hold ${opens}` : ""}.${renewals}`;
}

/**
 * Consolidate… from Health → Sources → Duplicates: the row's registration stays and the
 * others the admin ticks retire into it, at first those kept with no recorded reason. The
 * dry run runs as the dialog opens and again after each change, never once the confirm is
 * sent: who would lose reach, the grants that keep it (each confirmed on its own after a
 * prompt that says what it opens, then the dry run runs again; a line under them says when
 * a dry run could not check a namespace, whose sources no offer lists), what each retiring
 * registration holds and what the confirm does with it. Items only a retiring registration
 * holds are extended into the survivor's, kept with a reason, or left to go with it. The
 * confirm sends the dry run's hash after a prompt; a dry run whose counts are withheld, as
 * they are where a registration is read per item or the admin's labels may hide a copy,
 * says so. One withheld because a registration is read per item that answers a hash offers
 * the confirm that retires them without counts, and one that answers none gives the steps
 * that finish it by hand; any other offers no confirm. Only the newest call's answer is
 * shown. `onClose` says whether it ran.
 */
export function ConsolidateDialog({
  org,
  row,
  onClose,
}: {
  org: string;
  row: OrgDuplicateRow;
  onClose: (done: boolean) => void;
}) {
  const survivor = useMemo<SourceAt>(() => ({ namespace: row.namespace, name: row.name }), [row.namespace, row.name]);
  const [picked, setPicked] = useState<ReadonlySet<string>>(
    () => new Set(row.others.filter((o) => !o.duplicate_reason).map(path)),
  );
  const retiring = useMemo<SourceAt[]>(
    () => row.others.filter((o) => picked.has(path(o))).map((o) => ({ namespace: o.namespace, name: o.name })),
    [row.others, picked],
  );
  const [extend, setExtend] = useState(false);
  // The reason as typed, and as the dry run last read it: it is read once typing leaves it.
  const [draft, setDraft] = useState("");
  const [reason, setReason] = useState("");
  const [answer, setAnswer] = useState<ConsolidateAnswer | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  // The newest call: an answer to an older one, a dry run a confirm overtook, is dropped.
  const latest = useRef(0);
  const keepReason = reason.trim();

  const preview = useCallback(async () => {
    const call = ++latest.current;
    setError(null);
    if (!retiring.length) {
      setAnswer(null);
      setBusy(false);
      return;
    }
    setBusy(true);
    try {
      const out = await consolidateSources({
        org,
        survivor,
        retiring,
        dry_run: true,
        ...(extend ? { extend: true } : {}),
        ...(keepReason ? { keep_reason: keepReason } : {}),
      });
      if (call === latest.current) setAnswer(out);
    } catch (e) {
      if (call !== latest.current) return;
      setAnswer(null);
      setError(isOpAbsent(e) ? NOT_SERVED : humanizeError(e));
    } finally {
      if (call === latest.current) setBusy(false);
    }
  }, [org, survivor, retiring, extend, keepReason]);

  useEffect(() => {
    if (!done) void preview();
  }, [preview, done]);

  const pick = (at: string, on: boolean) =>
    setPicked((held) => {
      const next = new Set(held);
      if (on) next.add(at);
      else next.delete(at);
      return next;
    });

  const grant = async (offer: ConsolidateOffer) => {
    const ok = await confirmAction({
      title: `Grant ${who(offer.subject)} reader on ${offer.namespace}?`,
      message: grantMessage(offer),
      confirmLabel: "Grant",
    });
    if (!ok) return;
    setBusy(true);
    setError(null);
    try {
      await createGrant({ org, namespace: offer.namespace }, offer.subject, "viewer", {
        ...(offer.renewal.preview_sha256 ? { previewSha256: offer.renewal.preview_sha256 } : {}),
      });
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
      return;
    }
    await preview();
  };

  const confirm = async () => {
    if (!answer) return;
    const losing = losingLine(answer);
    const uncounted = answer.counts_withheld ? " Loom counted none of their copies." : "";
    const ok = await confirmAction({
      title: `Consolidate into ${path(survivor)}?`,
      message: `${losing ? `${losing} ` : ""}Registrations retired go with their copies.${uncounted}`,
      confirmLabel: "Consolidate",
      danger: true,
    });
    if (!ok) return;
    const call = ++latest.current;
    setBusy(true);
    setError(null);
    try {
      const out = await consolidateSources({
        org,
        survivor,
        retiring,
        dry_run: false,
        preview_sha256: answer.preview_sha256,
        ...(extend ? { extend: true } : {}),
        ...(keepReason ? { keep_reason: keepReason } : {}),
      });
      if (call !== latest.current) return;
      setAnswer(out);
      setDone(true);
    } catch (e) {
      if (call === latest.current) setError(humanizeError(e));
    } finally {
      if (call === latest.current) setBusy(false);
    }
  };

  const onlyHere = answer?.retiring.filter((r) => (r.only_here ?? 0) > 0) ?? [];
  // `extend` adds items only where every registration holding some reads an item list.
  const extendable = onlyHere.length > 0 && onlyHere.every((r) => r.extendable);
  const losing = answer && losingLine(answer);
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose(done)}
      title="Consolidate registrations"
      className="w-full max-w-[720px]"
    >
      <div className="space-y-4 text-sm">
        <p className="m-0 text-text-muted leading-relaxed">
          {retiring.length
            ? `${path(survivor)} stays. ${retiring.map(path).join(", ")} retire into it once it holds what they hold.`
            : `${path(survivor)} stays. Pick the registrations that retire into it.`}
        </p>
        <section aria-label="Registrations that retire" className="space-y-1">
          {row.others.map((o) => (
            <Checkbox
              key={path(o)}
              label={`Retire ${path(o)}${o.duplicate_reason ? ` (kept because: ${o.duplicate_reason})` : ""}`}
              checked={picked.has(path(o))}
              disabled={busy || done}
              onCheckedChange={(v) => pick(path(o), v === true)}
            />
          ))}
        </section>
        {answer && (
          <>
            {/* A confirm's answer lists no one: who lost reach is the dry run's to say. */}
            {!done && (
              <section aria-label="Who loses reach" className="space-y-1">
                <p className="m-0">{losing ?? "No reader of a retiring copy loses reach."}</p>
                {answer.offers.map((o) => (
                  <div key={o.subject} className="flex items-start justify-between gap-2">
                    <p className="m-0">{offerLine(o)}</p>
                    <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void grant(o)}>
                      Grant
                    </Button>
                  </div>
                ))}
                {answer.degraded?.some((note) => note.startsWith(OPENS_UNVERIFIED_NOTE)) && (
                  <p className="m-0 text-warn" role="status">
                    {OPENS_UNVERIFIED}
                  </p>
                )}
              </section>
            )}
            {answer.counts_withheld && !done && (
              <p className="m-0 text-warn" role="status">
                {withheldLine(answer)}
              </p>
            )}
            <section aria-label="Retiring registrations" className="space-y-2">
              {answer.retiring.map((r) => (
                <div key={path(r)} className="space-y-1">
                  <p className="m-0">{retiringLine(r)}</p>
                  {r.only_here_named.length > 0 && (
                    <p className="m-0 text-text-muted">
                      {`Only here: ${r.only_here_named.slice(0, NAMED).join(", ")}${r.only_here_named_truncated || r.only_here_named.length > NAMED ? ", and more you are not shown" : ""}`}
                    </p>
                  )}
                  <p className="m-0 text-text-muted">{decisionsLine(r)}</p>
                  {labelledLine(r) && <p className="m-0 text-warn">{labelledLine(r)}</p>}
                  {done && <p className="m-0">{r.done ? "Done." : "Waiting for the survivor's next listing."}</p>}
                </div>
              ))}
            </section>
          </>
        )}
        {!done && (onlyHere.length > 0 || extend || draft) && (
          <section aria-label="Items only a retiring copy holds" className="space-y-2">
            <Checkbox
              label="Add their items to the survivor's"
              checked={extend}
              disabled={busy || !!keepReason || (!extend && !extendable)}
              onCheckedChange={(v) => setExtend(v === true)}
            />
            <TextField
              label="Or keep them, because"
              value={draft}
              disabled={busy || extend}
              onChange={(v: string) => setDraft(v)}
              onBlur={() => setReason(draft)}
              placeholder="a second permission path"
            />
          </section>
        )}
        {error && <Alert role="alert" state="danger" text={error} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={() => onClose(done)}>
          Close
        </Button>
        <Button
          type="danger"
          htmlType="button"
          disabled={busy || done || !answer?.preview_sha256 || !retiring.length}
          onClick={() => void confirm()}
        >
          Consolidate
        </Button>
      </ModalFooter>
    </Modal>
  );
}
