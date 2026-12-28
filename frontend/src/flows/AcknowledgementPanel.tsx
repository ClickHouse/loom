import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { ExposureRoots } from "../components/ExposureRoots";
import type { SourceExposure } from "../lib/knowledgeSources";

// The roots the panel names; the rest are counted.
const ACK_ROOTS_SHOWN = 10;

/** The acknowledgement a collection-wide source whose upstream could restrict its items
 *  takes, as Add a source and an assignment's review show it: what it exposes, who reads
 *  it, and the box. A page store source (`kind` notion) shows its roots with their page
 *  counts in a table. */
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
  const roots = exposure?.roots ?? [];
  const more = (exposure?.more_roots ?? 0) + Math.max(0, roots.length - ACK_ROOTS_SHOWN);
  const readers = readerCount ?? 0;
  return (
    <div className="space-y-2">
      <p>
        Every reader of this {noun} reads every copy, though the provider could restrict items per person:{" "}
        {readers === 1 ? "1 reader" : `${readers.toLocaleString("en-US")} readers`} now.
      </p>
      {kind === "notion" && exposure ? (
        <ExposureRoots exposure={exposure} />
      ) : (
        roots.length > 0 && (
          <ul className="list-disc pl-5">
            {roots.slice(0, ACK_ROOTS_SHOWN).map((r) => (
              <li key={r.id}>
                {r.title || r.id}
                {typeof r.items === "number" ? ` · ${r.items.toLocaleString("en-US")} items` : ""}
              </li>
            ))}
            {more > 0 && <li>and {more.toLocaleString("en-US")} more</li>}
          </ul>
        )
      )}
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
