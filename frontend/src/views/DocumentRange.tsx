/**
 * How much of a long document the Library's preview holds: the characters read of the
 * whole text, then "Complete" once the pages read cover it, or "Read more", which reads the
 * next page through the answer's `cut.next`, its arguments posted as given. A document that
 * changed between two pages stops the chain, and so does a page that does not start where
 * the text read ends. An answer with no `range` (an older server) shows no line.
 */
import { useEffect, useState } from "react";
import { type Identity, type KnowledgeDocument, readNextPage, type TextRange } from "../api";
import { BusyButton } from "../components/ui/BusyButton";
import { errorLine } from "../lib/errorWords";
import { fmtInt } from "../lib/format";

// The `reply_chars` of a preview's read of now.
export const DOC_PAGE_CHARS = 100_000; // not a setting: characters one preview page asks for

const CHANGED = "The document changed while you read it; reopen it to read the current version.";
const NOT_NEXT = "The next page did not follow this one; reopen the document to read the rest.";

/** A read served by range: the only kind the status line shows and Read more extends. */
export type RangedDocument = KnowledgeDocument & { range: TextRange };

const ranged = (doc: KnowledgeDocument): doc is RangedDocument => doc.range != null;

/** `doc` followed by `page`, the next page of the same text: the page's text after the
 *  text, its hidden passages moved by the code points the served range holds before it
 *  (a page's offsets count from its own start), and the page's end, completeness and cut.
 *  A page of a text that changed since the first (`set_changed`) adds no text: it only
 *  stops the chain. So does a page that does not start where `doc` ends: a replica of an
 *  older build ignores the page's arguments and answers the whole text again, with no
 *  range. */
export function joinPage(doc: RangedDocument, page: KnowledgeDocument): KnowledgeDocument {
  const stopped = { ...doc, complete: false, truncated: false, cut: null };
  if (page.set_changed) return { ...stopped, set_changed: true };
  if (page.range?.char_start !== doc.range.char_end) return stopped;
  const shift = doc.range.char_end - doc.range.char_start;
  const moved = (page.hidden_passages ?? []).map((p) => ({ ...p, start: p.start + shift, end: p.end + shift }));
  return {
    ...doc,
    content: (doc.content ?? "") + (page.content ?? ""),
    ...(doc.hidden_passages || moved.length ? { hidden_passages: [...(doc.hidden_passages ?? []), ...moved] } : {}),
    ...(doc.bidi_controls || page.bidi_controls
      ? { bidi_controls: (doc.bidi_controls ?? 0) + (page.bidi_controls ?? 0) }
      : {}),
    range: { ...doc.range, char_end: page.range.char_end, line_end: page.range.line_end },
    complete: page.complete,
    evidence: page.evidence,
    truncated: page.truncated,
    cut: page.cut ?? null,
    set_changed: page.set_changed,
  };
}

/** The status line under the preview's header, for a read served by range. `onPage` hears
 *  each next page read with the read it follows; the view joins the two (`joinPage`) while
 *  it still shows that read. */
export function DocumentRange({
  doc,
  place,
  onPage,
}: {
  doc: KnowledgeDocument;
  /** The place the document is read in. */
  place: Pick<Identity, "org" | "namespace">;
  onPage: (shown: RangedDocument, page: KnowledgeDocument) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const next = doc.cut?.next ?? null;
  // Another page shown, or another document, holds no failure of the read before.
  useEffect(() => setError(null), [doc]);
  const total = doc.body_total;
  if (!ranged(doc) || total == null || total <= 0) return null;
  const { range } = doc;
  const readMore = async () => {
    if (!next) return;
    // A failure stays on screen, with its Retry, until a page lands.
    setBusy(true);
    try {
      onPage(doc, await readNextPage(place, next));
    } catch (e) {
      setError(errorLine(e, { read: true }));
    } finally {
      setBusy(false);
    }
  };
  const read = `Characters ${fmtInt(range.char_start + 1)}–${fmtInt(range.char_end)} of ${fmtInt(total)}`;
  // A read short of the end with no next page is one a page did not follow (`joinPage`).
  const said = doc.set_changed ? CHANGED : doc.complete ? "Complete" : next ? null : NOT_NEXT;
  return (
    <div className="mb-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-text-muted">
      {/* Each new range is said once it lands. */}
      <p aria-live="polite">{said ? `${read}. ${said}` : read}</p>
      {!said && !error && (
        <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void readMore()}>
          Read more
        </BusyButton>
      )}
      {error && (
        <>
          <p role="alert" className="text-danger">
            {error}
          </p>
          <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void readMore()}>
            Retry
          </BusyButton>
        </>
      )}
    </div>
  );
}
