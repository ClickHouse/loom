import { useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Icon } from "@clickhouse/click-ui/Icon";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { checkQuote, QUOTE_MAX, QUOTE_MIN, type Identity, type QuoteAnswer } from "../api";
import { Alert } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { fieldError } from "../components/ui/fieldError";
import { errorLine } from "../lib/errorWords";
import { fmtInt } from "../lib/format";

interface Props {
  place: Pick<Identity, "org" | "namespace">;
  sourceUri: string;
  /** The revision of the text the dialog shows: a quote is checked against that text. */
  revision: number;
  /** The document's text as the dialog holds it, in which a found quote is located. */
  text: string;
}

// Why nothing was compared, by the reason the server gives.
const NOT_CHECKED: Record<string, string> = {
  superseded: "The document changed after it was opened here. Close it and open it again to check its current text.",
  missing: "The document is no longer in this library.",
  unreadable: "You can no longer read this document.",
  revision_not_recorded:
    "This document has no revision number yet, so there is no text to check a quote against. It gets one the next time it is saved.",
  quote_too_short: `The quote is shorter than ${QUOTE_MIN} characters once its spacing is evened out.`,
  too_large: "This document's text is longer than a check reads.",
  over_budget: "This document is past what one check reads.",
};

/** What is wrong with the quote as typed, or null: the bounds the server holds it to. */
function problemWith(quote: string): string | null {
  const words = quote.split(/\s+/).filter(Boolean).join(" ");
  if (words.length < QUOTE_MIN) return `Enter at least ${QUOTE_MIN} characters.`;
  if (quote.length > QUOTE_MAX) return `Enter at most ${fmtInt(QUOTE_MAX)} characters.`;
  return null;
}

const WORD = "[\\p{L}\\p{N}_]";

/**
 * The line of `text`, from 1, on which the quote's words stand as written, on whole words and
 * with any spacing between them; 0 when this plain search finds no such place. Only for
 * showing where a found quote is: the verdict is the server's, which also folds compatibility
 * characters and reads text written without spaces, so a found quote can have no line here.
 */
export function lineOf(text: string, quote: string): number {
  const words = quote.split(/\s+/).filter(Boolean);
  if (!words.length) return 0;
  const body = words.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("\\s+");
  const before = new RegExp(`^${WORD}`, "u").test(words[0]) ? `(?<!${WORD})` : "";
  const after = new RegExp(`${WORD}$`, "u").test(words[words.length - 1]) ? `(?!${WORD})` : "";
  const at = new RegExp(before + body + after, "u").exec(text);
  return at ? text.slice(0, at.index).split("\n").length : 0;
}

function Verdict({ answer, line, lines }: { answer: QuoteAnswer; line: number; lines: number }) {
  if (answer.verdict === "found")
    return (
      <>
        <Badge text="Found" state="success" size="sm" />
        <p className="m-0">
          These words are in this document's text
          {line > 0 && `, starting on line ${fmtInt(line)} of ${fmtInt(lines)} of the extracted text`}. The check
          compares words: it does not say whether they support a claim.
        </p>
      </>
    );
  if (answer.verdict === "not_in_cited_revision")
    return (
      <>
        <Badge text="Not found" state="danger" size="sm" />
        <p className="m-0">
          These words are not in this document's text. The match is exact and on whole words, so a retyped or reworded
          quote, or one cut inside a word, is not found.
        </p>
      </>
    );
  return (
    <>
      <Badge text="Not checked" state="neutral" size="sm" />
      <p className="m-0">
        {NOT_CHECKED[answer.reason] ?? (
          <>
            Nothing was compared (<span className="font-mono">{answer.reason || "no reason given"}</span>).
          </>
        )}
      </p>
    </>
  );
}

/**
 * "Check a quote" in the Library's document preview: whether words a person pastes are in
 * the document's stored text, as an agent's citation of it is checked. A disclosure, closed
 * until asked for, under the extracted text.
 */
export function CheckQuote({ place, sourceUri, revision, text }: Props) {
  const [open, setOpen] = useState(false);
  const [quote, setQuote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // The answer, with the line of the text on which the words it was asked about stand.
  const [checked, setChecked] = useState<{ answer: QuoteAnswer; line: number } | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  // The check in flight: aborted when the dialog closes, so its answer is never drawn.
  const inFlight = useRef<AbortController | null>(null);
  useEffect(() => () => inFlight.current?.abort(), []);

  const onCheck = async () => {
    const wrong = problemWith(quote);
    setProblem(wrong);
    if (wrong) return;
    const ac = new AbortController();
    inFlight.current = ac;
    setBusy(true);
    setChecked(null);
    setFailure(null);
    try {
      const answer = await checkQuote(place, sourceUri, revision, quote, ac.signal);
      if (!ac.signal.aborted) setChecked({ answer, line: answer.verdict === "found" ? lineOf(text, quote) : 0 });
    } catch (e) {
      if (!ac.signal.aborted) setFailure(`Couldn't check the quote: ${errorLine(e, { read: true })}`);
    } finally {
      if (!ac.signal.aborted) setBusy(false);
    }
  };

  return (
    <div className="border-t border-border">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center justify-between px-1 py-2.5 text-xs text-text-muted hover:text-text hover:bg-surface-2 transition-colors"
      >
        <span>Check a quote</span>
        <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" />
      </button>
      {open && (
        <div className="px-1 pb-4">
          <TextAreaField
            id="check-quote-text"
            label="Quote"
            value={quote}
            onChange={(v) => {
              setQuote(v);
              // A verdict is about the words it was given: changed words show none.
              setProblem(null);
              setChecked(null);
              setFailure(null);
            }}
            rows={3}
            placeholder="Paste the words to look for in this document."
            {...fieldError("check-quote-error", problem)}
            // The hint stays tied to the field beside an error.
            aria-describedby={problem ? "check-quote-error check-quote-hint" : "check-quote-hint"}
          />
          <p id="check-quote-hint" className="mt-1 mb-3 text-xs text-text-muted">
            At least {QUOTE_MIN} characters, written as they are in the document. Spacing and line breaks may differ.
          </p>
          <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void onCheck()}>
            Check quote
          </BusyButton>
          {/* Always mounted, so a verdict that arrives is announced. */}
          <div role="status" className="mt-3 flex items-start gap-2 text-xs text-text empty:hidden">
            {checked && <Verdict answer={checked.answer} line={checked.line} lines={text.split("\n").length} />}
          </div>
          {failure && <Alert role="alert" className="mt-3" state="danger" size="small" text={failure} />}
        </div>
      )}
    </div>
  );
}
