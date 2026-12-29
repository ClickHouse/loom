/**
 * A mail source in Add a source's worker-subject form: "Mailbox or list archive" names the
 * mailboxes the source reads and, for a mailbox the directory reports no type for, a person
 * admin's attestation of its purpose and owning team. The review answers each mailbox's
 * verdict in the server's words: read, waiting for the worker's evidence, or refused with
 * the rule that refused it; the source's card lists each mailbox with the same text once a
 * pass reported its evidence (`MailboxList`). A mailbox whose address is or was any
 * person's, or that the worker reports as a user mailbox, is refused, and no attestation
 * reads it; the save of a refused mailbox is refused with each one's text. A server a
 * release behind answers no verdicts, and the review saves nothing it answered. The texts
 * are the server's (`sdk/testdata/refusals/mail_guard.json`), never written here.
 *
 * Beside "Mailbox or list archive", Upload opens the Library's upload for mail already
 * exported as `.eml` or `.mbox` files, its threads for a mailbox a mail source names.
 *
 * The sender options say what a thread keeps of outside senders, excluded senders,
 * automated mail and attachment names; each is sent only when it differs from the
 * server's default, so a source that keeps the defaults saves while a replica is a release
 * behind. The review and the card show the terms line the server answers
 * (`mail_terms_line`), unchanged: no client words a source's terms.
 */
import { useId } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type {
  ExternalSenders,
  MailboxAttestation,
  MailboxVerdict,
  MailTerms,
  SourceAssignment,
} from "../api/knowledgeSources";
import { fieldError } from "../components/ui";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { ApiError } from "../lib/errors";
import { notApplied, notAppliedLine } from "../lib/notApplied";

// The server's bounds: a mailbox is one email address, and purpose and owner are short.
const ADDRESS_MAX = 254;
const TEXT_MAX = 200;
const ADDRESS_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
// A sender exclusion: an address or an `@domain`, at most the server's 500.
const EXCLUSION_RE = /^([^@\s]+)?@[^@\s]+\.[^@\s]+$/;
const EXCLUSIONS_MAX = 500;

export const MAIL_WORDS = {
  reads: "What the source reads",
  documents: "Documents",
  mail: "Mailbox or list archive",
  mailHint: "A shared, group or list mailbox, each thread one document. A person's mailbox is refused.",
  upload: "Upload .eml or .mbox files",
  uploadNote:
    "Mail already exported as files goes to the Library instead, one document a thread, for a mailbox a mail source here names or as your own.",
  mailboxes: "Mailboxes",
  mailboxesNote: "One address a line: a shared, group, list or resource mailbox, never a person's.",
  mailboxesWrong: "Each line is one email address.",
  attestation: (address: string) => `Attestation of ${address}`,
  attestationNote:
    "Only for a mailbox the directory reports no type for. It never admits a person's address or a user mailbox.",
  purpose: "Purpose",
  owner: "Owning team",
  attestationHalf: "An attestation states both the purpose and the owning team.",
  ack: "Acknowledge that the credential's reach cannot be checked",
  ackNote:
    "Only when the provider cannot scope the credential to these mailboxes. A credential that reaches more is still refused.",
  external: "Senders outside the organization",
  externalInclude: "Include",
  externalIncludeHint:
    "Their bodies are kept only where the provider's terms allow it. A sender is outside unless the organization verified their domain, and a deployment with no cell router verifies none.",
  externalOmit: "Keep without bodies",
  externalOmitHint: "Each message keeps its sender, time and link.",
  externalExclude: "Leave out",
  exclusions: "Senders left out",
  exclusionsNote: "One address or @domain a line; their messages are never read into a thread.",
  exclusionsWrong: "Each line is one address or @domain, at most 500.",
  automated: "Automated mail",
  automatedExclude: "Leave out",
  automatedInclude: "Include",
  attachmentNames: "List attachment names and sizes in each message's turn; content is never read.",
  wide: (readers: number, noun: string) =>
    `Every reader of this ${noun} reads each thread, not only each mailbox's delegates or members: ${readers.toLocaleString("en-US")} ${readers === 1 ? "person" : "people"} through grants on it${noun === "collection" ? " and the collections above it" : ""}.`,
  refused: "Remove or change each refused mailbox before saving.",
  unapplied:
    "The server that answered does not read mail sources yet, so no guard would check these mailboxes. Try again once every Loom process runs this release.",
  unappliedSaved: (name: string) =>
    `${name} was assigned without its mailboxes: the server that took the save does not read mail sources yet, so no guard checks it. Pause or remove the source, then assign it again once every Loom process runs this release.`,
  sendersThen: (name: string, count: number) =>
    `Set ${count === 1 ? "it" : "them"} on ${name} once every Loom process runs this release.`,
} as const;

