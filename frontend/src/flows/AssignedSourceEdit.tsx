/**
 * Editing the documents and the document limit of a source assigned to a worker subject,
 * from its row in the Sources list, by the subject that assigned it. The dialog reads the
 * assignment as the server answers that subject and sends all of it back, changing only the
 * items and the limit. Nothing is saved without a review of exactly that request: the
 * review asks the server who will read the copies, and a save sends the reviewed request
 * again. The assignment stays in this component's state. Loaded on first use, behind
 * `lazy()`.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  assignSource,
  inspectKnowledgeSource,
  previewAssignment,
  type AssignmentPreview,
  type SourceAssignment,
} from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { fieldError, Loading } from "../components/ui";
import { Unavailable } from "../components/ui/Unavailable";
import { humanizeError } from "../lib/errorWords";
import { writeWarning } from "../lib/errors";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { accessRuleWords, actorScope, type KnowledgeSourceDetail, type PlaceNoun } from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/opAbsent";
import { useStore } from "../lib/state";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

// The server's bounds on an assignment's items. The checks made here only save a round
// trip the server would refuse.
const MAX_ITEMS = 1000;
const MAX_ID_BYTES = 2048;

const UNEDITABLE = "This source cannot be edited here. Change it with `loom knowledge source assign`.";
const UNSERVED = "This server cannot preview an assignment. Nothing was written.";
const GONE = "This source no longer exists. Close this and assign it again with `loom knowledge source assign`.";
const SIGN_IN = "Sign in again to use this.";

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  /** The assigned source's name. */
  name: string;
  /** What the copy calls the place the source lives on. */
  noun: PlaceNoun;
  /** The server answered a save, or a save's answer was lost: the list is read again. */
  onSaved: () => void;
  /** The server knows no preview operation: the list stops offering this dialog. */
  onUnserved: () => void;
}

type Read =
  | { kind: "loading" }
  | { kind: "ready"; held: SourceAssignment }
  | { kind: "uneditable" }
  | { kind: "failed"; error: string };

/** A review the server answered, with the request it was made for: a save sends that
 *  request again, never one built from the fields. */
interface Shown {
  body: SourceAssignment;
  lines: string[];
  /** The review answered a change to a source that exists. */
  savable: boolean;
}

/** The assignment the server answered the subject that assigned the source; null when the
 *  answer lacks a field the assignment needs, names a selection this dialog has no field
 *  for, or carries a generation a browser would send back rounded. */
function heldOf(detail: KnowledgeSourceDetail): SourceAssignment | null {
  const a = detail.assignment;
  const items = Array.isArray(detail.items) ? detail.items.map((item) => item.id) : [];
  if (
    !a ||
    !detail.worker_subject ||
    !detail.reader ||
    !a.ref ||
    !a.profile_digest ||
    !Number.isSafeInteger(a.generation) ||
    (a.selection !== "selected" && a.selection !== "listed") ||
    typeof a.changed_since !== "boolean" ||
    typeof detail.paused !== "boolean" ||
    typeof detail.max_documents !== "number" ||
    !Number.isSafeInteger(detail.max_documents) ||
    items.length === 0 ||
    (a.selection === "listed" && items.length !== 1) ||
    !items.every((id): id is string => typeof id === "string" && id !== "")
  )
    return null;
  return {
    name: detail.name,
    worker_subject: detail.worker_subject,
    reader: detail.reader,
    ref: a.ref,
    generation: a.generation,
    profile_digest: a.profile_digest,
    selection: a.selection,
    changed_since: a.changed_since,
    items: items.map((id) => ({ id })),
    max_documents: detail.max_documents,
    paused: detail.paused,
  };
}

/** The ids a field holds: split at line breaks only, a line that is blank once trimmed
 *  dropped, every other line as typed. An id is opaque text, so nothing else is trimmed. */
function idsOf(text: string, listed: boolean): string[] {
  return (listed ? [text] : text.split("\n")).filter((line) => line.trim() !== "");
}

/** A character of Unicode's control class, which the server refuses in an id. */
function isControl(char: string): boolean {
  const code = char.charCodeAt(0);
  return code < 0x20 || (code >= 0x7f && code < 0xa0);
}

/** What is wrong with the ids, in the server's bounds; "" when nothing is. */
function idsProblem(ids: string[], listed: boolean): string {
  if (ids.length === 0) return listed ? "Name the container." : "Name at least one document.";
  if (ids.length > MAX_ITEMS) return "At most 1,000 documents.";
  if (new Set(ids).size !== ids.length) return "An id is named twice.";
  const bytes = new TextEncoder();
  if (ids.some((id) => bytes.encode(id).length > MAX_ID_BYTES)) return "An id is longer than 2,048 bytes.";
  if (ids.some((id) => [...id].some(isControl))) return "An id holds a control character.";
  return "";
}

