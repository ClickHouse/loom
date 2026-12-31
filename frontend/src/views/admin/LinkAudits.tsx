import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { useRef, useState, type RefObject } from "react";
import {
  auditLinks,
  type AuditRequest,
  type LinkAudit,
  type LinkAuditEnd,
  type LinkAuditSample,
} from "../../api/linkAudits";
import { listKnowledgeSources } from "../../api/knowledgeSources";
import { toast, toastError } from "../../components/Toast";
import { Panel, SectionHeading, LoadingSkeleton } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { Skeleton } from "../../components/Skeleton";
import { ApiError } from "../../lib/errors";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { setViewParam, useIdentity } from "../../lib/state";
import { useUrlParam } from "../../lib/useUrlParam";

/**
 * Link audits — a namespace admin labels samples of one source extractor's links correct or
 * incorrect. The interval of every label of the version against the precision floor decides
 * whether the extractor's links are read as strong or as leads; the header's counts and
 * interval are those of the samples the admin may read. The picker lists every extractor
 * the namespace's sources run, those whose links are leads first; the address keeps the one
 * picked (`audit_source`, `audit_extractor`), which an Extractor audits worklist entry and
 * a source's Audit links set. Each card shows the text that matched, its item, the relation
 * and both ends, with Correct, Incorrect and Skip in Tab order (Skip alone on a card whose
 * item changed since, which shows no text); a label moves the focus to the next card's
 * first button. A label the server refuses because the item changed since the card was
 * drawn, or because the sample is gone, takes the card off without skipping it, so a later
 * draw brings a changed one back cut from the item's text now.
 */

/** Samples asked for at a time. */
const DRAW = 10;
/** The most samples one call answers (`count`'s bound). */
const SAMPLES_MAX = 100;

/** One extractor the namespace's sources run, as the picker lists it. */
export interface AuditTarget {
  source: string;
  extractor: string;
  version: number;
  lead: boolean;
}

/** An extractor id holds no `/`, so the key names one extractor of one source. */
const targetKey = (t: Pick<AuditTarget, "source" | "extractor">) => `${t.source}/${t.extractor}`;

/** A share as a percentage with one decimal ("92.9%"), a whole one without ("100%"). */
function pct(x: number): string {
  const v = Math.round(x * 1000) / 10;
  return `${Number.isInteger(v) ? v.toFixed(0) : v.toFixed(1)}%`;
}

/** "N more correct labels the samples you can read would need to pass". */
const toPass = (k: number) =>
  `${fmtInt(k)} more correct label${k === 1 ? "" : "s"} the samples you can read would need to pass`;

/** The interval in words: "92.9% to 100%", or "no labels yet". */
export function intervalWords(a: Pick<LinkAudit, "lower_bound" | "upper_bound">): string {
  if (a.lower_bound == null || a.upper_bound == null) return "no labels yet";
  return `${pct(a.lower_bound)} to ${pct(a.upper_bound)}`;
}

/** What the samples you can read would need to pass, in words: the correct labels they
 *  need. With no such number (your own labels would make its links strong: an inline
 *  rule's that pass, or a shipped rule's not below the floor, none included; or no number
 *  of correct labels would), a new version when the version is below the floor, else
 *  null. Null too when its links serve strong. */
export function promoteWords(a: Pick<LinkAudit, "serving" | "verdict" | "labels_to_promote">): string | null {
  if (a.serving !== "lead") return null;
  const k = a.labels_to_promote;
  if (k != null) return toPass(k);
  return a.verdict === "below_floor" ? "Change the rule and apply a new version to audit it again." : null;
}

/** Why a draw shows no card: every sample drawn is labelled or skipped, every sample of
 *  the version the admin may read is labelled, or no link of it can be drawn now (none
 *  live, none the admin may read, or the draws went through every link this hour). */
export function emptyWords(a: Pick<LinkAudit, "labels" | "unlabelled">, skipped: number): string {
  if (a.unlabelled > 0 && skipped > 0) return "Every sample drawn is labelled or skipped.";
  if (a.labels > 0 && a.unlabelled === 0) return "Every sample you can read is labelled.";
  return "No link of this version can be sampled right now.";
}

/** Why a label the server refused took its card off. */
const LABEL_STALE = "The item changed since this sample was drawn. A later draw shows it as it is now.";
const LABEL_GONE = "This sample can no longer be labelled.";

