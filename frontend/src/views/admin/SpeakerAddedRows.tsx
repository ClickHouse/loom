import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { CHANGED_LABELS, type FormKind, type SpeakerAddedRow, type SpeakerPreview } from "../../api/speakerErasure";
import { type AddedRowsPage, parseAddedFile, searchCommands } from "../../lib/addedRows";
import { errorLine } from "../../lib/errorWords";
import { toast } from "../../components/Toast";
import { Alert } from "../../components/ui";

/** Rows the added list shows at first, and each "Show more" adds. */
const ROWS_SHOWN = 50;

export const COPIED = "Search commands copied";

/** Beside a document covered by the preview's selection, which goes or stays with it. */
export const COVERED_LINE = "To leave it out, leave the document out of the preview's selection.";

/** How a line of a repository's kept head writes the person, as the CLI words it. */
export const FORM_WORDS: Record<FormKind, string> = {
  identifier: "identifier",
  display_name: "display name",
  name: "name",
};

/** A row's NS/KEY: how a leave-out names it. */
export function addedToken(r: { namespace: string; key: string }): string {
  return `${r.namespace}/${r.key}`;
}

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString()} ${n === 1 ? one : many}`;
}

/** The rows a person preview cannot find, which its requester adds from the identifier
 *  search: the search's commands to copy, the upload of the file it wrote, and the rows
 *  added, each with what an erasure does with it, the lines that name the person now and a
 *  choice to leave it. `onAdd` sends the file's pages and `onMore` reads the next page of
 *  the list; a refusal of either is shown here with its request id. */
export function AddedRows({
  answer,
  leftOut,
  onLeaveOut,
  onAdd,
  onMore,
  busy,
}: {
  answer: SpeakerPreview;
  leftOut: string[];
  onLeaveOut: (token: string) => void;
  onAdd: (pages: AddedRowsPage[]) => Promise<void>;
  onMore: () => Promise<void>;
  busy: boolean;
}) {
  const [script, setScript] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [shown, setShown] = useState(ROWS_SHOWN);
  const file = useRef<HTMLInputElement | null>(null);
  const scriptArea = useRef<HTMLTextAreaElement | null>(null);
  useEffect(() => {
    if (script !== null) scriptArea.current?.select();
  }, [script]);
  const forms = answer.search_forms ?? [];
  const rows = answer.added_rows ?? [];
  const total = answer.added_rows_total ?? rows.length;
  const unrecorded = answer.added_unrecorded ?? [];
  // A server a release behind answers none of the added fields: nothing to offer.
  if (forms.length === 0 && answer.not_searched_line === undefined) return null;

  const copy = () => {
    const text = searchCommands(forms);
    const written = navigator.clipboard?.writeText(text);
    // Where the clipboard is refused, the script is shown selected to copy by hand.
    if (!written) setScript(text);
    else
      void written.then(
        () => toast(COPIED, "ok"),
        () => setScript(text),
      );
  };

  const add = async (picked: File) => {
    setProblem(null);
    let pages: AddedRowsPage[];
    try {
      pages = parseAddedFile(await picked.text());
    } catch (e) {
      setProblem(e instanceof Error ? e.message : String(e));
      return;
    }
    try {
      await onAdd(pages);
    } catch (e) {
      setProblem(errorLine(e, { read: true }));
    }
  };

  const more = async () => {
    setProblem(null);
    try {
      await onMore();
      setShown((n) => n + ROWS_SHOWN);
    } catch (e) {
      setProblem(errorLine(e, { read: true }));
    }
  };

  return (
    <section className="space-y-2 text-sm" aria-label="Rows found by search">
      <p>
        The preview finds the person's words by their identifiers in the sources it reads. Run the identifier search for
        documents and memories elsewhere that name them, then add the file it writes.
      </p>
      <div className="flex flex-wrap gap-2">
        <Button type="secondary" htmlType="button" iconLeft="copy" disabled={forms.length === 0} onClick={copy}>
          Copy search commands
        </Button>
        <Button
          type="secondary"
          htmlType="button"
          iconLeft="upload"
          disabled={busy}
          onClick={() => file.current?.click()}
        >
          Add rows found by search
        </Button>
        <input
          ref={file}
          type="file"
          className="hidden"
          aria-label="Search file"
          onChange={(e) => {
            const picked = e.target.files?.[0];
            e.target.value = "";
            if (picked) void add(picked);
          }}
        />
      </div>
      {script !== null && (
        <TextAreaField
          ref={scriptArea}
          label="Search commands"
          value={script}
          readOnly
          rows={8}
          className="font-mono"
          onChange={() => {}}
        />
      )}
      {problem && <Alert role="alert" state="danger" text={problem} />}
      {/* A page of rows this caller is not shown lists none and still names the next. */}
      {(rows.length > 0 || answer.added_next) && (
        <>
          <p className="font-medium">{plural(total, "row added from the search", "rows added from the search")}</p>
          <ul className="space-y-2">
            {rows.slice(0, shown).map((r) => (
              <AddedRowItem
                key={addedToken(r)}
                row={r}
                answer={answer}
                left={leftOut.includes(addedToken(r))}
                busy={busy}
                onLeaveOut={() => onLeaveOut(addedToken(r))}
              />
            ))}
          </ul>
          {(rows.length > shown || answer.added_next) && (
            <Button
              type="secondary"
              htmlType="button"
              disabled={busy}
              onClick={() => (rows.length > shown ? setShown((n) => n + ROWS_SHOWN) : void more())}
            >
              Show more
            </Button>
          )}
        </>
      )}
      {unrecorded.length > 0 && (
        <>
          <p className="font-medium">{plural(unrecorded.length, "key not added", "keys not added")}</p>
          <ul className="list-disc pl-5">
            {unrecorded.map((u) => (
              <li key={`${u.namespace}/${u.key}`}>
                <span className="font-mono">{u.namespace ? addedToken(u) : u.key}</span>: {u.words}
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

function AddedRowItem({
  row,
  answer,
  left,
  busy,
  onLeaveOut,
}: {
  row: SpeakerAddedRow;
  answer: SpeakerPreview;
  left: boolean;
  busy: boolean;
  onLeaveOut: () => void;
}) {
  const token = addedToken(row);
  return (
    <li className="space-y-1">
      {/* A row the erasure does not change offers no leave-out, which would change nothing. */}
      {CHANGED_LABELS.has(row.label) ? (
        <Checkbox label={`Leave ${token}: ${row.words}`} checked={left} disabled={busy} onCheckedChange={onLeaveOut} />
      ) : (
        <p>
          {token}: {row.words}
        </p>
      )}
      <div className="ml-6 space-y-0.5 text-xs">
        {row.label === "covered_by_selection" && row.kind === "document" && <p>{COVERED_LINE}</p>}
        {row.held && <p>On legal hold: erased when the hold is released.</p>}
        {row.value_withheld && <p>A high-sensitivity memory: matched by its key, its value not shown.</p>}
        {row.lines.map((l) => (
          <p key={l.line} className="font-mono">
            {/* A repository's kept head names what to edit in the file. */}
            line {l.line}
            {row.label === "head_kept" ? ` (${FORM_WORDS[l.kind]})` : ""}: {l.text}
          </p>
        ))}
        {row.gone_line && <p>{row.gone_line}</p>}
        {row.not_searched && answer.not_searched_line && <p className="text-text-muted">{answer.not_searched_line}</p>}
        {row.label === "head_kept" && answer.follow_up_line && (
          <p className="text-text-muted">{answer.follow_up_line}</p>
        )}
      </div>
    </li>
  );
}
