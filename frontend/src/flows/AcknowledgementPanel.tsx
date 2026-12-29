import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { ExposureRoots, MailboxRoots, shownRoots } from "../components/ExposureRoots";
import { namesMailboxes, type SourceExposure } from "../lib/knowledgeSources";

/** The acknowledgement a collection-wide source whose upstream could restrict its items
 *  takes, as Add a source and an assignment's review show it: what it exposes, who reads
 *  it, and the box. A page store source (`kind` notion) shows its roots with their page
 *  counts in a table, and a mail source its mailboxes with their members and threads. */
export function AcknowledgementPanel({
  exposure,
  readerCount,
  noun,
  checked,
  onChange,
  disabled,
  kind,
}: {
  exposure: SourceExposure | null;
  readerCount: number | null;
  noun: string;
  checked: boolean;
  onChange: (v: boolean) => void;
  disabled?: boolean;
  kind?: string;
}) {
  const readers = readerCount ?? 0;
  return (
    <div className="space-y-2">
      <p>
        Every reader of this {noun} reads every copy, though the provider could restrict items per person:{" "}
        {readers === 1 ? "1 reader" : `${readers.toLocaleString("en-US")} readers`} now.
      </p>
      <ExposedRoots exposure={exposure} kind={kind} />
      {exposure && !exposure.complete && <p>The check stopped before it read everything the source exposes.</p>}
      <Checkbox
        label={`I acknowledge that every reader of this ${noun} reads these copies`}
        checked={checked}
        onCheckedChange={(v) => onChange(v === true)}
        disabled={disabled}
      />
    </div>
  );
}

/** The roots `exposure` names: a page store's in a table with their page counts, a mail
 *  source's mailboxes with their members and threads, any other's as a list. */
function ExposedRoots({ exposure, kind }: { exposure: SourceExposure | null; kind?: string }) {
  const { shown, more } = shownRoots(exposure);
  if (kind === "notion" && exposure) return <ExposureRoots exposure={exposure} />;
  if (exposure && namesMailboxes(exposure)) return <MailboxRoots exposure={exposure} />;
  if (shown.length === 0) return null;
  return (
    <ul className="list-disc pl-5">
      {shown.map((r) => (
        <li key={r.id}>
          {r.title || r.id}
          {typeof r.items === "number" ? ` · ${r.items.toLocaleString("en-US")} items` : ""}
        </li>
      ))}
      {more > 0 && <li>and {more.toLocaleString("en-US")} more</li>}
    </ul>
  );
}