/** An end's state in words; a state a later server answers shows as its own word. */
const END_STATE: Record<string, string> = {
  live: "",
  revised: "changed since",
  gone: "deleted",
  unresolved: "entity",
};

export function LinkAuditsPanel() {
  const identity = useIdentity();
  const pickedSource = useUrlParam("audit_source");
  const pickedExtractor = useUrlParam("audit_extractor");
  // Writing the address draws nothing: the count draws the panel again.
  const [, setPickWrites] = useState(0);
  const [targets, setTargets] = useState<AuditTarget[] | null>(null);
  const [listError, setListError] = useState<unknown>(null);
  const [listRetry, setListRetry] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      setListError(null);
      listKnowledgeSources(identity, { signal })
        .then((answer) => {
          if (!live()) return;
          const all = answer.sources.flatMap((s) =>
            (s.extractors ?? []).map((x) => ({
              source: s.name,
              extractor: x.id,
              version: x.version,
              lead: x.serving === "lead",
            })),
          );
          // Those whose links are leads first, each group by source and extractor.
          setTargets([...all.filter((t) => t.lead), ...all.filter((t) => !t.lead)]);
        })
        .catch((e) => live() && setListError(e));
    },
    [identity.org, identity.namespace, listRetry],
  );

  if (listError !== null)
    return <ListState kind="error" things="link audits" error={listError} onRetry={() => setListRetry((n) => n + 1)} />;
  if (targets === null)
    return (
      <LoadingSkeleton label="Loading link audits">
        <Skeleton className="h-8 w-72" />
      </LoadingSkeleton>
    );
  if (targets.length === 0)
    return (
      <ListState
        kind="empty"
        icon="check-in-circle"
        title="No extractor needs labels."
        description="An extractor a source's link profile runs shows here, to audit the links it writes."
      />
    );
  const asked = targets.find((t) => t.source === pickedSource && t.extractor === pickedExtractor);
  const picked = asked ?? targets[0];
  const pick = (key: string) => {
    const t = targets.find((x) => targetKey(x) === key);
    if (!t) return;
    setViewParam("audit_source", t.source);
    setViewParam("audit_extractor", t.extractor);
    setPickWrites((n) => n + 1);
  };
  return (
    <div className="space-y-4">
      {!targets.some((t) => t.lead) && (
        <p className="m-0 text-sm text-text-muted" role="status">
          No extractor needs labels.
        </p>
      )}
      <div className="max-w-md">
        <Select
          label="Extractor"
          value={targetKey(picked)}
          onSelect={pick}
          triggerProps={{ "aria-label": "Extractor" }}
        >
          {targets.map((t) => (
            <Select.Item key={targetKey(t)} value={targetKey(t)}>
              {`${t.source}: ${t.extractor} v${t.version}${t.lead ? " (leads)" : ""}`}
            </Select.Item>
          ))}
        </Select>
      </div>
      {/* Keyed by the extractor: another one's samples are a new audit. */}
      <ExtractorAudit key={targetKey(picked)} source={picked.source} extractor={picked.extractor} />
    </div>
  );
}

