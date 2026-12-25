/**
 * Let a document back in: one keep-out entry stops keeping out one document it keeps out
 * whole, which its next sync then stores (`erasure.suppressions_remove` with `address`).
 * Opened from Check a link, it names the match's address and the other entries its answer
 * lists, and asks for the address to be typed; opened from the words-kept-out list, it
 * takes a link or address and makes one `knowledge.source.locate` call for it to name the
 * other entries first. The confirmation sent is the address, never the entry id: a server a
 * release behind refuses it and removes nothing, and the dialog never resends.
 */
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { locateLinks } from "../api/knowledgeSources";
import { CONFIRM_IS_ENTRY_ID, N1_REMOVE_WORDS, REMOVE_DIALOG, removeSuppression } from "../api/speakerErasure";
import { toast } from "../components/Toast";
import { Loading } from "../components/ui";
import { errorLine, refusalLine } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useMounted } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import { holderLine, type LocateAnswer, type LocateHolder } from "../lib/sourceLocate";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { ErrorNote } from "./TaskDialogFrame";

export const LET_BACK = "Let a document back in";
export const LET_IT_BACK = "Let it back in";
export const LINK_LABEL = "The document's link or address";
export const TYPE_ADDRESS = "Type the address to confirm";
export const OTHERS_HEADING = "Other entries that hold this document:";
export const LOOK_UP = "Check";

/** The accessible name of the button that opens this dialog for one entry, the same in the
 *  words-kept-out list and in Check a link. */
export function letBackLabel(entryId: string): string {
  return `${LET_BACK} for entry ${entryId}`;
}

type Lookup =
  | { kind: "idle" }
  | { kind: "asking" }
  | { kind: "answered"; others: LocateHolder[] }
  | { kind: "failed"; line: string };

/** The entries other than `entryId` among the holders of every match, each once. */
export function otherHolders(answer: LocateAnswer, entryId: string): LocateHolder[] {
  const others = new Map<string, LocateHolder>();
  for (const entry of answer.entries ?? []) {
    for (const match of entry.matches ?? []) {
      for (const h of match.holders ?? []) {
        if (h.entry_id !== entryId && !others.has(h.entry_id)) others.set(h.entry_id, h);
      }
    }
  }
  return [...others.values()];
}

/** The line for a refused let-back: an older server's refusal of the address in its own
 *  words, never a prompt to send the entry id. */
export function letBackRefusal(err: unknown): string {
  if (err instanceof ApiError && err.code === "CONFIRM_REQUIRED") return N1_REMOVE_WORDS;
  return refusalLine(err);
}

export function LetDocumentBackDialog({
  place,
  entryId,
  address,
  holders,
  onClose,
  onDone,
}: {
  place: { org: string; namespace: string };
  entryId: string;
  /** From Check a link: the match's address and holders. From the list: neither. */
  address?: string;
  holders?: LocateHolder[];
  onClose: () => void;
  onDone: () => void;
}) {
  const id = useId();
  const mounted = useMounted();
  const [text, setText] = useState("");
  const [lookup, setLookup] = useState<Lookup>(
    address === undefined
      ? { kind: "idle" }
      : { kind: "answered", others: (holders ?? []).filter((h) => h.entry_id !== entryId) },
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const asking = useRef<AbortController | null>(null);
  useEffect(() => () => asking.current?.abort(), []);

  const typedLink = text.trim();
  // From Check a link the address is known and typed again; from the list the typed link is it.
  const sendAddress = address ?? typedLink;
  // Sent as the confirmation too, the entry id would remove the whole entry on a server a
  // release behind: it is never sent.
  const isEntryId = sendAddress === entryId;
  const ready =
    lookup.kind === "answered" &&
    !isEntryId &&
    (address === undefined ? typedLink.length > 0 : typedLink === address) &&
    !busy;

  const edit = (value: string) => {
    setText(value);
    setError(null);
    if (address === undefined) {
      asking.current?.abort();
      setLookup({ kind: "idle" });
    }
  };
  const lookUp = async () => {
    if (!typedLink) return;
    asking.current?.abort();
    const ctl = new AbortController();
    asking.current = ctl;
    setLookup({ kind: "asking" });
    try {
      const answer = await locateLinks(place, [typedLink], { signal: ctl.signal });
      if (ctl.signal.aborted || !mounted.current) return;
      setLookup({ kind: "answered", others: otherHolders(answer, entryId) });
    } catch (e) {
      if (ctl.signal.aborted || !mounted.current) return;
      // A server that does not check links names no other entry: the words stand alone.
      setLookup(
        isOpAbsent(e) ? { kind: "answered", others: [] } : { kind: "failed", line: errorLine(e, { read: true }) },
      );
    }
  };
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      const r = await removeSuppression(place, entryId, sendAddress, sendAddress);
      toast(r.removed ? `Entry ${entryId} lets the document back in` : `Entry ${entryId} was already removed`, "ok");
      if (mounted.current) onDone();
    } catch (err) {
      if (mounted.current) setError(letBackRefusal(err));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      layer="confirm"
      title={`Let one document back in to ${place.namespace}?`}
      className="w-full max-w-[620px]"
      onOpenChange={(open) => !open && !busy && onClose()}
    >
      <form noValidate className="space-y-4" onSubmit={(e) => void submit(e)}>
        <p className="text-sm">
          Entry <code className="font-mono">{entryId}</code>
          {address !== undefined && (
            <>
              {" · "}
              <code className="font-mono break-all">{address}</code>
            </>
          )}
        </p>
        <p className="text-sm">{REMOVE_DIALOG}</p>
        {address === undefined && (
          <div className="flex items-end gap-2">
            <div className="grow">
              <TextField id={`${id}link`} label={LINK_LABEL} value={text} onChange={edit} readOnly={busy} />
            </div>
            <Button
              type="secondary"
              htmlType="button"
              disabled={!typedLink || lookup.kind === "asking" || busy}
              onClick={() => void lookUp()}
            >
              {LOOK_UP}
            </Button>
          </div>
        )}
        {lookup.kind === "asking" && <Loading label="Checking the link" layout="inline" />}
        {lookup.kind === "failed" && <ErrorNote>{lookup.line}</ErrorNote>}
        {lookup.kind === "answered" && lookup.others.length > 0 && (
          <div className="text-sm">
            <p>{OTHERS_HEADING}</p>
            <ul aria-label="Other entries" className="text-text-muted">
              {lookup.others.map((h) => (
                <li key={h.entry_id}>{holderLine(h)}</li>
              ))}
            </ul>
          </div>
        )}
        {address !== undefined && (
          <TextField id={`${id}confirm`} label={TYPE_ADDRESS} value={text} onChange={edit} readOnly={busy} />
        )}
        {isEntryId && <ErrorNote>{CONFIRM_IS_ENTRY_ID}</ErrorNote>}
        {error && <ErrorNote>{error}</ErrorNote>}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="danger" htmlType="submit" disabled={!ready} loading={busy}>
            {LET_IT_BACK}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
