import { Select } from "@clickhouse/click-ui/Select";
import {
  AUTHOR_TAGS_LABEL,
  type AuthorTagsChoice,
  authorTagsChoices,
  authorTagsDefault,
} from "../lib/knowledgeSources";

/** Whether a shared source's documents are to be tagged `author:<name>`; the kind's default
 *  sends nothing. */
export function SourceAuthorTags({
  value,
  onChange,
  stored = "default",
  id,
  kind,
}: {
  value: AuthorTagsChoice;
  onChange: (value: AuthorTagsChoice) => void;
  /** The value the source holds: one it holds is never sent back to the kind's default. */
  stored?: AuthorTagsChoice;
  id: string;
  /** The source's kind, whose default the choice and its help name. */
  kind: string;
}) {
  return (
    <div>
      <Select
        label={AUTHOR_TAGS_LABEL}
        value={value}
        onSelect={(v) => onChange(v as AuthorTagsChoice)}
        options={authorTagsChoices(kind, stored)}
        aria-describedby={`${id}-help`}
      />
      <p id={`${id}-help`} className="mt-1 text-xs text-text-muted">
        {authorTagsDefault(kind).help}
      </p>
    </div>
  );
}
