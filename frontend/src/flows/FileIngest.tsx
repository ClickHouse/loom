/**
 * The pieces both add dialogs show for a file: what the deployment will read it as
 * (`knowledge.formats`), who a mail file's threads are for, and where its ingest job is.
 * The browser parses nothing: the server's extractor does, and the document shows its
 * text once it publishes.
 */
import { useEffect, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Select } from "@clickhouse/click-ui/Select";
import { type Identity, type KnowledgeFormats, type KnowledgeIngestStatus, knowledgeFormats } from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { formatBytesShort } from "../lib/format";
import type { FileVerdict } from "../lib/fileIngest";
import type { KnowledgeSource } from "../lib/knowledgeSources";

/** The deployment's formats, read when `open` turns true; null until read, or from a
 *  server that predates `knowledge.formats`. */
export function useKnowledgeFormats(id: Pick<Identity, "org" | "namespace">, open: boolean): KnowledgeFormats | null {
  return useKnowledgeFormatsRead(id, open).formats;
}

/** The deployment's formats and whether the read has answered: `settled` false while it
 *  is on its way, true once it answered, with `formats` null when it could not be read. */
export function useKnowledgeFormatsRead(
  id: Pick<Identity, "org" | "namespace">,
  open: boolean,
): { formats: KnowledgeFormats | null; settled: boolean } {
  const [read, setRead] = useState<{ formats: KnowledgeFormats | null; settled: boolean }>({
    formats: null,
    settled: false,
  });
  const { org, namespace } = id;
  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController();
    knowledgeFormats({ org, namespace }, { signal: ctrl.signal })
      .then((formats) => setRead({ formats, settled: true }))
      // Unread: the one-file dialog still sends the file and reports the job.
      .catch(() => {
        if (!ctrl.signal.aborted) setRead({ formats: null, settled: true });
      });
    return () => ctrl.abort();
  }, [open, org, namespace]);
  return read;
}

/** The formats a person can pick, in words: "markdown, pdf, …" (the available ones), with the
 *  extensions of one whose name is none of them ("transcript (.vtt, .transcript.json)"). */
export function readableFormats(formats: KnowledgeFormats | null): string {
  if (!formats) return "";
  return formats.formats
    .filter((f) => f.available)
    .map((f) =>
      f.extensions.length && !f.extensions.includes(f.format)
        ? `${f.format} (${f.extensions.map((e) => `.${e}`).join(", ")})`
        : f.format,
    )
    .join(", ");
}

/** A picked file: its name, size and the format it is read as, with whether this
 *  deployment reads it. */
export function PickedFile({ file, verdict }: { file: File; verdict: FileVerdict }) {
  return (
    <div className="flex flex-wrap items-center justify-center gap-2">
      <Icon name="document" size="sm" aria-hidden="true" />
      <span className="font-medium break-all">{file.name}</span>
      <span className="text-text-muted">· {formatBytesShort(file.size)}</span>
      {verdict.format && (
        <Badge
          size="sm"
          state={verdict.available === false ? "danger" : verdict.available ? "success" : "neutral"}
          text={
            verdict.available === false
              ? `${verdict.format}: not read here`
              : verdict.available === null
                ? `${verdict.format}: can't check now`
                : verdict.format
          }
        />
      )}
    </div>
  );
}

/** "Publish what could be read" for a file part of which may not extract. */
export function AllowPartial({
  checked,
  onChange,
  disabled = false,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  disabled?: boolean;
}) {
  return (
    <Checkbox
      label="Publish what could be read if part of the file cannot be (marked partial)"
      checked={checked}
      disabled={disabled}
      onCheckedChange={(c) => onChange(c === true)}
    />
  );
}

/** Where the upload and its job are: one line, read out as it changes. */
export function IngestProgress({ step }: { step: string }) {
  if (!step) return null;
  return (
    <p role="status" aria-live="polite" className="text-sm text-text-muted">
      {step}
    </p>
  );
}

/** The format the server threads a `.eml` or `.mbox` file as. */
export const MAIL_FORMAT = "mail";

export const MAIL_WORDS = {
  group: "Who the threads are for",
  forMailbox: "For mailbox",
  mailbox: "Mailbox",
  own: "Your own thread",
  ownHelp: "Only you can read a thread uploaded as your own",
  noSource: "To upload a team mailbox's mail, add its mail source first: From a spec, From a table or Push",
} as const;