/** The document limit a field holds; null when it is no whole number from 1. */
function limitOf(text: string): number | null {
  const value = /^[0-9]+$/.test(text.trim()) ? Number(text.trim()) : 0;
  return Number.isSafeInteger(value) && value >= 1 ? value : null;
}

/** How many items the review names, and for a list of documents how the list on the screen
 *  differs from the stored one. */
function countWords(held: SourceAssignment, body: SourceAssignment, count: number): string {
  if (body.selection === "listed") return count === 1 ? "1 container named." : `${count} containers named.`;
  const before = new Set(held.items.map((item) => item.id));
  const after = new Set(body.items.map((item) => item.id));
  const kept = [...after].filter((id) => before.has(id)).length;
  const named = count === 1 ? "1 document named" : `${count.toLocaleString("en-US")} documents named`;
  return `${named}: ${after.size - kept} added, ${before.size - kept} removed, ${kept} kept.`;
}

function shownOf(held: SourceAssignment, body: SourceAssignment, out: AssignmentPreview, noun: PlaceNoun): Shown {
  // The source was removed after the dialog read it: a save would assign a new one.
  if (out.created) return { body, lines: [GONE], savable: false };
  const rule = accessRuleWords(out.access_rule, noun);
  return {
    body,
    lines: [
      rule.policy,
      ...rule.limits,
      out.stores_copy ? "Loom stores a copy of each document." : "Nothing is stored.",
      out.includes_later_matches
        ? "Documents that appear in the container later are imported too."
        : "Only the documents named here are imported.",
      // No change means the stored list is the reviewed one, not the one the dialog read.
      countWords(out.changed ? held : body, body, out.item_count),
      out.changed ? "" : "Nothing would change.",
    ].filter(Boolean),
    savable: out.changed,
  };
}

/** Keyed by who is signed in and by the source: another subject, or another source, starts
 *  from its own read with nothing typed. */
export function AssignedSourceEditDialog(props: Props) {
  const scope = useStore(actorScope);
  return <AssignedSourceEdit key={JSON.stringify([scope, props.org, props.namespace, props.name])} {...props} />;
}

