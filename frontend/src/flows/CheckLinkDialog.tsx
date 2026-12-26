/**
 * Check a link, from a source's Coverage section: the place's administrator pastes up to
 * twenty links or stored addresses, one a line, and reads where Loom stands on each
 * (`knowledge.source.locate`), across the place's sources, in the order given. Each document
 * an entry names shows its state in words with the code after it, its source, its address,
 * why, the rule and the person erasures that keep it out; a document in an item the
 * administrator is not admitted to shows its source and listing state alone. An entry that
 * names nothing shows what to give instead. Read from stored state, with no upstream call;
 * an edit drops the answer, and closing the dialog aborts the call. Beside each person
 * erasure that keeps a document out whole, Let a document back in opens that entry's
 * one-document Remove with the match's address filled in; the answer is read again after.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import type { Identity } from "../api";
import { locateLinks } from "../api/knowledgeSources";
import { Loading } from "../components/ui";
import { errorLine } from "../lib/errorWords";
import { useMounted } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import {
  ENTRY_MAX_CHARS,
  entriesOf,
  holderLine,
  KINDS_NOT_READING,
  LOCATE_MAX_ENTRIES,
  matchLine,
  MORE_MATCH,
  SOURCES_WITHOUT_PATTERN,
  type LocateEntry,
  type LocateHolder,
  type LocateMatch,
} from "../lib/sourceLocate";
import { LET_BACK, LetDocumentBackDialog, letBackLabel } from "./LetDocumentBackDialog";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

export const CHECK_LINK_TITLE = "Check a link";
export const CHECK_LINK_DESCRIPTION =
  "Where Loom stands on each link or stored address, across this place's sources, read from what Loom stores.";
export const ENTRIES_LABEL = "Links or addresses, one a line";
export const CHECK = "Check";
export const CHECKING = "Checking…";
export const NOT_SERVED = "This server does not check links yet.";
export const TOO_MANY = `Give at most ${LOCATE_MAX_ENTRIES} links at a time.`;
export const TOO_LONG = `A line is longer than ${ENTRY_MAX_CHARS} characters.`;

/** The let-back a holder's button opened: the entry, and the match it keeps out. */
type LetBack = { entryId: string; address: string; holders: LocateHolder[] };

type Shown =
  | { kind: "idle" }
  | { kind: "asking" }
  | { kind: "answered"; entries: LocateEntry[] }
  | { kind: "absent" }
  | { kind: "failed"; line: string };

/** Why Check cannot be pressed, or null when it can. A line's length counts code points, as
 * the server does, so an emoji is one character, not two. */
export function entriesProblem(entries: string[]): string | null {
  if (entries.length > LOCATE_MAX_ENTRIES) return TOO_MANY;
  if (entries.some((e) => [...e].length > ENTRY_MAX_CHARS)) return TOO_LONG;
  return null;
}

