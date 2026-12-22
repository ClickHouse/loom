/**
 * How much of a long document the Library's preview holds: the characters read of the
 * whole text, then "Complete" once the pages read cover it, or "Read more", which reads the
 * next page through the answer's `cut.next`, its arguments posted as given. A document that
 * changed between two pages stops the chain. An answer with no `range` (an older server)
 * shows no line.
 */
import { useEffect, useState } from "react";
import { type Identity, type KnowledgeDocument, readNextPage, type TextRange } from "../api";
import { BusyButton } from "../components/ui/BusyButton";
import { errorLine } from "../lib/errorWords";
import { fmtInt } from "../lib/format";

// The `reply_chars` of a preview's read of now.
export const DOC_PAGE_CHARS = 100_000; // not a setting: characters one preview page asks for

const CHANGED = "The document changed while you read it; reopen it to read the current version.";

/** A read served by range: the only kind the status line shows and Read more extends. */
export type RangedDocument = KnowledgeDocument & { range: TextRange };

const ranged = (doc: KnowledgeDocument): doc is RangedDocument => doc.range != null;

/** `doc` followed by `page`, the next page of the same text: the page's text after the
 *  text, its hidden passages moved by the code points the served range holds before it
 *  (a page's offsets count from its own start), and the page's end, completeness and cut.
 *  A page of a text that changed since the first (`set_changed`) adds no text: it only
 *  stops the chain. */
export function joinPage(doc: RangedDocument, page: KnowledgeDocument): KnowledgeDocument {
  if (page.set_changed) return { ...doc, set_changed: true, complete: false, truncated: false, cut: null };
  const shift = doc.range.char_end - doc.range.char_start;
  const moved = (page.hidden_passages ?? []).map((p) => ({ ...p, start: p.start + shift, end: p.end + shift }));
  return {
    ...doc,
    content: (doc.content ?? "") + (page.content ?? ""),
    ...(doc.hidden_passages || moved.length ? { hidden_passages: [...(doc.hidden_passages ?? []), ...moved] } : {}),
    ...(doc.bidi_controls || page.bidi_controls
      ? { bidi_controls: (doc.bidi_controls ?? 0) + (page.bidi_controls ?? 0) }
      : {}),
    range: page.range ? { ...doc.range, char_end: page.range.char_end, line_end: page.range.line_end } : doc.range,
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
  return (
    <div className="mb-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-text-muted">
      {/* Each new range is said once it lands. */}
      <p aria-live="polite">{doc.set_changed ? `${read}. ${CHANGED}` : doc.complete ? `${read}. Complete` : read}</p>
      {!doc.set_changed && !doc.complete && next && !error && (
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
