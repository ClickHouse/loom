import { errorRequestId } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";

/** A failed read in words after `lead`, with its request id in mono when the words do not
 *  say it. The Edit card dialog and the repository documents form show a card's failed
 *  read this way. */
export function ReadFailure({ lead, error }: { lead: string; error: unknown }) {
  const words = humanizeError(error, { read: true });
  const id = errorRequestId(error);
  return (
    <div role="alert" className="text-sm">
      <p className="text-danger">{`${lead} ${words}`}</p>
      {id && !words.includes(id) && <p className="font-mono text-xs text-text-muted">{`request id ${id}`}</p>}
    </div>
  );
}

/** A part of a view that could not be read, said in a muted line beside the parts that
 *  were, with the read's request id in mono. A source's card says so of its clocks, and its
 *  Contract of its mode advice. */
export function UnreadLine({ line, error }: { line: string; error: unknown }) {
  const id = errorRequestId(error);
  return (
    <div className="text-sm">
      <p className="text-text-muted">{line}</p>
      {id && <p className="font-mono text-xs text-text-muted">{`request id ${id}`}</p>}
    </div>
  );
}