// The fields the mailbox guard reads, which a server that runs no guard names in
// `ignored_args`. A server that runs the guard but not the sender rules ignores only
// those, so they say nothing of whether the guard ran.
const GUARD_FIELDS = new Set(["shape", "mailboxes", "mailbox_attestations", "mailbox_credential_ack"]);

// The sender rules, which a server that runs the mailbox guard but not the rules takes as
// unknown: it stores the source with the default rules and names them in `ignored_args`.
const SENDER_FIELDS = ["external_senders", "sender_exclusions", "automated_senders", "attachment_names"] as const;

/** How a not-applied line names each sender rule. */
const SENDER_LABELS: Readonly<Record<string, string>> = {
  external_senders: "the outside-sender rule",
  sender_exclusions: "the sender exclusions",
  automated_senders: "the automated-mail rule",
  attachment_names: "the attachment-names setting",
};

/** What the mail fields hold: off for a source of documents. */
export interface MailDraft {
  on: boolean;
  mailboxes: string;
  /** Purpose and owner by address, as typed; an address with neither attests nothing. */
  attestations: Record<string, { purpose: string; owner: string }>;
  ack: boolean;
  external: ExternalSenders;
  /** The sender exclusions as typed, one a line. */
  exclusions: string;
  automated: "include" | "exclude";
  attachmentNames: boolean;
}

export const EMPTY_MAIL: MailDraft = {
  on: false,
  mailboxes: "",
  attestations: {},
  ack: false,
  external: "include",
  exclusions: "",
  automated: "exclude",
  attachmentNames: true,
};

/** The addresses typed, lower-cased, each once, in order. */
export function mailboxesOf(text: string): string[] {
  return [
    ...new Set(
      text
        .split("\n")
        .map((line) => line.trim().toLowerCase())
        .filter(Boolean),
    ),
  ];
}

/** Why the typed mailboxes cannot be sent, or "". */
export function mailboxesProblem(addresses: string[]): string {
  return addresses.some((a) => a.length > ADDRESS_MAX || !ADDRESS_RE.test(a)) ? MAIL_WORDS.mailboxesWrong : "";
}

/** Why the typed sender exclusions cannot be sent, or "". */
export function exclusionsProblem(exclusions: string[]): string {
  return exclusions.length > EXCLUSIONS_MAX || exclusions.some((e) => e.length > ADDRESS_MAX || !EXCLUSION_RE.test(e))
    ? MAIL_WORDS.exclusionsWrong
    : "";
}

/** The fields an assignment sends for `draft`: none for a source of documents, null while
 *  the mailboxes, an attestation or an exclusion cannot be sent. A sender option is sent
 *  only when it is not the server's default. */
export function mailFields(draft: MailDraft): Partial<SourceAssignment> | null {
  if (!draft.on) return {};
  const mailboxes = mailboxesOf(draft.mailboxes);
  if (mailboxes.length === 0 || mailboxesProblem(mailboxes)) return null;
  const exclusions = mailboxesOf(draft.exclusions);
  if (exclusionsProblem(exclusions)) return null;
  const attestations: MailboxAttestation[] = [];
  for (const address of mailboxes) {
    const typed = draft.attestations[address];
    const purpose = typed?.purpose.trim() ?? "";
    const owner = typed?.owner.trim() ?? "";
    if (!purpose && !owner) continue;
    if (!purpose || !owner || purpose.length > TEXT_MAX || owner.length > TEXT_MAX) return null;
    attestations.push({ address, purpose, owner });
  }
  return {
    shape: "email_thread",
    mailboxes,
    ...(attestations.length ? { mailbox_attestations: attestations } : {}),
    ...(draft.ack ? { mailbox_credential_ack: true } : {}),
    ...(draft.external !== "include" ? { external_senders: draft.external } : {}),
    ...(exclusions.length ? { sender_exclusions: exclusions } : {}),
    ...(draft.automated !== "exclude" ? { automated_senders: draft.automated } : {}),
    ...(draft.attachmentNames ? {} : { attachment_names: "off" as const }),
  };
}

/** The terms line an answer carries for a mail source, as the server words it. */
export function mailTermsLines(out: MailTerms): string[] {
  return out.mail_terms_line ? [out.mail_terms_line] : [];
}