/** One mailbox a mail file can be uploaded for: the address and the mail source naming it. */
export interface MailTarget {
  mailbox: string;
  mail_source: string;
}

/** Who a mail file's threads are written for: a mailbox of a mail source, or null for the
 *  uploader's own threads. */
export type MailChoice = MailTarget | null;

/** The mailboxes of the namespace's mail sources, by address then source: those a source
 *  answers with its mailboxes, which a namespace admin is answered. */
export function mailTargets(sources: readonly Pick<KnowledgeSource, "name" | "mailboxes">[]): MailTarget[] {
  return sources
    .flatMap((s) => (s.mailboxes ?? []).map((m) => ({ mailbox: m.address, mail_source: s.name })))
    .sort((a, b) => a.mailbox.localeCompare(b.mailbox) || a.mail_source.localeCompare(b.mail_source));
}

/** The namespace's mail targets, read when `open` turns true; [] until read, and when the
 *  sources cannot be read, which leaves a person their own threads. */
export function useMailTargets(id: Pick<Identity, "org" | "namespace">, open: boolean): MailTarget[] {
  const [targets, setTargets] = useState<MailTarget[]>([]);
  const { org, namespace } = id;
  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController();
    listKnowledgeSources({ org, namespace }, { signal: ctrl.signal })
      .then((list) => setTargets(mailTargets(list.sources)))
      .catch(() => {
        if (!ctrl.signal.aborted) setTargets([]);
      });
    return () => ctrl.abort();
  }, [open, org, namespace]);
  return targets;
}

/** The ingest fields of a mail choice: the mailbox and its source, or none for one's own. */
export function mailFields(choice: MailChoice): Partial<MailTarget> {
  return choice ? { mailbox: choice.mailbox, mail_source: choice.mail_source } : {};
}

const keyOf = (t: MailTarget) => `${t.mail_source}\u0000${t.mailbox}`;

/** Who a mail file's threads are for: "For mailbox", with the namespace's mail sources'
 *  mailboxes to pick from, or "Your own thread", which only the uploader reads. With no
 *  mail source, only their own, and how to add one. */
export function MailTargetPicker({
  targets,
  value,
  onChange,
  disabled = false,
}: {
  targets: readonly MailTarget[];
  value: MailChoice;
  onChange: (choice: MailChoice) => void;
  disabled?: boolean;
}) {
  const options = [
    ...(targets.length ? [{ value: "mailbox" as const, label: MAIL_WORDS.forMailbox }] : []),
    { value: "own" as const, label: MAIL_WORDS.own, hint: MAIL_WORDS.ownHelp },
  ];
  return (
    <div className="space-y-2">
      <ChoiceGroup
        label={MAIL_WORDS.group}
        value={value ? "mailbox" : "own"}
        onChange={(v) => onChange(v === "mailbox" && targets.length ? (value ?? targets[0]) : null)}
        options={options}
        disabled={disabled}
        description={targets.length ? undefined : MAIL_WORDS.noSource}
      />
      {value && targets.length > 0 && (
        <Select
          label={MAIL_WORDS.mailbox}
          value={keyOf(value)}
          onSelect={(k) => onChange(targets.find((t) => keyOf(t) === k) ?? null)}
          options={targets.map((t) => ({ value: keyOf(t), label: `${t.mailbox} (${t.mail_source})` }))}
          disabled={disabled}
        />
      )}
    </div>
  );
}

/** What a finished mail job wrote, in one line: its threads, and those it left out. */
export function mailAddedLine(uri: string, status: Pick<KnowledgeIngestStatus, "coverage" | "state">): string {
  const c = status.coverage ?? {};
  const n = c.threads ?? 0;
  const left = [
    c.not_own ? `${c.not_own} not yours` : "",
    c.skipped_automated ? `${c.skipped_automated} automated mail only` : "",
  ].filter(Boolean);
  const partial = status.state === "partial" ? ", partial: some threads were not written" : "";
  return `Added ${n} thread${n === 1 ? "" : "s"} from ${uri}${left.length ? ` (left out: ${left.join(", ")})` : ""}${partial}`;
}
