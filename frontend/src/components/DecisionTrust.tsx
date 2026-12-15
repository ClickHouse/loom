import { useId } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import type { DecisionOrigin, DecisionQuote } from "../api";
import { goToText } from "../lib/discussion";
import { ORIGIN_WORDS } from "../lib/decisionWords";
import { parseChTime } from "../lib/chTime";
import { listTimeTitle, utcDate } from "../lib/format";
import { Alert, TipTarget } from "./ui";

// Where a decision came from, who said its outcome and when, and the link to the words.
// Every offset printed here is the server's `offset_text` except the "then go to" hint
// beside a recording link, which `goToText` formats from `offset_start_ms`.

/** Where the decision came from, as a badge beside its type. */
export function OriginBadge({ origin }: { origin: DecisionOrigin }) {
  return <Badge size="sm" state="neutral" text={ORIGIN_WORDS[origin].badge} />;
}

/** "Said by Ben · 12:34 into the recording · Nov 3, 2026, 14:12 UTC" for a quote located in
 *  a turn; "Said between 10:00 and 15:00 into the recording" for a meeting quote known by its
 *  section only; no line when neither is served. Then the quote's link. */
export function SaidBy({ quote, origin }: { quote: DecisionQuote; origin: DecisionOrigin }) {
  const line = saidLine(quote, origin);
  return (
    <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-text-muted">
      {line && <span>{line}</span>}
      <QuoteLink quote={quote} />
    </div>
  );
}

function saidLine(quote: DecisionQuote, origin: DecisionOrigin): string {
  if (quote.turn_id !== null) {
    const parts = [quote.speaker ? `Said by ${quote.speaker}` : "Said"];
    if (origin === "meeting" && quote.offset_text) parts.push(quote.offset_text);
    const at = listTimeTitle(quote.said_at);
    if (at) parts.push(at);
    return parts.length > 1 || quote.speaker ? parts.join(" · ") : "";
  }
  const [from, to] = quote.section_window.split("–");
  return origin === "meeting" && from && to ? `Said between ${from} and ${to} into the recording` : "";
}

// The button's words for what the quote's link opens, as the server names it.
const LINK_LABELS: Record<DecisionQuote["link_kind"], string> = {
  recording: "Open recording",
  transcript: "Open transcript in Drive",
  chat: "Open in Slack",
  "": "",
};

/** The button that opens the quote's words: the recording, the transcript or the Slack
 *  message. A recording opens at its start, so no label promises a position; beside
 *  "Open recording" the muted text says where to go in it. */
export function QuoteLink({ quote }: { quote: DecisionQuote }) {
  const id = useId();
  const label = quote.link ? LINK_LABELS[quote.link_kind] : "";
  if (!label) return null;
  // Only a recording plays on the offset's timeline; a transcript or a message has none.
  const goTo =
    quote.link_kind === "recording"
      ? goToText(quote.offset_start_ms, quote.time_precision, quote.recording_file, quote.recording_files)
      : "";
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <Button
        type="secondary"
        htmlType="button"
        aria-describedby={goTo ? id : undefined}
        onClick={() => window.open(quote.link, "_blank", "noopener,noreferrer")}
      >
        {label}
      </Button>
      {goTo && (
        <span id={id} className="text-text-muted">
          {goTo}
        </span>
      )}
    </span>
  );
}

/** "Said Nov 3, 2026" for a meeting or chat decision, dated by when its outcome was said;
 *  "Decided Nov 3, 2026" for any other, and for an answer that names no origin. The day is
 *  UTC's, and the UTC time is in the tooltip. Nothing for a time that does not parse. */
export function DecisionDate({ madeAt, origin = "recorded" }: { madeAt: string; origin?: DecisionOrigin }) {
  const d = parseChTime(madeAt);
  if (!d) return null;
  return (
    <TipTarget tip={listTimeTitle(madeAt)} className="tabular whitespace-nowrap rounded">
      <time dateTime={d.toISOString()}>
        {ORIGIN_WORDS[origin].dated} {utcDate(madeAt)}
      </time>
    </TipTarget>
  );
}

/** Above the value of a decision whose source document was removed while a person kept it. */
export function SourceGoneBanner() {
  return (
    <Alert
      role="status"
      state="warning"
      size="small"
      text="Source gone: the document this decision was mined from was removed. A person stood behind the decision, so it stays."
    />
  );
}
