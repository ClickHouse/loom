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
import {
  type Identity,
  type KnowledgeFormats,
  type KnowledgeIngestFields,
  type KnowledgeIngestStatus,
  knowledgeFormats,
} from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { formatBytesShort } from "../lib/format";
import type { FileVerdict } from "../lib/fileIngest";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { type HeldRole, useNamespaceRole } from "../lib/namespaceRole";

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

/** The formats a person can pick, in words: "markdown, pdf, …" (the available ones, less
 *  those the form refuses, `refused`), with the extensions of one whose name is none of
 *  them ("transcript (.vtt, .transcript.json)"). */
export function readableFormats(formats: KnowledgeFormats | null, refused: readonly string[] = []): string {
  if (!formats) return "";
  return formats.formats
    .filter((f) => f.available && !refused.includes(f.format))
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

export const MAIL_UPLOAD_WORDS = {
  group: "Who the threads are for",
  forMailbox: "For mailbox",
  mailbox: "Mailbox",
  own: "Your own thread",
  ownHelp: "This place's other readers do not see a thread uploaded as your own",
  noSource: "To upload a team mailbox's mail, add its mail source first: Add a source, then Mailbox or list archive",
  adminOnly: "Only an admin of this place picks a team mailbox to upload its mail for",
  notReplaced:
    "A mail file becomes one document a thread, not the next revision of this one: add it with Add document.",
  notRepoDoc:
    "A mail file becomes one document a thread, not one repository document: add it with the Library's Add document.",
} as const;

/** `verdict`, refused with `refusal` when the file is mail: for a form that writes a file
 *  as one document at its one address, where the server makes a mail file one document a
 *  thread. */
export function refuseMail(verdict: FileVerdict, refusal: string): FileVerdict {
  return verdict.format === MAIL_FORMAT && !verdict.refusal ? { ...verdict, refusal } : verdict;
}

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

/** Who a mail file's threads are for, as an upload form holds it. */
export interface MailPick {
  /** The namespace's mail targets: [] until read, and when the sources cannot be read,
   *  which leaves a person their own threads. */
  targets: MailTarget[];
  /** The caller's role on the namespace, which says why no mailbox is offered. */
  role: HeldRole | null;
  /** The person's pick; until they pick, the first target for an upload opened for a
   *  mailbox, else their own threads. */
  choice: MailChoice;
  pick: (choice: MailChoice) => void;
  /** Forgets the pick: the choice is the opening one again. */
  clear: () => void;
}

/** The mail pick of an upload form, whose targets are read when `open` turns true;
 *  `forMailbox` for one opened from a mail source, which starts on its first mailbox. */
export function useMailPick(id: Pick<Identity, "org" | "namespace">, open: boolean, forMailbox = false): MailPick {
  const [targets, setTargets] = useState<MailTarget[]>([]);
  const [picked, setPicked] = useState<MailChoice | undefined>(undefined);
  const role = useNamespaceRole(id.namespace);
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
  const choice = picked !== undefined ? picked : forMailbox ? (targets[0] ?? null) : null;
  return { targets, role, choice, pick: setPicked, clear: () => setPicked(undefined) };
}

/** The ingest fields of a mail choice: the mailbox and its source, or `own_mail` for one's
 *  own, so a server a release behind names one of them in `ignored_args`. */
export function mailFields(choice: MailChoice): Pick<KnowledgeIngestFields, "mailbox" | "mail_source" | "own_mail"> {
  return choice ? { mailbox: choice.mailbox, mail_source: choice.mail_source } : { own_mail: true };
}

const keyOf = (t: MailTarget) => `${t.mail_source}\u0000${t.mailbox}`;

/** Why no mailbox is offered, for the caller's role on the place: an admin, who is
 *  answered the mail sources' mailboxes, has none and can add one; anyone else is answered
 *  none. Unsaid while the role is not known. */
function noTargetLine(role: HeldRole | null): string | undefined {
  if (role === null) return undefined;
  return role === "admin" ? MAIL_UPLOAD_WORDS.noSource : MAIL_UPLOAD_WORDS.adminOnly;
}

/** Who a mail file's threads are for: "For mailbox", with the namespace's mail sources'
 *  mailboxes to pick from, or "Your own thread", which only the uploader reads. With no
 *  mailbox to pick, only their own, and why: an admin is told how to add a mail source,
 *  anyone else that only an admin picks a mailbox (`role`, the caller's on the place). */
export function MailTargetPicker({
  targets,
  role,
  value,
  onChange,
  disabled = false,
}: {
  targets: readonly MailTarget[];
  role: HeldRole | null;
  value: MailChoice;
  onChange: (choice: MailChoice) => void;
  disabled?: boolean;
}) {
  const options = [
    ...(targets.length ? [{ value: "mailbox" as const, label: MAIL_UPLOAD_WORDS.forMailbox }] : []),
    { value: "own" as const, label: MAIL_UPLOAD_WORDS.own, hint: MAIL_UPLOAD_WORDS.ownHelp },
  ];
  return (
    <div className="space-y-2">
      <ChoiceGroup
        label={MAIL_UPLOAD_WORDS.group}
        value={value ? "mailbox" : "own"}
        onChange={(v) => onChange(v === "mailbox" && targets.length ? (value ?? targets[0]) : null)}
        options={options}
        disabled={disabled}
        description={targets.length ? undefined : noTargetLine(role)}
      />
      {value && targets.length > 0 && (
        <Select
          label={MAIL_UPLOAD_WORDS.mailbox}
          value={keyOf(value)}
          onSelect={(k) => onChange(targets.find((t) => keyOf(t) === k) ?? null)}
          options={targets.map((t) => ({ value: keyOf(t), label: `${t.mailbox} (${t.mail_source})` }))}
          disabled={disabled}
        />
      )}
    </div>
  );
}

/** What a finished mail job wrote, in one line: its threads, those it left out (another
 *  person's, and those whose every message is automated mail or a sender left out), and
 *  the messages sent only as HTML that were kept with no body. */
export function mailAddedLine(uri: string, status: Pick<KnowledgeIngestStatus, "coverage" | "state">): string {
  const c = status.coverage ?? {};
  const n = c.threads ?? 0;
  const left = [
    c.not_own ? `${c.not_own} not yours` : "",
    c.skipped_automated ? `${c.skipped_automated} automated or from senders left out` : "",
  ].filter(Boolean);
  const html = c.html_unread
    ? `; ${c.html_unread} message${c.html_unread === 1 ? "" : "s"} sent only as HTML kept with no body`
    : "";
  const partial = status.state === "partial" ? ", partial: some threads were not written" : "";
  return `Added ${n} thread${n === 1 ? "" : "s"} from ${uri}${left.length ? ` (left out: ${left.join(", ")})` : ""}${html}${partial}`;
}