/** Each mailbox an answer names, in the server's words: its line, then its second line
 *  and a refused one's refusal. */
export function mailboxLines(mailboxes: MailboxVerdict[] | undefined): string[] {
  return (mailboxes ?? []).flatMap((m) =>
    [`${m.address}: ${m.text}`, m.scope_text, m.verdict === "refused" ? m.refusal : ""].filter(Boolean),
  );
}

/** Each mailbox of a mail source as its card lists it after a pass, in the server's
 *  words: its line, then its second line and a refused one's refusal. */
export function MailboxList({ mailboxes }: { mailboxes: MailboxVerdict[] }) {
  return (
    <ul className="space-y-1">
      {mailboxes.map((m) => (
        <li key={m.address}>
          {mailboxLines([m]).map((line) => (
            <div key={line}>{line}</div>
          ))}
        </li>
      ))}
    </ul>
  );
}

/** Whether an answer to `sent`'s mail fields comes from a server that runs no mailbox
 *  guard: it answers no `mailboxes` or names a guard field it ignored. */
export function mailUnapplied(
  sent: Partial<SourceAssignment>,
  out: { mailboxes?: MailboxVerdict[]; ignored_args?: string[] },
): boolean {
  if (sent.shape === undefined) return false;
  return !out.mailboxes || (out.ignored_args ?? []).some((f) => GUARD_FIELDS.has(f));
}

/** The sender rules `sent` carries that the answer names as ignored, in sent order. */
export function sendersUnapplied(sent: Partial<SourceAssignment>, out: { ignored_args?: string[] | null }): string[] {
  return notApplied(
    out,
    SENDER_FIELDS.filter((f) => sent[f] !== undefined),
  );
}

/** The line of sender rules an answer did not apply: a review's, or with `saved` the
 *  line of a save that added the source without them. */
export function sendersLine(missed: readonly string[], saved?: string): string {
  return saved === undefined
    ? notAppliedLine(missed, { labels: SENDER_LABELS })
    : notAppliedLine(missed, {
        stored: "Added",
        labels: SENDER_LABELS,
        then: MAIL_WORDS.sendersThen(saved, missed.length),
      });
}

/** Whether the guard refuses any mailbox an answer names. */
export function anyRefused(mailboxes: MailboxVerdict[] | undefined): boolean {
  return (mailboxes ?? []).some((m) => m.verdict === "refused");
}

/** The text of each mailbox a refusal names, after its address when the text does not
 * name it (a credential's refusal), or null for another refusal. */
export function mailboxRefusals(e: unknown): string[] | null {
  if (!(e instanceof ApiError)) return null;
  const named = e.detail.mailboxes;
  if (!Array.isArray(named) || named.length === 0) return null;
  return named
    .map((m) => {
      const { address, text } = m as { address?: unknown; text?: unknown };
      const said = String(text ?? "");
      const at = String(address ?? "");
      return said && !said.includes(at) ? `${at}: ${said}` : said;
    })
    .filter(Boolean);
}

/** The mail fields of the worker-subject form; `onUpload`, when the page can open the
 *  Library's upload, offers it for mail already exported as files. */
