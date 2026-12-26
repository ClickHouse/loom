/**
 * The notice a person posts in each channel of a slack source before they say its
 * members were told, and the checkbox that says it. The notice is Loom's text, with the
 * contact the form holds appended, read-only, with Copy notice; without a text (a read
 * the server needed failed) it says so and the checkbox stays off.
 */
import { useId } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { CopyButton } from "../components/CopyButton";
import { Alert } from "../components/ui/Alert";
import { ExternalLink } from "../components/ui";
import { docsUrl } from "../lib/docsLinks";
import {
  ATTESTATION_HELP,
  attestationLabel,
  channelPhrase,
  noticeChangedLead,
  noticeWithContact,
  TICK_ONCE_POSTED,
} from "../lib/knowledgeSources";

/** Shown in place of a notice the server could not build. */
export const NO_NOTICE = "Loom could not build the notice. Check again.";

/** A notice to give before a person says it was given: its heading, the line above it,
 *  the text with the contact appended, read-only, and Copy notice. */
export function NoticeText({
  notice,
  heading,
  lead,
  contact = "",
  id,
}: {
  notice: string;
  /** The block's heading and its section's label. */
  heading: string;
  /** The line above the text. */
  lead: string;
  contact?: string;
  /** The text's id, which the statement's checkbox names in its `aria-describedby`. */
  id?: string;
}) {
  if (!notice) return <Alert state="warning" text={NO_NOTICE} />;
  const text = noticeWithContact(notice, contact);
  return (
    <section aria-label={heading} className="space-y-2 text-sm">
      <h3 className="text-sm font-medium">{heading}</h3>
      <p className="text-xs text-text-muted">{lead}</p>
      <pre id={id} className="whitespace-pre-wrap break-words rounded bg-surface-2 p-2 font-sans text-xs">
        {text}
      </pre>
      <CopyButton text={text} label="Copy notice" />
    </section>
  );
}

export function SlackNotice({
  notice,
  names,
  contact = "",
  lead,
  id,
}: {
  notice: string;
  /** The channels the notice is for, as a sentence names them ("#design"). */
  names: readonly string[];
  contact?: string;
  /** The line above the text; by default where to post it. */
  lead?: string;
  /** The text's id, which the statement's checkbox names in its `aria-describedby`. */
  id?: string;
}) {
  return (
    <NoticeText
      notice={notice}
      heading="Notice to post in each channel"
      lead={lead ?? `Post this in ${channelPhrase(names)} before you tick the box below.`}
      contact={contact}
      id={id}
    />
  );
}

/** The notice a saved change rewrote (the opt-out reaction, retention or mining), shown
 *  once in the dialog that saved the change; Done closes the dialog. Nothing records that
 *  it was posted. */
export function NoticeChanged({
  notice,
  names,
  onDone,
}: {
  notice: string;
  /** The source's readable channels. */
  names: readonly string[];
  onDone: () => void;
}) {
  return (
    <div className="space-y-2">
      <SlackNotice notice={notice} names={names} lead={noticeChangedLead(names)} />
      <div className="flex justify-end">
        <Button type="primary" htmlType="button" onClick={onDone}>
          Done
        </Button>
      </div>
    </div>
  );
}

/** The notice, then the person's statement that it was given: off while there is no
 *  notice, and with the unticked line under it until it is ticked. */
export function NoticeAttestation({
  notice,
  heading,
  lead,
  contact = "",
  label,
  help,
  docsHref,
  docsLabel,
  unticked,
  checked,
  onChange,
  disabled = false,
}: {
  notice: string;
  heading: string;
  lead: string;
  /** Appended to the text and its Copy button. */
  contact?: string;
  /** The checkbox's label, and the help under it with its guide link. */
  label: string;
  help: string;
  docsHref: string;
  docsLabel: string;
  unticked: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
}) {
  const base = useId();
  const noticeId = `${base}-notice`;
  const helpId = `${base}-help`;
  const untickedId = `${base}-unticked`;
  const described = [helpId, notice ? noticeId : "", checked ? "" : untickedId].filter(Boolean).join(" ");
  return (
    <>
      <NoticeText notice={notice} heading={heading} lead={lead} contact={contact} id={noticeId} />
      <div>
        <Checkbox
          label={label}
          checked={checked}
          disabled={disabled || !notice}
          onCheckedChange={(v) => onChange(v === true)}
          aria-describedby={described}
        />
        {/* A div: the link's icon is a block element, which a paragraph may not hold. */}
        <div id={helpId} className="mt-1 text-xs text-text-muted">
          {help}{" "}
          <ExternalLink href={docsHref} size="sm">
            {docsLabel}
          </ExternalLink>
        </div>
        {!checked && (
          <p id={untickedId} className="text-xs text-text-muted">
            {unticked}
          </p>
        )}
      </div>
    </>
  );
}

/** A recording source's notice to the people whose meetings it reads, and the statement
 *  that it was given. */
export function RecordingAttestation({
  notice,
  checked,
  onChange,
  disabled = false,
}: {
  notice: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
}) {
  return (
    <NoticeAttestation
      notice={notice}
      heading="Notice to give the people whose meetings this source reads"
      lead="Give this notice to the people whose meetings this source reads, by email or where they read announcements, before you tick the box below."
      label="I gave this notice to the people whose meetings it reads"
      help="Loom records who confirmed it and a fingerprint of the notice."
      // The knowledge page's section on a recording source: its scopes, audience and notice.
      docsHref={docsUrl("features/knowledge.md", "a-recording-source")}
      docsLabel="Recording sources guide"
      unticked="Tick it once the notice was given."
      checked={checked}
      onChange={onChange}
      disabled={disabled}
    />
  );
}

/** The notice, then the person's statement that they posted it in each channel: off
 *  while there is no notice, and with a line under it until it is ticked. */
export function SlackAttestation({
  notice,
  names,
  contact = "",
  days,
  checked,
  onChange,
  disabled = false,
  again = false,
}: {
  notice: string;
  names: readonly string[];
  contact?: string;
  /** The source's days of earlier threads. */
  days: number;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  /** The channels are read again. */
  again?: boolean;
}) {
  return (
    <NoticeAttestation
      notice={notice}
      heading="Notice to post in each channel"
      lead={`Post this in ${channelPhrase(names)} before you tick the box below.`}
      contact={contact}
      label={attestationLabel(names, days, again)}
      help={ATTESTATION_HELP}
      docsHref={docsUrl("guides/slack-channels.md")}
      docsLabel="Slack setup guide"
      unticked={TICK_ONCE_POSTED}
      checked={checked}
      onChange={onChange}
      disabled={disabled}
    />
  );
}

/** A refused slack check, add or update, one line per failure (`slackRefusalLines`). The
 *  alert wraps the list, so the list keeps its own role. */
export function SlackRefusal({ lines }: { lines: string[] }) {
  return (
    <div role="alert" className="text-sm text-danger">
      <ul className="list-disc pl-5">
        {lines.map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
    </div>
  );
}
