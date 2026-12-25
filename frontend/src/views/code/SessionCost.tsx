/**
 * SessionCost — what a session cost: one line that leads with what it leaves out, and under
 * Cost details the same cost by line, in dollars and tokens. Its place is held from the first
 * paint, so the steps under it do not move when the receipt lands.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { CostLine, SessionCost as Cost, SessionReceipt } from "../../api/session";
import { focusInMain } from "../../components/ui/ListState";
import { compactTokens, costLine, displayCents, dollars, partialText } from "../../lib/sessionWords";

/** What could not be read, and Try again. */
export function ReadFailed({ text, onRetry }: { text: string; onRetry: () => void }) {
  return (
    <div className="flex flex-wrap items-center gap-x-2 text-xs text-text-muted">
      <p role="status">{text}</p>
      <Button
        type="empty"
        htmlType="button"
        onClick={() => {
          // Try again leaves with this line: focus goes to the page's heading, as ListState's Retry does.
          focusInMain(null);
          onRetry();
        }}
      >
        Try again
      </Button>
    </div>
  );
}

/** Without a cost to show, it is being read (`reading`) or could not be. A session the caller
 *  sees nothing of has none. */
export function SessionCost({
  receipt,
  client,
  reading,
  onRetry,
}: {
  receipt: SessionReceipt | null;
  /** The session's client as either read names it; "" when neither does. */
  client: string;
  reading: boolean;
  onRetry: () => void;
}) {
  const [open, setOpen] = useState(false);
  if (receipt?.empty_reason) return null;
  if (receipt?.cost)
    return (
      <div className="space-y-2">
        <div className="flex flex-wrap items-center gap-x-2 text-sm">
          <p className="tabular">{costLine(receipt.cost, client)}</p>
          <Button
            type="empty"
            htmlType="button"
            aria-expanded={open}
            aria-controls="session-cost"
            onClick={() => setOpen(!open)}
          >
            Cost details
          </Button>
        </div>
        <div id="session-cost" hidden={!open}>
          {open && <CostTable cost={receipt.cost} />}
        </div>
      </div>
    );
  return reading ? (
    // As tall as the button of the line that takes its place.
    <p className="flex min-h-8 items-center text-sm text-text-muted pointer-coarse:min-h-11">Reading the cost…</p>
  ) : (
    <ReadFailed text="Couldn't read what this session cost." onRetry={onRetry} />
  );
}

function CostTable({ cost }: { cost: Cost }) {
  const lines: Array<[string, CostLine]> = [
    ["Loom requests", cost.loom_requests],
    ["Loom background", cost.loom_background],
  ];
  if (cost.agent_model) lines.unshift(["Agent model", cost.agent_model]);
  const [cents, total] = displayCents(lines.map(([, line]) => line.usd));
  if (cost.total) {
    lines.push(["Total", cost.total]);
    cents.push(total);
  }
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto rounded-lg border border-border">
        <table className="native-table text-sm tabular max-sm:[&_:is(th,td)]:px-2">
          <caption className="sr-only">What the session cost, in dollars and tokens</caption>
          <thead>
            <tr>
              <th scope="col">Part</th>
              <th scope="col">USD</th>
              <th scope="col">Input</th>
              <th scope="col">Output</th>
              <th scope="col">Embedding</th>
            </tr>
          </thead>
          <tbody>
            {!cost.agent_model && (
              <tr>
                <th scope="row">Agent model</th>
                <td colSpan={4}>not reported</td>
              </tr>
            )}
            {lines.map(([name, line], i) => (
              <tr key={name}>
                <th scope="row">
                  {name}
                  {/* The total holds the estimated line, which says so itself. */}
                  {line.estimated && line !== cost.total && (
                    <span className="font-normal text-text-muted"> estimate</span>
                  )}
                </th>
                <td>{dollars(cents[i], line.usd)}</td>
                <td>{compactTokens(line.input_tokens)}</td>
                <td>{compactTokens(line.output_tokens)}</td>
                <td>{compactTokens(line.embedding_tokens)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {cost.partial.length > 0 && <p className="text-xs text-text-muted">{`Partial: ${partialText(cost.partial)}.`}</p>}
      <p className="text-xs text-text-muted">{cost.shared_work_note}</p>
    </div>
  );
}