/** One extractor's audit: its header and the cards of the samples to label. */
function ExtractorAudit({ source, extractor }: { source: string; extractor: string }) {
  const identity = useIdentity();
  const [audit, setAudit] = useState<LinkAudit | null>(null);
  const [samples, setSamples] = useState<LinkAuditSample[]>([]);
  // The cards shown now, read when a label's answer lands: answers that overlap each take
  // their own card off the list as it is then, not as it was at the click.
  const shownNow = useRef<LinkAuditSample[]>([]);
  const show = (list: LinkAuditSample[]) => {
    shownNow.current = list;
    setSamples(list);
  };
  const [error, setError] = useState<unknown>(null);
  const [retry, setRetry] = useState(0);
  // The draws made: a new one when every card is labelled or skipped.
  const [draws, setDraws] = useState(0);
  // A draw is under way: its cards are still to come, whatever the last answer held.
  const [drawing, setDrawing] = useState(true);
  // Samples skipped in this view: not shown again until the page reloads.
  const skipped = useRef(new Set<string>());
  // The samples whose label is being sent: a card's buttons wait for its own answer.
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  // Each card's first button: Correct, or Skip on a card that shows no text.
  const firstButtons = useRef(new Map<string, HTMLButtonElement>());
  const heading = useRef<HTMLDivElement>(null);
  /** Moves the focus to the first button of the card now at `i`, else the one before,
   *  else the header. */
  const focusAt = (rest: LinkAuditSample[], i: number) => {
    const next = rest[Math.min(i, rest.length - 1)];
    requestAnimationFrame(() => {
      const target = next ? firstButtons.current.get(next.sample_id) : null;
      (target ?? heading.current)?.focus();
    });
  };
  useAbortableEffect(
    (signal, live) => {
      setError(null);
      setDrawing(true);
      // The server answers its unlabelled samples before it draws new ones, skipped ones
      // among them: ask past those, so a draw after a skip still brings new cards.
      const count = Math.min(SAMPLES_MAX, DRAW + skipped.current.size);
      auditLinks(identity, source, extractor, { action: "sample", count }, { signal })
        .then((a) => {
          if (!live()) return;
          const shown = a.samples.filter((s) => !skipped.current.has(s.sample_id));
          setAudit(a);
          show(shown);
          setDrawing(false);
          // A draw after the last card left puts the focus on the first new card.
          if (draws > 0) focusAt(shown, 0);
        })
        .catch((e) => {
          if (!live()) return;
          setError(e);
          setDrawing(false);
        });
    },
    [identity.org, identity.namespace, source, extractor, retry, draws],
  );

  if (error !== null) {
    if (isOpAbsent(error))
      return (
        <p className="m-0 text-sm text-text-muted" role="status">
          Link audits are not available on this server yet.
        </p>
      );
    return <ListState kind="error" things="link audits" error={error} onRetry={() => setRetry((n) => n + 1)} />;
  }
  if (audit === null)
    return (
      <LoadingSkeleton label="Loading link audits">
        <Skeleton className="h-6 w-96" />
        <Skeleton className="mt-4 h-28 w-full" />
        <Skeleton className="mt-4 h-28 w-full" />
      </LoadingSkeleton>
    );

  const leave = (sample: LinkAuditSample) => {
    const now = shownNow.current;
    const i = now.findIndex((s) => s.sample_id === sample.sample_id);
    if (i < 0) return;
    const rest = now.filter((s) => s.sample_id !== sample.sample_id);
    show(rest);
    if (rest.length === 0) {
      // Set with the draw, so no frame says every sample is labelled before it answers.
      setDrawing(true);
      setDraws((n) => n + 1);
    } else focusAt(rest, i);
  };
  const setSending = (id: string, sending: boolean) =>
    setBusy((now) => {
      const next = new Set(now);
      if (sending) next.add(id);
      else next.delete(id);
      return next;
    });
  const label = async (sample: LinkAuditSample, verdict: "correct" | "incorrect") => {
    setSending(sample.sample_id, true);
    const request: AuditRequest = { action: "label", sample_id: sample.sample_id, label: verdict };
    try {
      setAudit(await auditLinks(identity, source, extractor, request));
      leave(sample);
    } catch (e) {
      // The server's missing sample, not a 404 from a server without the op.
      const gone = e instanceof ApiError && e.code === "RESOURCE_NOT_FOUND";
      if (gone || (e instanceof ApiError && e.detail.reason === "audit_sample_stale")) {
        // Not skipped: the next draw answers a changed sample again, cut from its text now.
        toast(gone ? LABEL_GONE : LABEL_STALE, "info");
        leave(sample);
      } else toastError("Couldn't save the label", e);
    } finally {
      setSending(sample.sample_id, false);
    }
  };
  const skip = (sample: LinkAuditSample) => {
    skipped.current.add(sample.sample_id);
    leave(sample);
  };

  return (
    <div className="space-y-4">
      <AuditHeader audit={audit} headingRef={heading} />
      {samples.length === 0 && drawing ? (
        <LoadingSkeleton label="Loading samples">
          <Skeleton className="h-28 w-full" />
        </LoadingSkeleton>
      ) : samples.length === 0 ? (
        <p className="m-0 text-sm text-text-muted" role="status">
          {emptyWords(audit, skipped.current.size)}
        </p>
      ) : (
        <ul className="m-0 list-none space-y-3 p-0" aria-label="Samples to label">
          {samples.map((s, i) => (
            <li key={s.sample_id}>
              <SampleCard
                sample={s}
                primary={i === 0}
                busy={busy.has(s.sample_id)}
                firstRef={(el) => {
                  if (el) firstButtons.current.set(s.sample_id, el);
                  else firstButtons.current.delete(s.sample_id);
                }}
                onLabel={(v) => void label(s, v)}
                onSkip={() => skip(s)}
              />
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** The counts and the interval of the samples the admin may read, the floor as a
 *  percentage, how the version's links are read and the correct labels those samples
 *  would need to pass (`promoteWords`); updated from each label's answer. */
function AuditHeader({ audit, headingRef }: { audit: LinkAudit; headingRef: RefObject<HTMLDivElement> }) {
  const promote = promoteWords(audit);
  return (
    <div ref={headingRef} tabIndex={-1} className="space-y-2 outline-none">
      <div className="flex flex-wrap items-center gap-2">
        <SectionHeading label={`${audit.extractor} v${audit.version} of ${audit.source}`} level={2} />
        <Badge
          text={audit.serving === "strong" ? "Links are strong" : "Links are leads"}
          state={audit.serving === "strong" ? "success" : "neutral"}
          size="sm"
        />
        {audit.verdict === "below_floor" && <Badge text="Below the floor" state="danger" size="sm" />}
      </div>
      <p className="m-0 text-sm text-text-muted" aria-live="polite">
        {`${fmtInt(audit.correct)} correct, ${fmtInt(audit.incorrect)} incorrect, ${fmtInt(audit.unlabelled)} unlabelled · `}
        {`precision ${intervalWords(audit)}, floor ${pct(audit.floor)}`}
        {promote ? ` · ${promote}` : ""}
      </p>
    </div>
  );
}

function EndLine({ end }: { end: LinkAuditEnd }) {
  const state = Object.hasOwn(END_STATE, end.state) ? END_STATE[end.state] : end.state;
  return (
    <span className="min-w-0">
      {end.title ? <span className="text-text">{end.title} </span> : null}
      <span className="font-mono text-xs text-text-muted break-all">{end.address}</span>
      {state ? <span className="text-text-muted"> ({state})</span> : null}
    </span>
  );
}

/** One sample's card. Only the first card's Correct is the primary button: one primary
 *  action per surface. A card that shows no text offers Skip alone: it holds no evidence
 *  to label. */
function SampleCard({
  sample,
  primary,
  busy,
  firstRef,
  onLabel,
  onSkip,
}: {
  sample: LinkAuditSample;
  primary: boolean;
  busy: boolean;
  firstRef: (el: HTMLButtonElement | null) => void;
  onLabel: (label: "correct" | "incorrect") => void;
  onSkip: () => void;
}) {
  const span = sample.span;
  return (
    <Panel as="section" aria-label={`Sample from ${sample.owner.title || sample.owner.address}`}>
      <div className="space-y-2 text-sm">
        {span ? (
          <p className="m-0 whitespace-pre-wrap break-words text-text">
            {span.before}
            <mark className="bg-accent/15 text-text font-medium">{span.text}</mark>
            {span.after}
          </p>
        ) : (
          <p className="m-0 text-text-muted">The item changed since this sample was drawn, so its text isn't shown.</p>
        )}
        <dl className="m-0 grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1">
          <dt className="text-text-muted">Found in</dt>
          <dd className="m-0">
            <EndLine end={sample.owner} />
          </dd>
          <dt className="text-text-muted">Link</dt>
          <dd className="m-0 font-mono text-xs">{sample.relation}</dd>
          <dt className="text-text-muted">From</dt>
          <dd className="m-0">
            <EndLine end={sample.from} />
          </dd>
          <dt className="text-text-muted">To</dt>
          <dd className="m-0">
            <EndLine end={sample.to} />
          </dd>
        </dl>
        <div className="flex flex-wrap gap-2 pt-1">
          {span && (
            <>
              <Button
                ref={firstRef}
                type={primary ? "primary" : "secondary"}
                htmlType="button"
                disabled={busy}
                onClick={() => onLabel("correct")}
              >
                Correct
              </Button>
              <Button type="secondary" htmlType="button" disabled={busy} onClick={() => onLabel("incorrect")}>
                Incorrect
              </Button>
            </>
          )}
          <Button ref={span ? undefined : firstRef} type="secondary" htmlType="button" disabled={busy} onClick={onSkip}>
            Skip
          </Button>
        </div>
      </div>
    </Panel>
  );
}
