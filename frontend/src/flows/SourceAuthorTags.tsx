import { Select } from "@clickhouse/click-ui/Select";
import { AUTHOR_TAGS_HELP, AUTHOR_TAGS_LABEL, type AuthorTagsChoice, authorTagsChoices } from "../lib/knowledgeSources";

/** Whether a shared source's documents are to be tagged `author:<name>`; the kind's default
 *  sends nothing. */
export function SourceAuthorTags({
  value,
  onChange,
  stored = "default",
  id,
  defaultLabel,
}: {
  value: AuthorTagsChoice;
  onChange: (value: AuthorTagsChoice) => void;
  /** The value the source holds: one it holds is never sent back to the kind's default. */
  stored?: AuthorTagsChoice;
  id: string;
  /** The kind default's label, for a kind whose default is not off. */
  defaultLabel?: string;
}) {
  const choices = authorTagsChoices(stored).map((c) =>
    c.value === "default" && defaultLabel ? { ...c, label: defaultLabel } : c,
  );
  return (
    <div>
      <Select
        label={AUTHOR_TAGS_LABEL}
        value={value}
        onSelect={(v) => onChange(v as AuthorTagsChoice)}
        options={choices}
        aria-describedby={`${id}-help`}
      />
      <p id={`${id}-help`} className="mt-1 text-xs text-text-muted">
        {AUTHOR_TAGS_HELP}
      </p>
    </div>
  );
}