export function MailSourceFields({
  draft,
  onDraft,
  disabled,
  onUpload,
}: {
  draft: MailDraft;
  onDraft: (next: MailDraft) => void;
  disabled: boolean;
  onUpload?: () => void;
}) {
  const id = useId();
  const change = (next: Partial<MailDraft>) => onDraft({ ...draft, ...next });
  const addresses = mailboxesOf(draft.mailboxes);
  const wrong = draft.mailboxes.trim() ? mailboxesProblem(addresses) : "";
  const exclusionsWrong = draft.exclusions.trim() ? exclusionsProblem(mailboxesOf(draft.exclusions)) : "";
  const attest = (address: string, next: Partial<{ purpose: string; owner: string }>) => {
    const held = draft.attestations[address] ?? { purpose: "", owner: "" };
    change({ attestations: { ...draft.attestations, [address]: { ...held, ...next } } });
  };
  return (
    <>
      <ChoiceGroup
        label={MAIL_WORDS.reads}
        value={draft.on ? "mail" : "documents"}
        onChange={(value) => change({ on: value === "mail" })}
        disabled={disabled}
        options={[
          { value: "documents", label: MAIL_WORDS.documents },
          { value: "mail", label: MAIL_WORDS.mail, hint: MAIL_WORDS.mailHint },
        ]}
      />
      {draft.on && (
        <>
          {onUpload && (
            <div>
              <Button
                type="secondary"
                htmlType="button"
                onClick={onUpload}
                disabled={disabled}
                aria-describedby={`${id}-upload-note`}
              >
                {MAIL_WORDS.upload}
              </Button>
              <p id={`${id}-upload-note`} className="mt-1 text-xs text-text-muted">
                {MAIL_WORDS.uploadNote}
              </p>
            </div>
          )}
          <div>
            <TextAreaField
              label={MAIL_WORDS.mailboxes}
              rows={3}
              spellCheck={false}
              value={draft.mailboxes}
              onChange={(value: string) => change({ mailboxes: value })}
              disabled={disabled}
              {...fieldError(`${id}-mailboxes-error`, wrong)}
              aria-describedby={wrong ? `${id}-mailboxes-error ${id}-mailboxes-note` : `${id}-mailboxes-note`}
            />
            <p id={`${id}-mailboxes-note`} className="mt-1 text-xs text-text-muted">
              {MAIL_WORDS.mailboxesNote}
            </p>
          </div>
          {!wrong &&
            addresses.map((address) => {
              const typed = draft.attestations[address] ?? { purpose: "", owner: "" };
              const half = Boolean(typed.purpose.trim()) !== Boolean(typed.owner.trim());
              const noteId = `${id}-${address}-note`;
              return (
                <fieldset key={address} className="space-y-2" aria-describedby={noteId}>
                  <legend className="mb-1.5 block text-xs font-medium text-text-muted">
                    {MAIL_WORDS.attestation(address)}
                  </legend>
                  <p id={noteId} className="m-0 text-xs text-text-muted">
                    {half ? MAIL_WORDS.attestationHalf : MAIL_WORDS.attestationNote}
                  </p>
                  <TextField
                    label={MAIL_WORDS.purpose}
                    value={typed.purpose}
                    maxLength={TEXT_MAX}
                    onChange={(value: string) => attest(address, { purpose: value })}
                    disabled={disabled}
                  />
                  <TextField
                    label={MAIL_WORDS.owner}
                    value={typed.owner}
                    maxLength={TEXT_MAX}
                    onChange={(value: string) => attest(address, { owner: value })}
                    disabled={disabled}
                  />
                </fieldset>
              );
            })}
          <div>
            <Checkbox
              label={MAIL_WORDS.ack}
              checked={draft.ack}
              onCheckedChange={(on) => change({ ack: on === true })}
              disabled={disabled}
              aria-describedby={`${id}-ack-note`}
            />
            <p id={`${id}-ack-note`} className="mt-1 text-xs text-text-muted">
              {MAIL_WORDS.ackNote}
            </p>
          </div>
          <ChoiceGroup
            label={MAIL_WORDS.external}
            value={draft.external}
            onChange={(value) => change({ external: value })}
            disabled={disabled}
            options={[
              { value: "include", label: MAIL_WORDS.externalInclude, hint: MAIL_WORDS.externalIncludeHint },
              { value: "omit_bodies", label: MAIL_WORDS.externalOmit, hint: MAIL_WORDS.externalOmitHint },
              { value: "exclude", label: MAIL_WORDS.externalExclude },
            ]}
          />
          <div>
            <TextAreaField
              label={MAIL_WORDS.exclusions}
              rows={2}
              spellCheck={false}
              value={draft.exclusions}
              onChange={(value: string) => change({ exclusions: value })}
              disabled={disabled}
              {...fieldError(`${id}-exclusions-error`, exclusionsWrong)}
              aria-describedby={
                exclusionsWrong ? `${id}-exclusions-error ${id}-exclusions-note` : `${id}-exclusions-note`
              }
            />
            <p id={`${id}-exclusions-note`} className="mt-1 text-xs text-text-muted">
              {MAIL_WORDS.exclusionsNote}
            </p>
          </div>
          <ChoiceGroup
            label={MAIL_WORDS.automated}
            inline
            value={draft.automated}
            onChange={(value) => change({ automated: value })}
            disabled={disabled}
            options={[
              { value: "exclude", label: MAIL_WORDS.automatedExclude },
              { value: "include", label: MAIL_WORDS.automatedInclude },
            ]}
          />
          <Checkbox
            label={MAIL_WORDS.attachmentNames}
            checked={draft.attachmentNames}
            onCheckedChange={(on) => change({ attachmentNames: on === true })}
            disabled={disabled}
          />
        </>
      )}
    </>
  );
}