function MatchRow({ match, onLetBack }: { match: LocateMatch; onLetBack: (b: LetBack) => void }) {
  return (
    <li className="space-y-0.5 py-1.5">
      <div className="flex flex-wrap items-baseline gap-2">
        <span>{matchLine(match)}</span>
        {match.state && <code className="font-mono text-xs text-text-muted">{match.state}</code>}
        {match.reason && <code className="font-mono text-xs text-text-muted">{match.reason}</code>}
        {match.rule_id && <code className="font-mono text-xs text-text-muted">{match.rule_id}</code>}
        {!match.state && match.listing_state && (
          <code className="font-mono text-xs text-text-muted">{match.listing_state}</code>
        )}
      </div>
      {match.state && (match.source || match.address) && (
        <div className="text-xs text-text-muted break-all">
          {match.source && <span className="mr-2">{match.source}</span>}
          {match.address && <span className="font-mono">{match.address}</span>}
        </div>
      )}
      {match.holders.length > 0 && (
        <ul aria-label="Person erasures" className="text-xs text-text-muted">
          {match.holders.map((h) => (
            <li key={h.entry_id} className="flex flex-wrap items-center gap-2">
              <span>{holderLine(h)}</span>
              {/* Only a holder that keeps the document out whole lets it back: one that keeps
                  the person's turns alone out would be refused. */}
              {h.whole && match.address && (
                <Button
                  type="secondary"
                  htmlType="button"
                  aria-label={letBackLabel(h.entry_id)}
                  onClick={() => onLetBack({ entryId: h.entry_id, address: match.address, holders: match.holders })}
                >
                  {`${LET_BACK}…`}
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}

function EntryAnswer({ entry, onLetBack }: { entry: LocateEntry; onLetBack: (b: LetBack) => void }) {
  const kinds = entry.unrecognised?.kinds_not_reading ?? [];
  const unpatterned = entry.unrecognised?.sources_without_pattern ?? [];
  return (
    <li className="space-y-1 py-2">
      <div className="font-mono text-xs break-all">{entry.entry}</div>
      {entry.matches.length > 0 && (
        <ul className="divide-y divide-border text-sm">
          {entry.matches.map((m, i) => (
            <MatchRow key={`${i}:${m.address}`} match={m} onLetBack={onLetBack} />
          ))}
        </ul>
      )}
      {entry.more && <p className="text-xs text-text-muted">{MORE_MATCH}</p>}
      {entry.unrecognised && (
        <div className="space-y-0.5 text-sm">
          <p>{entry.unrecognised.message}</p>
          {kinds.length > 0 && (
            <p className="text-xs text-text-muted">
              {KINDS_NOT_READING} <span className="font-mono">{kinds.join(", ")}</span>
            </p>
          )}
          {unpatterned.length > 0 && (
            <p className="text-xs text-text-muted">
              {SOURCES_WITHOUT_PATTERN} {unpatterned.join(", ")}
            </p>
          )}
        </div>
      )}
    </li>
  );
}

export function CheckLinkDialog({
  place,
  onClose,
}: {
  place: Pick<Identity, "org" | "namespace">;
  onClose: () => void;
}) {
  const id = useId();
  const mounted = useMounted();
  const [text, setText] = useState("");
  const [shown, setShown] = useState<Shown>({ kind: "idle" });
  const [letBack, setLetBack] = useState<LetBack | null>(null);
  const asking = useRef<AbortController | null>(null);
  useEffect(() => () => asking.current?.abort(), []);
  const entries = entriesOf(text);
  const problem = entriesProblem(entries);

  const edit = (value: string) => {
    asking.current?.abort();
    setText(value);
    setShown({ kind: "idle" });
  };
  const check = async () => {
    if (!entries.length || problem) return;
    asking.current?.abort();
    const ctl = new AbortController();
    asking.current = ctl;
    setShown({ kind: "asking" });
    try {
      const answer = await locateLinks(place, entries, { signal: ctl.signal });
      if (ctl.signal.aborted || !mounted.current) return;
      setShown({ kind: "answered", entries: Array.isArray(answer.entries) ? answer.entries : [] });
    } catch (e) {
      if (ctl.signal.aborted || !mounted.current) return;
      setShown(isOpAbsent(e) ? { kind: "absent" } : { kind: "failed", line: errorLine(e, { read: true }) });
    }
  };

  return (
    <DialogFrame
      open
      layer="confirm"
      width={720}
      title={CHECK_LINK_TITLE}
      description={CHECK_LINK_DESCRIPTION}
      onOpenChange={(open) => !open && onClose()}
      footer={
        <>
          <CancelButton label="Close" />
          <Button
            type="primary"
            htmlType="button"
            disabled={!entries.length || problem !== null || shown.kind === "asking"}
            onClick={() => void check()}
          >
            {CHECK}
          </Button>
        </>
      }
    >
      <TextAreaField
        id={`${id}entries`}
        label={ENTRIES_LABEL}
        value={text}
        onChange={edit}
        rows={5}
        error={problem ?? undefined}
      />
      {shown.kind === "asking" && <Loading label={CHECKING} layout="inline" />}
      {/* The region is there before the answer, so the answer is announced when it lands. */}
      <div role="status" aria-live="polite">
        {shown.kind === "answered" && (
          <ul aria-label="Answers" className="divide-y divide-border">
            {shown.entries.map((entry, i) => (
              <EntryAnswer key={`${i}:${entry.entry}`} entry={entry} onLetBack={setLetBack} />
            ))}
          </ul>
        )}
        {shown.kind === "absent" && <p className="text-sm">{NOT_SERVED}</p>}
      </div>
      {shown.kind === "failed" && <ErrorNote>{shown.line}</ErrorNote>}
      {letBack && (
        <LetDocumentBackDialog
          place={place}
          entryId={letBack.entryId}
          address={letBack.address}
          holders={letBack.holders}
          onClose={() => setLetBack(null)}
          onDone={() => {
            setLetBack(null);
            void check();
          }}
        />
      )}
    </DialogFrame>
  );
}
