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
 */
import { useId } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { MailboxAttestation, MailboxVerdict, SourceAssignment } from "../api/knowledgeSources";
import { fieldError } from "../components/ui";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { ApiError } from "../lib/errors";

// The server's bounds: a mailbox is one email address, and purpose and owner are short.
const ADDRESS_MAX = 254;
const TEXT_MAX = 200;
const ADDRESS_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

export const MAIL_WORDS = {
  reads: "What the source reads",
  documents: "Documents",
  mail: "Mailbox or list archive",
  mailHint: "A shared, group or list mailbox, each thread one document. A person's mailbox is refused.",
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
  refused: "Remove or change each refused mailbox before saving.",
  unapplied:
    "The server that answered does not read mail sources yet, so no guard would check these mailboxes. Try again once every Loom process runs this release.",
  unappliedSaved: (name: string) =>
    `${name} was assigned without its mailboxes: the server that took the save does not read mail sources yet, so no guard checks it. Pause or remove the source, then assign it again once every Loom process runs this release.`,
} as const;

// The mail fields, which a server a release behind names in `ignored_args`.
const MAIL_FIELDS = new Set(["shape", "mailboxes", "mailbox_attestations", "mailbox_credential_ack"]);

/** What the mail fields hold: off for a source of documents. */
export interface MailDraft {
  on: boolean;
  mailboxes: string;
  /** Purpose and owner by address, as typed; an address with neither attests nothing. */
  attestations: Record<string, { purpose: string; owner: string }>;
  ack: boolean;
}

export const EMPTY_MAIL: MailDraft = { on: false, mailboxes: "", attestations: {}, ack: false };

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

/** The fields an assignment sends for `draft`: none for a source of documents, null while
 *  the mailboxes or an attestation cannot be sent. */
export function mailFields(draft: MailDraft): Partial<SourceAssignment> | null {
  if (!draft.on) return {};
  const mailboxes = mailboxesOf(draft.mailboxes);
  if (mailboxes.length === 0 || mailboxesProblem(mailboxes)) return null;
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
  };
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

/** Whether an answer to `sent`'s mail fields comes from a server a release behind: it
 *  answers no `mailboxes` and names the fields it ignored, so no guard reads the source. */
export function mailUnapplied(
  sent: Partial<SourceAssignment>,
  out: { mailboxes?: MailboxVerdict[]; ignored_args?: string[] },
): boolean {
  if (sent.shape === undefined) return false;
  return !out.mailboxes || (out.ignored_args ?? []).some((f) => MAIL_FIELDS.has(f));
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

/** The mail fields of the worker-subject form. */
export function MailSourceFields({
  draft,
  onDraft,
  disabled,
}: {
  draft: MailDraft;
  onDraft: (next: MailDraft) => void;
  disabled: boolean;
}) {
  const id = useId();
  const change = (next: Partial<MailDraft>) => onDraft({ ...draft, ...next });
  const addresses = mailboxesOf(draft.mailboxes);
  const wrong = draft.mailboxes.trim() ? mailboxesProblem(addresses) : "";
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
        </>
      )}
    </>
  );
}
