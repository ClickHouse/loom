// What the Contract section and its Revision panel share: the words table and a
// qualification wait with its controls.
import { Button } from "@clickhouse/click-ui/Button";
import type { WordView } from "../../api/catalog";
import { Word } from "../../components/CardClocks";
import { Summary } from "../../components/ui";
import { WORD_LABELS } from "../../lib/catalogCard";
import { wordLine, wordTitle } from "../../lib/sourceContract";

export const SLOW = "Still running. The request stays recorded; this section shows the report when it lands.";

/** A wait for a qualification report: of the source's own spec (`digest` "") or of the
 *  revision of that digest. `asking` until the request is recorded, `waiting` while the
 *  section reads the source every QUALIFY_POLL_MS, `slow` after QUALIFY_WAIT_MS without a
 *  report, `done` once it landed. */
export interface Wait {
  digest: string;
  phase: "asking" | "waiting" | "slow" | "done";
}

/** A request the server refused or served without a field, shown under its button. */
export interface Refusal {
  digest: string;
  words: string;
  notApplied: boolean;
}

/** The capability words in the card's order, then any word this build has no label for,
 *  under its id, split into the words the source claims and the rest. */
export function wordRows(words: Record<string, WordView>) {
  const known = Object.keys(WORD_LABELS).filter((word) => Object.hasOwn(words, word));
  const later = Object.keys(words).filter((word) => !Object.hasOwn(WORD_LABELS, word));
  const rows = [...known, ...later].map((word) => ({
    word,
    label: Object.hasOwn(WORD_LABELS, word) ? WORD_LABELS[word] : word,
    view: words[word],
  }));
  return {
    claimed: rows.filter((row) => row.view.declared || row.view.proven),
    unclaimed: rows.filter((row) => !row.view.declared && !row.view.proven),
  };
}

/** The words a source claims, each with its state as the card prints it, and the words it
 *  does not claim behind a disclosure. */
export function WordsTable({ caption, words }: { caption: string; words: Record<string, WordView> }) {
  const { claimed, unclaimed } = wordRows(words);
  return (
    <div className="space-y-1">
      {claimed.length > 0 ? (
        <table className="w-full text-left text-xs">
          <caption className="sr-only">{caption}</caption>
          <thead>
            <tr className="text-text-muted">
              <th scope="col" className="py-0.5 pr-3 font-normal">
                Word
              </th>
              <th scope="col" className="py-0.5 font-normal">
                State
              </th>
            </tr>
          </thead>
          <tbody>
            {claimed.map((row) => (
              <tr key={row.word}>
                <th scope="row" className="py-0.5 pr-3 font-normal">
                  {row.label}
                </th>
                <td className="py-0.5 break-words">
                  <Word worded={{ word: wordLine(row.word, row.view), title: wordTitle(row.word, row.view) }} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className="m-0 text-xs text-text-muted">No capability word is claimed.</p>
      )}
      {unclaimed.length > 0 && (
        <details className="text-xs">
          <Summary className="text-text-muted hover:text-text">Not claimed ({unclaimed.length})</Summary>
          <p className="m-0 mt-1">{unclaimed.map((row) => row.label).join(", ")}</p>
        </details>
      )}
    </div>
  );
}

/** A Qualify button with its wait: the checking line while it runs, the slow line with
 *  Read the report again, and a refusal under it. Without `button`, the wait alone: of a
 *  revision requested from Worker profiles that the details do not show yet. */
export function WaitControls({
  button,
  checking,
  wait,
  busy,
  refusal,
  onReadAgain,
}: {
  button?: { label: string; onPress: () => void };
  checking: string;
  wait: Wait | null;
  /** Any wait of the section runs: no request is sent beside it. */
  busy: boolean;
  refusal: Refusal | null;
  onReadAgain: () => void;
}) {
  const running = wait?.phase === "asking" || wait?.phase === "waiting";
  return (
    <div className="space-y-1">
      <div className="flex flex-wrap items-center gap-2">
        {button && (
          <Button type="secondary" htmlType="button" disabled={busy} onClick={button.onPress}>
            {button.label}
          </Button>
        )}
        {running && (
          <span role="status" className="text-text-muted">
            {checking}
          </span>
        )}
      </div>
      {wait?.phase === "slow" && (
        <div className="flex flex-wrap items-center gap-2">
          <p className="m-0 text-text-muted">{SLOW}</p>
          <Button type="empty" htmlType="button" onClick={onReadAgain}>
            Read the report again
          </Button>
        </div>
      )}
      {refusal && <p className={`m-0 ${refusal.notApplied ? "text-warn" : "text-danger"}`}>{refusal.words}</p>}
    </div>
  );
}