function AssignedSourceEdit({ open, onOpenChange, org, namespace, name, noun, onSaved, onUnserved }: Props) {
  const mounted = useMounted();
  const idsNote = useId();
  const idsError = useId();
  const limitNote = useId();
  const limitError = useId();
  // An ended session keeps the dialog and what was typed; a review or a save waits for sign-in.
  const expired = useStore((s) => s.sessionExpired);
  const [nonce, setNonce] = useState(0);
  const [read, setRead] = useState<Read>({ kind: "loading" });
  const [text, setText] = useState("");
  const [limit, setLimit] = useState("");
  const [phase, setPhase] = useState<"idle" | "reviewing" | "saving">("idle");
  const [shown, setShown] = useState<Shown | null>(null);
  const [error, setError] = useState("");
  const [unserved, setUnserved] = useState(false);
  // The review in flight, for a dialog closed under it.
  const review = useRef<AbortController | null>(null);
  useEffect(() => () => review.current?.abort(), []);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const detail = await inspectKnowledgeSource({ org, namespace }, name, { signal });
        if (!live()) return;
        const held = heldOf(detail);
        if (held) {
          setText(held.items.map((item) => item.id).join("\n"));
          setLimit(String(held.max_documents));
        }
        setRead(held ? { kind: "ready", held } : { kind: "uneditable" });
      } catch (e) {
        if (live()) setRead({ kind: "failed", error: humanizeError(e, { read: true }) });
      }
    },
    [org, namespace, name, nonce],
  );

  const held = read.kind === "ready" ? read.held : null;
  const listed = held?.selection === "listed";
  const ids = idsOf(text, listed);
  const idsWrong = held ? idsProblem(ids, listed) : "";
  const max = limitOf(limit);
  const limitWrong = held && max === null ? "The document limit is a whole number from 1." : "";
  const differs =
    !!held &&
    (max !== held.max_documents || ids.length !== held.items.length || ids.some((id, n) => id !== held.items[n]?.id));
  const reviewable = !!held && phase === "idle" && !unserved && !idsWrong && !limitWrong && differs;

  // The review was of another request than the one the fields now hold.
  const edited = () => {
    setShown(null);
    setError("");
  };

  const runReview = async () => {
    if (!held || !reviewable || expired || max === null) return;
    const body = { ...held, items: ids.map((id) => ({ id })), max_documents: max };
    const running = new AbortController();
    review.current = running;
    setPhase("reviewing");
    setShown(null);
    setError("");
    try {
      const out = await previewAssignment({ org, namespace }, body, { signal: running.signal });
      if (!running.signal.aborted) setShown(shownOf(held, body, out, noun));
    } catch (e) {
      if (running.signal.aborted) return;
      if (isOpAbsent(e)) {
        setUnserved(true);
        onUnserved();
      } else setError(humanizeError(e, { read: true }));
    } finally {
      if (!running.signal.aborted) {
        review.current = null;
        setPhase("idle");
      }
    }
  };

  const save = async () => {
    if (!shown?.savable || phase !== "idle" || expired) return;
    setPhase("saving");
    setError("");
    try {
      const out = await assignSource({ org, namespace }, shown.body);
      if (!mounted.current) return;
      const saved = out.name || name;
      // The assignment makes a source that is not there, and takes no condition that it
      // is: one removed between the review and the save is assigned again, under a new
      // id, and the answer says so.
      if (out.created)
        toast(`${saved} had been removed since the review: it is assigned again, as a new source.`, "info");
      else
        toast(
          out.changed ? `Saved ${saved}. Its worker lists everything again on its next turn.` : "Nothing changed.",
          "ok",
        );
      onSaved();
      onOpenChange(false);
    } catch (e) {
      if (!mounted.current) return;
      setError(humanizeError(e));
      // The answer was lost, so the assignment may be stored: the list is read again, and
      // the next review says whether anything would still change. A refusal wrote nothing
      // and keeps the review.
      if (writeWarning(e)) {
        setShown(null);
        onSaved();
      }
    } finally {
      if (mounted.current) setPhase("idle");
    }
  };

  const retry = () => {
    setRead({ kind: "loading" });
    setNonce((n) => n + 1);
  };

  return (
    <DialogFrame
      open={open}
      // A save in flight holds the dialog, so its answer is shown and the list is read again.
      onOpenChange={(v) => {
        if (phase !== "saving") onOpenChange(v);
      }}
      title={`Edit the assignment of ${name}`}
      description="Change the documents and the document limit. A review says who will read the copies before anything is saved."
      footer={
        <>
          <CancelButton disabled={phase === "saving"} />
          <Unavailable reason={expired ? SIGN_IN : null}>
            <Button
              type="secondary"
              htmlType="button"
              loading={phase === "reviewing"}
              disabled={!reviewable}
              onClick={() => void runReview()}
            >
              Review
            </Button>
          </Unavailable>
          {/* A server that cannot preview is offered no save: nothing was reviewed. */}
          {!unserved && (
            <Unavailable reason={expired ? SIGN_IN : null}>
              <Button
                type="primary"
                htmlType="button"
                loading={phase === "saving"}
                disabled={!shown?.savable || phase !== "idle"}
                onClick={() => void save()}
              >
                Save
              </Button>
            </Unavailable>
          )}
        </>
      }
    >
      {read.kind === "loading" && <Loading label="Loading the assignment" />}
      {read.kind === "uneditable" && <p className="text-sm">{UNEDITABLE}</p>}
      {read.kind === "failed" && (
        <>
          <ErrorNote>{read.error}</ErrorNote>
          <Button type="secondary" htmlType="button" onClick={retry}>
            Retry
          </Button>
        </>
      )}
      {held && (
        <>
          <div className="space-y-1 text-sm">
            <p className="m-0">
              Synced by {held.worker_subject} with the reader {held.reader}.
            </p>
            <p className="m-0">
              {listed ? "Selection: one container, listed on every pass." : "Selection: documents named one by one."}
            </p>
          </div>
          <div>
            {listed ? (
              <TextField
                label="Container"
                spellCheck={false}
                value={text}
                onChange={(value: string) => {
                  setText(value);
                  edited();
                }}
                disabled={phase !== "idle"}
                {...fieldError(idsError, idsWrong)}
              />
            ) : (
              <>
                <TextAreaField
                  label="Documents"
                  rows={8}
                  spellCheck={false}
                  value={text}
                  onChange={(value: string) => {
                    setText(value);
                    edited();
                  }}
                  disabled={phase !== "idle"}
                  {...fieldError(idsError, idsWrong)}
                  aria-describedby={idsWrong ? `${idsError} ${idsNote}` : idsNote}
                />
                <p id={idsNote} className="mt-1 text-xs text-text-muted">
                  1 to 1,000 ids, one a line. Every reader of the namespace sees them.
                </p>
              </>
            )}
          </div>
          <div>
            <NumberField
              label="Document limit"
              value={limit}
              onChange={(value: string) => {
                setLimit(value);
                edited();
              }}
              disabled={phase !== "idle"}
              {...fieldError(limitError, limitWrong)}
              aria-describedby={limitWrong ? `${limitError} ${limitNote}` : limitNote}
            />
            <p id={limitNote} className="mt-1 text-xs text-text-muted">
              The most documents this source keeps.
            </p>
          </div>
          {/* Mounted before it has text, so the review is announced when it arrives. */}
          <div role="status" className="space-y-1 text-sm">
            {shown?.lines.map((line) => (
              <p key={line} className="m-0">
                {line}
              </p>
            ))}
            {unserved && <p className="m-0">{UNSERVED}</p>}
          </div>
          {error && <ErrorNote>{error}</ErrorNote>}
        </>
      )}
    </DialogFrame>
  );
}
