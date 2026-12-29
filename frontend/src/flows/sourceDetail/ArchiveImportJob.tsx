import { useId, useRef, useState, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { Identity } from "../../api";
import { importArchive } from "../../api/knowledgeSources";
import { NameBadge } from "../../components/AgentBadge";
import { confirmAction, type ConfirmOptions } from "../../components/ConfirmDialog";
import { CopyButton } from "../../components/CopyButton";
import { BusyButton } from "../../components/ui/BusyButton";
import { MetaList, MetaRow, SectionHeading, Unavailable } from "../../components/ui";
import {
  canCancel,
  canUndo,
  confirmLine,
  count,
  figures,
  isOpen,
  modeNotServed,
  stateLine,
  UNDOING,
  undoTarget,
  words,
  type ArchiveCountsOut,
  type ArchiveUndoOut,
  type ImportArchiveBody,
  type ImportArchiveResult,
  type KnowledgeSourceArchiveImport,
} from "../../lib/archiveImport";
import { callReason } from "../../lib/callReason";
import { parseChTime } from "../../lib/chTime";
import { ApiError } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { absoluteTime, fmtInt, shortDay } from "../../lib/format";
import { isRecord } from "../../lib/guards";
import { useVisiblePoll } from "../../lib/hooks";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { notApplied } from "../../lib/notApplied";
import { expired, usePreviewExpiry } from "../../lib/previewExpiry";
import { isPreviewStale } from "../../lib/sourceRules";
import { useStore } from "../../lib/state";
import { CodeBlock } from "../../views/assistant/CodeBlock";
import { CancelButton, DialogFrame, ErrorNote } from "../TaskDialogFrame";

type Job = KnowledgeSourceArchiveImport;

/** How often the details are read again while a listed job is open. */
export const POLL_MS = 15_000;
/** Earlier jobs listed under the newest one: inspect answers five in all. */
const EARLIER_MAX = 4;

export const NOT_APPLIED = "This server can't change import jobs yet. Try again after the upgrade.";
export const NO_UNDO_COUNT = "The server sent no undo count; nothing was changed.";
export const NOTHING_LEFT = "Nothing left to undo: every document this import wrote was removed or rewritten since.";
export const COUNT_AGAIN = "This count expired or was replaced; count again.";
export const changedSince = (n: number) => `The documents changed since this count: ${fmtInt(n)} now.`;
/** In place of a confirming person a user erasure blanked. */
export const ERASED = "removed after an erasure";
export const UNDO = "Undo import";

const STOP: ConfirmOptions = {
  title: "Stop the import?",
  message: "Documents already written stay.",
  confirmLabel: "Stop import",
  danger: true,
};
const DISCARD: ConfirmOptions = {
  title: "Discard this preview?",
  message: "Nothing has been written.",
  confirmLabel: "Discard preview",
  danger: true,
};
// The step a Cancel asks through: a preview writes nothing, an import keeps what it wrote.
const stopStep = (state: string) => (state === "previewing" || state === "previewed" ? DISCARD : STOP);

/** A refused undo confirm whose count moved: the new count when the server counted, else
 *  the count expired or a newer dry run replaced it. */
function staleLine(e: unknown): string {
  const undo = e instanceof ApiError ? e.detail.undo : undefined;
  return isRecord(undo) && typeof undo.documents === "number" ? changedSince(undo.documents) : COUNT_AGAIN;
}

/** A map's entries, largest first. */
const largest = (m: Readonly<Record<string, number>> | undefined) =>
  Object.entries(m ?? {})
    .filter(([, n]) => n > 0)
    .sort((a, b) => b[1] - a[1]);

/** One labelled list of the job's figures; nothing for none. */
function FigureList({ label, rows }: { label: string; rows: readonly [string, ReactNode][] }) {
  if (!rows.length) return null;
  return (
    <div>
      <p className="text-xs text-text-muted">{label}</p>
      <ul aria-label={label} className="mt-0.5 space-y-0.5 text-xs">
        {rows.map(([key, row]) => (
          <li key={key} className="break-words">
            {row}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** What the counts say beyond the headline: skipped messages and unread day files per
 *  reason, the live status of each channel the source does not read live, and the
 *  channels whose reason moved since the preview. */
function Figures({ job, counts }: { job: Job; counts: ArchiveCountsOut | null }) {
  if (!counts) return null;
  const named = new Map([...(job.preview?.by_channel ?? []), ...counts.by_channel].map((c) => [c.channel_id, c.name]));
  return (
    <>
      <FigureList
        label="Skipped messages"
        rows={largest(counts.skipped).map(([reason, n]) => [reason, `${fmtInt(n)} · ${words("skip", reason)}`])}
      />
      <FigureList
        label="Not read"
        rows={largest(counts.not_read).map(([reason, n]) => [
          reason,
          `${count(n, "day")} of files, not read · ${words("skip", reason)}`,
        ])}
      />
      <FigureList
        label="Channels the source does not read live"
        rows={counts.by_channel
          .filter((c) => c.reason === "not_read_live" && c.live_status)
          .map((c) => [c.channel_id, `${c.name || c.channel_id}: ${words("live_status", c.live_status ?? "")}`])}
      />
      <FigureList
        label="Channels that changed since the preview"
        rows={job.changed_channels.map((id) => [id, named.get(id) || id])}
      />
    </>
  );
}

/**
 * A chat source's history imports in its details' Jobs section, for a namespace admin: the
 * newest job's state in words (a status line, so a change the poll brings is announced),
 * its id, its figures, the command that confirms a preview, who confirmed it and the
 * channels that changed since the preview; then the earlier jobs, one line each. While a
 * listed job is open the details are read again every 15 seconds. Cancel stops the newest
 * job after a confirm; Undo, offered on the newest job an undo may be asked of, counts what
 * it would remove, then asks for the source's name. The dashboard never confirms an
 * import: the command line that uploaded the export does.
 */
export function ArchiveImportJob({
  place,
  source,
  jobs,
  reload,
  onChanged,
}: {
  place: Pick<Identity, "org" | "namespace">;
  source: string;
  /** Newest first, at least one. */
  jobs: readonly Job[];
  /** Reads the details again. */
  reload: () => void;
  /** The server took a stop or an undo. */
  onChanged: () => void;
}) {
  const headingId = useId();
  const read = useNamespaceRoleRead(place.namespace);
  const whoami = useStore((s) => s.whoami);
  const reason = callReason("knowledge.source.import_archive", read, whoami, place.namespace);
  const stateRef = useRef<HTMLParagraphElement>(null);
  // The line of an earlier job Undo is offered on or runs on: the newest job's state line
  // says nothing of that job, so the focus goes there once its undo is sent.
  const undoLine = useRef<HTMLLIElement>(null);
  // The job as the last stop or undo answered it, shown until the details are read again.
  const [answered, setAnswered] = useState<{ jobs: readonly Job[]; job: Job } | null>(null);
  // The jobs drawn last: a read can land while a step is open, and the answer replaces the
  // job in that read's list, not in the one drawn when the step opened.
  const latest = useRef(jobs);
  latest.current = jobs;
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<"cancel" | "undo" | null>(null);
  // The undo dry run's answer, while its step asks for the source's name.
  const [step, setStep] = useState<{ job: Job; undo: ArchiveUndoOut } | null>(null);

  const listed =
    answered?.jobs === jobs ? jobs.map((j) => (j.job_id === answered.job.job_id ? answered.job : j)) : jobs;
  useVisiblePoll(
    reload,
    POLL_MS,
    listed.some((j) => isOpen(j.state)),
  );
  const [newest, ...rest] = listed;
  const undoJob = listed.find((j) => UNDOING.has(j.state)) ?? undoTarget(listed);

  // Not applied: an answer that ignored a sent field, or a refusal from a server that does
  // not serve the call's mode.
  const send = async (body: ImportArchiveBody): Promise<ImportArchiveResult> => {
    const out = await importArchive(place, source, body).catch((e: unknown) => {
      throw modeNotServed(e, body) ? new Error(NOT_APPLIED) : e;
    });
    if (notApplied(out, Object.keys(body)).length) throw new Error(NOT_APPLIED);
    return out;
  };
  // The answered job drawn before the focus moves: the control that opened the step has
  // left with its old state.
  const took = (out: ImportArchiveResult) => {
    flushSync(() => setAnswered({ jobs: latest.current, job: out.job }));
    reload();
    onChanged();
  };

  const cancel = async (job: Job) => {
    if (busy || !(await confirmAction(stopStep(job.state)))) return;
    setBusy("cancel");
    setError(null);
    setNote("");
    try {
      took(await send({ cancel_job: job.job_id }));
      stateRef.current?.focus();
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(null);
    }
  };

  const countUndo = async (job: Job) => {
    if (busy) return;
    setBusy("undo");
    setError(null);
    setNote("");
    try {
      const { job: counted } = await send({ undo_job: job.job_id, dry_run: true });
      if (!counted.undo) setNote(NO_UNDO_COUNT);
      else if (counted.undo.documents === 0) setNote(NOTHING_LEFT);
      else setStep({ job: counted, undo: counted.undo });
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(null);
    }
  };

  const cancelButton = (job: Job) => (
    <Unavailable reason={reason}>
      <BusyButton type="secondary" htmlType="button" busy={busy === "cancel"} onClick={() => void cancel(job)}>
        {stopStep(job.state).confirmLabel}
      </BusyButton>
    </Unavailable>
  );
  const undoable = (job: Job) => job.job_id === undoJob?.job_id && canUndo(job);
  const undoButton = (job: Job) => (
    <Unavailable reason={reason}>
      <BusyButton type="secondary" htmlType="button" busy={busy === "undo"} onClick={() => void countUndo(job)}>
        {UNDO}
      </BusyButton>
    </Unavailable>
  );

  const { headline, counts } = figures(newest);
  const confirmable = newest.state === "previewed" && (newest.preview?.documents ?? 0) > 0;
  const line = confirmLine(place, source, newest);
  const earlier = rest.slice(0, EARLIER_MAX);
  return (
    // biome-ignore lint/a11y/useSemanticElements: a named group of a job's state, figures and actions, not form controls, so not a fieldset
    <div role="group" aria-labelledby={headingId} className="space-y-3">
      <SectionHeading label={`History import of ${source}`} level={4} id={headingId} />
      <p ref={stateRef} role="status" tabIndex={-1} className="text-sm font-medium">
        {stateLine(newest)}
      </p>
      <p role="status" className="text-sm">
        {note}
      </p>
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className="text-text-muted">Job</span>
        <span className="font-mono break-all">{newest.job_id}</span>
        <CopyButton text={newest.job_id} label="Copy job id" className="shrink-0" />
      </div>
      {headline && <p className="text-sm">{headline}</p>}
      {confirmable && (
        <div className="flex flex-col gap-2">
          <MetaList>
            <MetaRow label="Confirm by">{absoluteTime(newest.preview_expires_at)}</MetaRow>
          </MetaList>
          <p className="text-sm">Confirm it with this command:</p>
          <CodeBlock>{line}</CodeBlock>
          <CopyButton text={line} label="Copy the confirm command" className="self-start" />
        </div>
      )}
      {newest.confirmed_at && (
        <MetaList>
          <MetaRow label="Confirmed by">
            <span className="inline-flex flex-wrap items-center gap-2">
              {newest.confirmed_by ? <NameBadge name={newest.confirmed_by} /> : ERASED}
              <span className="text-text-muted">{absoluteTime(newest.confirmed_at)}</span>
            </span>
          </MetaRow>
        </MetaList>
      )}
      <Figures job={newest} counts={counts} />
      {(canCancel(newest.state) || undoable(newest)) && (
        <div className="flex flex-wrap gap-2">
          {canCancel(newest.state) && cancelButton(newest)}
          {undoable(newest) && undoButton(newest)}
        </div>
      )}
      {earlier.length > 0 && (
        <ul aria-label="Earlier imports" className="divide-y divide-border">
          {earlier.map((job) => {
            const target = job.job_id === undoJob?.job_id;
            return (
              <li
                key={job.job_id}
                ref={target ? undoLine : undefined}
                tabIndex={target ? -1 : undefined}
                className="space-y-1 py-1.5 text-xs"
              >
                <div className="flex flex-wrap items-center gap-x-2">
                  <span>{stateLine(job)}</span>
                  <span className="font-mono break-all">{job.job_id}</span>
                  <span className="text-text-muted">{shortDay(job.ended_at || job.created_at)}</span>
                </div>
                {target && (
                  <>
                    <p>{figures(job).headline}</p>
                    {undoable(job) && undoButton(job)}
                  </>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
      {step && (
        <UndoStep
          source={source}
          job={step.job}
          undo={step.undo}
          send={send}
          onSent={(out) => {
            setStep(null);
            took(out);
          }}
          onStale={(why) => {
            setStep(null);
            setNote(why);
          }}
          onClose={() => setStep(null)}
          focusState={() => (undoLine.current ?? stateRef.current)?.focus()}
        />
      )}
    </div>
  );
}

/** The undo's last step, one layer over the details: the count the dry run answered, and
 *  the source's name typed to confirm it. Escape closes it alone and gives the focus back
 *  to Undo import; once the undo is sent the focus goes to the job's state (`focusState`),
 *  since the button left with the job's state. A count that expires closes the step, and
 *  a confirm asked for past the count's expiry is not sent: the step closes, asking to
 *  count again. */
function UndoStep({
  source,
  job,
  undo,
  send,
  onSent,
  onStale,
  onClose,
  focusState,
}: {
  source: string;
  job: Job;
  undo: ArchiveUndoOut;
  send: (body: ImportArchiveBody) => Promise<ImportArchiveResult>;
  onSent: (out: ImportArchiveResult) => void;
  /** Closes the step with why its count no longer holds. */
  onStale: (why: string) => void;
  onClose: () => void;
  /** Focuses the line that shows the job's state: the newest job's state line, or the
   *  earlier job's own line. */
  focusState: () => void;
}) {
  const [typed, setTyped] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sent = useRef(false);
  // Unix seconds, which the hook takes. A confirm in flight is left to its answer, which
  // refuses a count that expired.
  const expires = parseChTime(undo.expires_at);
  const expiresAt = expires ? expires.getTime() / 1000 : null;
  usePreviewExpiry(expiresAt, () => {
    if (!sending) onStale(COUNT_AGAIN);
  });
  const named = typed.trim() === source;
  const confirm = async () => {
    if (!named || sending) return;
    if (expired(expiresAt)) return onStale(COUNT_AGAIN);
    setSending(true);
    setError(null);
    try {
      const out = await send({ undo_job: job.job_id, confirm: typed.trim(), preview_sha256: undo.preview_sha256 });
      sent.current = true;
      onSent(out);
    } catch (e) {
      if (isPreviewStale(e)) return onStale(staleLine(e));
      setError(humanizeError(e));
      setSending(false);
    }
  };
  return (
    <DialogFrame
      open
      onOpenChange={(v) => !v && onClose()}
      title={`Undo the import into ${source}?`}
      layer="confirm"
      width={460}
      onCloseAutoFocus={(e) => {
        if (!sent.current) return;
        e.preventDefault();
        focusState();
      }}
      footer={
        <>
          <CancelButton />
          <Button type="danger" htmlType="button" disabled={!named} loading={sending} onClick={() => void confirm()}>
            {UNDO}
          </Button>
        </>
      }
    >
      <form
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault();
          void confirm();
        }}
      >
        <p className="text-sm">
          Undo removes {count(undo.documents, "document")} this import wrote. Documents live sync rewrote since stay. To
          bring them back, import the archive again.
        </p>
        <TextField
          label={
            <>
              Type <span className="font-mono">{source}</span> to confirm
            </>
          }
          value={typed}
          autoComplete="off"
          onChange={setTyped}
        />
      </form>
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
