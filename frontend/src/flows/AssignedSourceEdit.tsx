/**
 * A source assigned to a worker subject, edited and created. The edit dialog opens from
 * the source's row in the Sources list, for the subject that assigned it: it reads the
 * assignment as the server answers that subject and sends all of it back, changing only
 * the items and the limit. A namespace admin also sets its declared upstream rate there,
 * in a call of its own after the assignment's, sent only when the rate changed. The
 * create form is Add a source's worker-subject choice: it reads nothing, takes every
 * field of an assignment as typed, and creates a source, never changing one that exists.
 * In both, no assignment is saved without a review of exactly that request: the review
 * asks the server who will read the copies, and a save sends the reviewed request again.
 * Who reads the copies is chosen on create, and an edit switches it: the edit sends
 * `access` only when its choice differs from the source's, so an edit that leaves it keeps
 * the source's access and bound. Only the people each list names is offered once every
 * replica stores access lists. A switch to everyone widens who reads the copies, so its
 * save confirms it with the hash its review answered, and a review that no longer holds
 * is run again. A source every reader of the namespace reads declares whether its
 * provider restricts items per person: on create, on a switch to everyone, and whenever
 * an edit changes it; one running a mapped spec declares nothing. When the declaration,
 * the source's mail or its mapped spec makes that reading need an acknowledgement, the
 * review shows what the source exposes and who reads it, and the save sends its hash once
 * the box is ticked.
 * A switch to the people each list names reviews the kept decisions with a version that
 * moves or is stated again: their versions only the source's documents support move to
 * decisions only each document's readers see, and those another source supports stay,
 * stated again from its words where a document gave them.
 * A changed declared rate alone saves with no review, since it changes no reader of the
 * copies. Loaded on first use, behind `lazy()`.
 */
import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  accessListsState,
  assignSource,
  inspectKnowledgeSource,
  previewAssignment,
  updateKnowledgeSource,
  type AccessLists,
  type AffectedDecision,
  type AssignmentPreview,
  type SourceAssignment,
} from "../api/knowledgeSources";
import { ERASURE_NOTICE, listWebhooks, type Webhook } from "../api/webhooks";
import { toast } from "../components/Toast";
import { fieldError, Loading } from "../components/ui";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { Unavailable } from "../components/ui/Unavailable";
import { humanizeError } from "../lib/errorWords";
import { ApiError, writeWarning } from "../lib/errors";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import {
  accessRuleWords,
  actorScope,
  ASSIGN_WORDS,
  burstMax,
  declaresRights,
  heldAssignment,
  normalisedName,
  NOTHING_SAVED,
  OWNER_READERS,
  PUSH_ASSIGNMENT,
  PUSH_READER,
  RATE_WORDS,
  rateLowForBurst,
  readerOptionLines,
  rpsOf,
  sourceNameProblem,
  type AssignmentDraft,
  type KnowledgeSourceRateBudget,
  type PlaceNoun,
  type SourceExposure,
} from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/opAbsent";
import { useStore } from "../lib/state";
import { AcknowledgementPanel } from "./AcknowledgementPanel";
import type { SourceDestination } from "./KnowledgeSourceDialog";
import {
  anyRefused,
  EMPTY_MAIL,
  MAIL_WORDS,
  mailboxLines,
  mailboxRefusals,
  mailFields,
  MailSourceFields,
  mailTermsLines,
  mailUnapplied,
  sendersLine,
  sendersUnapplied,
  type MailDraft,
} from "./MailSourceFields";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

// The server's bounds on an assignment's items. The checks made here only save a round
// trip the server would refuse.
const MAX_ITEMS = 1000;
const MAX_ID_BYTES = 2048;

const UNEDITABLE = "This source cannot be edited here. Change it with `loom knowledge source assign`.";
const UNSERVED = `This server is a release behind and cannot take an assignment yet. Try again after the upgrade. ${NOTHING_SAVED}`;
const GONE = "This source no longer exists. Close this and assign it again from Add a source.";
const SIGN_IN = "Sign in again to use this.";
const UNCHANGED = "Nothing changed.";
const IDS_NOTE = "1 to 1,000 ids, one a line. Every reader of the namespace sees them.";
// The owner webhook picker's value for none: an empty value is no item of a select.
const NO_WEBHOOK = "none";
const LIMIT_NOTE = "The most documents this source keeps.";
const LIMIT_WRONG = "The document limit is a whole number from 1.";
const RATE_NOT_SAVED = "The items were saved; the declared rate was not:";
const DIGEST_RE = /^[0-9a-f]{64}$/;
// The upstream's permissions a source every reader of the namespace reads declares.
const RIGHTS_OPTIONS = [
  { value: "per_item", label: ASSIGN_WORDS.perItemRights },
  { value: "none", label: ASSIGN_WORDS.noRights },
] as const;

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

// `rate`: the stored declared rate, answered to a namespace admin alone; null hides the field.
// `access`: who reads the copies now, as the server answered it.
type Read =
  | { kind: "loading" }
  | {
      kind: "ready";
      held: SourceAssignment;
      options: string[];
      rate: KnowledgeSourceRateBudget | null;
      access: string;
    }
  | { kind: "uneditable" }
  | { kind: "failed"; error: string };

/** A review the server answered, with the request it was made for: a save sends that
 *  request again, never one built from the fields. */
interface Shown {
  body: SourceAssignment;
  lines: string[];
  /** The review answered a change to a source that exists. */
  savable: boolean;
  /** A widening's `preview_sha256`, which its save sends to confirm it; "" otherwise. */
  confirm: string;
  /** The deployment's limits on a mirrored source's bound; null when the answer has none. */
  bounds: { min: number; max: number; fallback: number } | null;
  /** The acknowledgement the save sends; null when it takes none. */
  ack: AckAsked | null;
  /** A narrowing's kept decisions with a version that moves or is stated again, as
   *  listed, and how many there are. */
  affected: AffectedDecision[];
  affectedTotal: number;
}

/** The acknowledgement a review answered for a source every reader of the namespace
 *  reads: what it exposes, its readers and the hash a save sends as `collection_wide_ack`. */
interface AckAsked {
  exposure: SourceExposure | null;
  readerCount: number | null;
  hash: string;
}

/** The acknowledgement `out` asks for; null when its answer carries none. */
function ackOf(out: AssignmentPreview): AckAsked | null {
  return out.ack_hash
    ? { exposure: out.exposure ?? null, readerCount: out.reader_count ?? null, hash: out.ack_hash }
    : null;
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

/** What is wrong with the declared rate a field holds; "" when nothing is. The rate's call
 *  keeps the stored burst `kept`, which a lower rate may no longer take. */
function rateProblem(declared: number | null, kept: number | null): string {
  if (Number.isNaN(declared)) return RATE_WORDS.wrong;
  return declared !== null && kept !== null && kept > burstMax([declared]) ? rateLowForBurst(kept) : "";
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

/** Whether a copy is stored and whether later documents are imported, as a review answers. */
function copyLines(out: AssignmentPreview): string[] {
  return [
    out.stores_copy ? "Loom stores a copy of each document." : "Nothing is stored.",
    out.includes_later_matches
      ? "Documents that appear in the container later are imported too."
      : "Only the documents named here are imported.",
  ];
}

/** What a reviewed switch of who reads the copies does, as of the review; none for no switch. */
function switchLines(out: AssignmentPreview, noun: PlaceNoun): string[] {
  if (out.switch === "widen")
    return [ASSIGN_WORDS.widens(out.copies ?? 0, out.readers ?? 0, noun), ...decisionLines(out, noun)];
  if (out.switch === "narrow") {
    const lines: string[] = [ASSIGN_WORDS.narrows];
    // An older server answers neither.
    if (out.losing_reach) lines.push(ASSIGN_WORDS.losesReach(out.losing_reach, !!out.losing_reach_truncated));
    if (out.decisions) lines.push(ASSIGN_WORDS.decisionsKept(out.decisions.move));
    return lines;
  }
  return [];
}

/** What a widening does with the decisions mined from the copies; none when it moves and
 *  retires none, or the server counts none. */
function decisionLines(out: AssignmentPreview, noun: PlaceNoun): string[] {
  const move = out.decisions?.move ?? 0;
  const retire = out.decisions?.retire ?? 0;
  return move || retire ? [ASSIGN_WORDS.decisionsSwitch(move, retire, noun)] : [];
}

function shownOf(
  held: SourceAssignment,
  body: SourceAssignment,
  out: AssignmentPreview,
  noun: PlaceNoun,
  stored: string,
): Shown {
  // The source was removed after the dialog read it: a save would assign a new one.
  if (out.created)
    return {
      body,
      lines: [GONE],
      savable: false,
      confirm: "",
      bounds: null,
      ack: null,
      affected: [],
      affectedTotal: 0,
    };
  const narrowing = out.switch === "narrow";
  const rule = accessRuleWords(out.access_rule, noun);
  return {
    body,
    lines: [
      ...switchLines(out, noun),
      rule.policy,
      ...rule.limits,
      ...copyLines(out),
      // No change means the stored list is the reviewed one, not the one the dialog read.
      countWords(out.changed ? held : body, body, out.item_count),
      out.changed ? "" : "Nothing would change.",
    ].filter(Boolean),
    savable: out.changed,
    confirm: out.switch === "widen" ? (out.preview_sha256 ?? "") : "",
    bounds: boundsOf(out),
    // A source every reader of the namespace reads, as it stands (`stored`) or by the
    // switch, sends the acknowledgement its review answers, which the server asks for again
    // when an edit adds an item to an acknowledged source. A mirrored source takes none.
    ack: (body.access ?? stored) === "namespace" ? ackOf(out) : null,
    affected: narrowing ? (out.decisions?.affected ?? []) : [],
    affectedTotal: narrowing ? (out.decisions?.affected_total ?? 0) : 0,
  };
}

/** The kept decisions with a version a narrowing moves or states again, each with how
 *  many of its versions move, stay and are stated again, and how many more there are
 *  than it lists. */
function AffectedDecisions({ shown }: { shown: Shown }) {
  const more = shown.affectedTotal - shown.affected.length;
  return (
    <div className="space-y-2 text-sm">
      <p className="m-0">{ASSIGN_WORDS.affected(shown.affectedTotal)}</p>
      <ul className="m-0 list-none space-y-1 p-0">
        {shown.affected.map((d) => (
          <li key={d.memory_key}>
            {`${d.scenario || d.memory_key}: ${ASSIGN_WORDS.affectedVersions(d.moving.length, d.staying.length, d.rederive.length)}`}
          </li>
        ))}
      </ul>
      {more > 0 && <p className="m-0">{ASSIGN_WORDS.affectedMore(more)}</p>}
    </div>
  );
}

/** Whether a source may be assigned as mirrored (`accessListsState`), read once; `pending`
 *  while it is out or unread, so no switch to lists is offered before an answer. */
function useAccessLists(): AccessLists {
  const [lists, setLists] = useState<AccessLists>("pending");
  useAbortableEffect(async (signal, live) => {
    try {
      const state = await accessListsState(signal);
      if (live()) setLists(state);
    } catch {
      /* unread: the choice stays unavailable */
    }
  }, []);
  return lists;
}

/** Why the lists choice is unavailable: mirrored sources off, or a replica behind. */
function listsUnavailable(lists: AccessLists): string {
  return lists === "off" ? ASSIGN_WORDS.mirroredOff : ASSIGN_WORDS.needsFleet;
}

/** Whether a refused save is a widening whose review no longer holds, or that was sent
 *  without one: the review is run again. */
function reviewAgain(e: unknown): boolean {
  return (
    e instanceof ApiError &&
    e.code === "PRECONDITION_FAILED" &&
    (e.detail.reason === "preview_changed" || e.detail.reason === "preview_required")
  );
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
  const rateNote = useId();
  const rateError = useId();
  const trustNote = useId();
  const trustError = useId();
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
  const [rate, setRate] = useState("");
  // Who reads the copies, as chosen; the bound a switch to the people each list names sends.
  const [access, setAccess] = useState<"namespace" | "mirrored">("namespace");
  // The upstream's permissions declared with the edit; "" keeps the source's own.
  const [rights, setRights] = useState<"" | "per_item" | "none">("");
  // The acknowledgement box, ticked for the review it is held with.
  const [ackedFor, setAckedFor] = useState<Shown | null>(null);
  const [trust, setTrust] = useState("");
  const [trustUnit, setTrustUnit] = useState<"hours" | "minutes">("hours");
  // Whether a switch to lists is offered; until it is read, none is.
  const lists = useAccessLists();
  const listsReady = lists === "enforced";
  // The review in flight, for a dialog closed under it.
  const review = useRef<AbortController | null>(null);
  useEffect(() => () => review.current?.abort(), []);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const detail = await inspectKnowledgeSource({ org, namespace }, name, { signal });
        if (!live()) return;
        const held = heldAssignment(detail);
        const stored = detail.rate_budget ?? null;
        if (held) {
          setText(held.items.map((item) => item.id).join("\n"));
          setLimit(String(held.max_documents));
          setRate(stored?.declared_rps == null ? "" : String(stored.declared_rps));
          setAccess(detail.access === "mirrored" ? "mirrored" : "namespace");
        }
        setRead(
          held
            ? {
                kind: "ready",
                held,
                options: readerOptionLines(detail.reader_options),
                rate: stored,
                access: detail.access,
              }
            : { kind: "uneditable" },
        );
      } catch (e) {
        if (live()) setRead({ kind: "failed", error: humanizeError(e, { read: true }) });
      }
    },
    [org, namespace, name, nonce],
  );

  const held = read.kind === "ready" ? read.held : null;
  const options = read.kind === "ready" ? read.options : [];
  const listed = held?.selection === "listed";
  const ids = idsOf(text, listed);
  const idsWrong = held ? idsProblem(ids, listed) : "";
  const max = limitOf(limit);
  const limitWrong = held && max === null ? LIMIT_WRONG : "";
  // A source of an access this build does not know keeps it: the choice is not offered.
  const stored = read.kind === "ready" ? read.access : "";
  const switchable = stored === "namespace" || stored === "mirrored";
  const switched = switchable && access !== stored;
  // A switch to the people each list names: the one edit that sends a bound.
  const narrowing = switched && access === "mirrored";
  // Every reader of the namespace reads the copies, or will: the edit declares the
  // upstream's permissions, and a switch to everyone needs a declaration. A mapped spec
  // takes none: its review asks for the acknowledgement instead.
  const declarable = switchable && access === "namespace" && !!held && declaresRights(held.reader);
  const declaring = declarable && rights !== "";
  const undeclared = declarable && switched && !declaring;
  const trustValue = trust.trim() === "" ? null : limitOf(trust);
  const trustWrong = narrowing && trust.trim() !== "" && trustValue === null ? ASSIGN_WORDS.trustWrong : "";
  const differs =
    !!held &&
    (switched ||
      declaring ||
      max !== held.max_documents ||
      ids.length !== held.items.length ||
      ids.some((id, n) => id !== held.items[n]?.id));
  const reviewable =
    !!held && phase === "idle" && !unserved && !idsWrong && !limitWrong && !trustWrong && !undeclared && differs;
  const storedRate = read.kind === "ready" ? read.rate : null;
  const declared = rpsOf(rate);
  const kept = storedRate?.burst ?? null;
  const rateWrong = storedRate ? rateProblem(declared, kept) : "";
  const rateChanged = !!storedRate && !rateWrong && declared !== storedRate.declared_rps;
  const acked = !!shown?.ack && ackedFor === shown;
  // A changed assignment saves once reviewed, and acknowledged where its review asks; a
  // changed rate alone needs no review.
  const savable = phase === "idle" && !rateWrong && (differs ? !!shown?.savable && (!shown.ack || acked) : rateChanged);

  // The review was of another request than the one the fields now hold.
  const edited = () => {
    setShown(null);
    setError("");
  };

  /** Review the request the fields hold; `lead` is said above the review's lines. */
  const runReview = async (lead = "") => {
    if (!held || !reviewable || expired || max === null) return;
    const body: SourceAssignment = {
      ...held,
      items: ids.map((id) => ({ id })),
      max_documents: max,
      // Sent only for a switch: without it the source keeps its access and its bound.
      ...(switched ? { access } : {}),
      ...(declaring ? { upstream_rights: rights } : {}),
      // A mirrored source lists everything on each pass, so it asks for no changes alone.
      ...(narrowing
        ? {
            changed_since: false,
            ...(trustValue !== null
              ? { permission_lag_bound_s: trustValue * (trustUnit === "hours" ? 3600 : 60) }
              : {}),
          }
        : {}),
    };
    const running = new AbortController();
    review.current = running;
    setPhase("reviewing");
    setShown(null);
    setError("");
    try {
      const out = await previewAssignment({ org, namespace }, body, { signal: running.signal });
      if (running.signal.aborted) return;
      const next = shownOf(held, body, out, noun, stored);
      setShown(lead ? { ...next, lines: [lead, ...next.lines] } : next);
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

  /** The declared rate's own call, with the stored burst kept; {} clears it. Whether it
   *  saved, its error shown after `lead` when it did not. */
  const saveRate = async (lead: string): Promise<boolean> => {
    if (!rateChanged) return true;
    try {
      await updateKnowledgeSource({ org, namespace }, name, {
        rate_budget: declared === null ? {} : { declared_rps: declared, ...(kept === null ? {} : { burst: kept }) },
      });
      return true;
    } catch (e) {
      if (mounted.current) setError([lead, humanizeError(e)].filter(Boolean).join(" "));
      return false;
    }
  };

  const save = async () => {
    if (!savable || expired) return;
    setPhase("saving");
    setError("");
    // A widening whose review no longer holds is reviewed again, once the save lets go.
    let again = false;
    try {
      if (!differs || !shown) {
        if (!(await saveRate(""))) return;
        toast(`Saved the declared rate of ${name}`, "ok");
        onSaved();
        onOpenChange(false);
        return;
      }
      const confirmed = shown.confirm ? { ...shown.body, preview_sha256: shown.confirm } : shown.body;
      const out = await assignSource(
        { org, namespace },
        shown.ack ? { ...confirmed, collection_wide_ack: shown.ack.hash } : confirmed,
      );
      if (!mounted.current) return;
      const saved = out.name || name;
      if (!(await saveRate(RATE_NOT_SAVED))) {
        // The form stays open on the assignment as now stored: Save sends the rate alone,
        // and a further change to the items is reviewed against what was saved.
        setRead((r) => (r.kind === "ready" ? { ...r, held: { ...shown.body, upstream_rights: undefined } } : r));
        setRights("");
        setShown(null);
        onSaved();
        return;
      }
      // The assignment makes a source that is not there, and takes no condition that it
      // is: one removed between the review and the save is assigned again, under a new
      // id, and the answer says so.
      if (out.created)
        toast(`${saved} had been removed since the review: it is assigned again, as a new source.`, "info");
      else toast(out.changed ? `Saved ${saved}. Its worker lists everything again on its next turn.` : UNCHANGED, "ok");
      onSaved();
      onOpenChange(false);
    } catch (e) {
      if (!mounted.current) return;
      if (reviewAgain(e)) {
        setShown(null);
        again = true;
      } else {
        setError(humanizeError(e));
        // The answer was lost, so the assignment may be stored: the list is read again, and
        // the next review says whether anything would still change. A refusal wrote nothing
        // and keeps the review.
        if (writeWarning(e)) {
          setShown(null);
          onSaved();
        }
      }
    } finally {
      if (mounted.current) setPhase("idle");
    }
    if (again && mounted.current) await runReview(ASSIGN_WORDS.reviewChanged);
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
      description="Change the documents, the document limit and who reads the copies. A review says who will read the copies before anything is saved."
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
                disabled={!savable}
                onClick={() => void save()}
              >
                {differs && shown?.confirm ? "Confirm" : "Save"}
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
            {options.map((line) => (
              <p key={line} className="m-0">
                {line}
              </p>
            ))}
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
                  {IDS_NOTE}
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
              {LIMIT_NOTE}
            </p>
          </div>
          {switchable && (
            <ChoiceGroup
              label={ASSIGN_WORDS.whoReads}
              value={access}
              onChange={(value) => {
                setAccess(value);
                edited();
              }}
              disabled={phase !== "idle"}
              options={[
                { value: "namespace", label: ASSIGN_WORDS.everyone },
                {
                  value: "mirrored",
                  label: ASSIGN_WORDS.listedPeople,
                  // A source that is mirrored already keeps the choice it holds.
                  unavailable: stored === "namespace" && !listsReady ? listsUnavailable(lists) : undefined,
                },
              ]}
            />
          )}
          {declarable && (
            <ChoiceGroup
              label={ASSIGN_WORDS.upstreamRights}
              value={rights}
              onChange={(value) => {
                setRights(value);
                edited();
              }}
              disabled={phase !== "idle"}
              description={ASSIGN_WORDS.upstreamRightsNote}
              options={RIGHTS_OPTIONS}
            />
          )}
          {/* Only a switch to the lists sends a bound: a mirrored source keeps its own. */}
          {narrowing && (
            <div className="space-y-2">
              <NumberField
                label={ASSIGN_WORDS.trust}
                value={trust}
                onChange={(value: string) => {
                  setTrust(value);
                  edited();
                }}
                disabled={phase !== "idle"}
                {...fieldError(trustError, trustWrong)}
                aria-describedby={trustWrong ? `${trustError} ${trustNote}` : trustNote}
              />
              <ChoiceGroup
                label={ASSIGN_WORDS.trustUnit}
                inline
                value={trustUnit}
                onChange={(value) => {
                  setTrustUnit(value);
                  edited();
                }}
                disabled={phase !== "idle"}
                options={[
                  { value: "hours", label: ASSIGN_WORDS.hours },
                  { value: "minutes", label: ASSIGN_WORDS.minutes },
                ]}
              />
              <p id={trustNote} className="mt-1 text-xs text-text-muted">
                {shown?.bounds
                  ? ASSIGN_WORDS.limits(shown.bounds.min, shown.bounds.max, shown.bounds.fallback)
                  : ASSIGN_WORDS.limitsLater}
              </p>
            </div>
          )}
          {/* A namespace admin's; a server that answers no declared rate shows no field. */}
          {storedRate && (
            <div>
              <NumberField
                label={RATE_WORDS.label}
                value={rate}
                onChange={(value: string) => {
                  setRate(value);
                  setError("");
                }}
                disabled={phase !== "idle"}
                {...fieldError(rateError, rateWrong)}
                aria-describedby={rateWrong ? `${rateError} ${rateNote}` : rateNote}
              />
              <p id={rateNote} className="mt-1 text-xs text-text-muted">
                {RATE_WORDS.assignedHint}
              </p>
            </div>
          )}
          {/* Mounted before it has text, so the review is announced when it arrives. */}
          <div role="status" className="space-y-1 text-sm">
            {shown?.lines.map((line) => (
              <p key={line} className="m-0">
                {line}
              </p>
            ))}
            {unserved && <p className="m-0">{UNSERVED}</p>}
          </div>
          {shown && shown.affectedTotal > 0 && <AffectedDecisions shown={shown} />}
          {shown?.ack && (
            <AcknowledgementPanel
              exposure={shown.ack.exposure}
              readerCount={shown.ack.readerCount}
              noun={noun}
              checked={acked}
              onChange={(v) => setAckedFor(v ? shown : null)}
              disabled={phase !== "idle"}
            />
          )}
          {error && <ErrorNote>{error}</ErrorNote>}
        </>
      )}
    </DialogFrame>
  );
}

type Phase = "reviewing" | "saving" | null;

interface CreateProps {
  org: string;
  /** Where both calls go: the pick with a destination, the place otherwise. */
  namespace: string;
  /** The source's name as the add form holds it, shared with its other accounts. */
  name: string;
  noun: PlaceNoun;
  /** What is typed, held by the dialog so a switch of account and back keeps it. */
  draft: AssignmentDraft;
  onDraft: (draft: AssignmentDraft) => void;
  destination?: SourceDestination;
  /** A destination is picked, its audience is read and it takes sources. */
  destinationReady: boolean;
  /** The call in flight, held by the dialog: it locks its own fields and, for a save, its close. */
  phase: Phase;
  /** `said`: what a save that leaves the dialog open says, for a dialog that withdraws this
   *  form as the save answers. */
  onPhase: (phase: Phase, said?: string) => void;
  /** The dialog's footer slot, where Review and Save go; null until it is on the page. */
  footer: HTMLElement | null;
  onAssigned?: (name: string, to: { namespace: string; title: string } | undefined, answered: boolean) => void;
  onOpenChange: (v: boolean) => void;
  /** Opens the Library's upload for mail exported as files, in place of this form; unset
   *  where the page has none. */
  onUploadMail?: () => void;
}

/** A review the server answered, with the request it was made for. */
interface Reviewed {
  /** The namespace, the destination's audience and the body the review answered for. */
  key: string;
  body: SourceAssignment;
  /** The destination as the review saw it; null on a fixed place. */
  place: { title: string; who: string } | null;
  lines: string[];
  /** The answer makes a new source and states who reads its copies. */
  savable: boolean;
  /** The `preview_sha256` of a new mail source every reader reads, which its save sends to
   *  confirm it; "" otherwise. */
  confirm: string;
  /** The deployment's limits on a mirrored source's bound, in seconds; null when the
   *  answer carries none. */
  bounds: { min: number; max: number; fallback: number } | null;
  /** The acknowledgement the save sends; null when it takes none. */
  ack: AckAsked | null;
}

/** The limits on a mirrored source's bound a review answered; null for none. */
function boundsOf(out: AssignmentPreview): Reviewed["bounds"] {
  const min = out.permission_lag_bound_min_s ?? 0;
  const max = out.permission_lag_bound_max_s ?? 0;
  return max > 0 ? { min, max, fallback: out.permission_lag_bound_default_s ?? 0 } : null;
}

/** What a refused review or save says. A save is matched before `writeWarning`, which
 *  reads every 503 of an op that is not idempotent as a write that may have saved: the
 *  self-assignment, the replaced or retiring name and the upgrade gate are refused before
 *  anything is written. `dropped`: the review no longer stands. `lost`: the answer did
 *  not arrive, so the assignment may be stored. */
function refusalOf(
  e: unknown,
  saving: boolean,
): { words: string; self?: true; trust?: true; dropped?: true; lost?: true } {
  const code = e instanceof ApiError ? e.code : "";
  if (code === "SOURCE_WORKER_SELF_ASSIGNED") return { words: ASSIGN_WORDS.selfAssigned, self: true };
  // The bound's refusal names the field and the deployment's limit: it shows under the field.
  if (e instanceof ApiError && code === "BAD_CONFIG" && e.serverMessage.startsWith("permission_lag_bound_s"))
    return { words: e.serverMessage, trust: true };
  // On a review the name is the caller's assignment to another worker subject, reader or
  // connection: the server's words say which, and reviewing again would not help.
  if (saving && code === "SOURCE_REPLACED") return { words: ASSIGN_WORDS.replaced, dropped: true };
  // What the source exposes, or its readers, moved since the review the box was ticked for.
  if (saving && e instanceof ApiError && code === "PRECONDITION_FAILED" && e.detail.reason === "preview_changed")
    return { words: ASSIGN_WORDS.ackChanged, dropped: true };
  if (code === "SOURCE_RETIRING") return { words: ASSIGN_WORDS.retiring };
  if (e instanceof ApiError && code === "OVERLOADED" && Number(e.detail.retry_after_s) >= 30)
    return { words: ASSIGN_WORDS.upgrading };
  if (isOpAbsent(e)) return { words: UNSERVED };
  if (saving && writeWarning(e)) return { words: humanizeError(e), dropped: true, lost: true };
  return { words: [humanizeError(e, saving ? {} : { read: true }), NOTHING_SAVED].join(" ") };
}

/** What a field is described by: its error while it has one, then its note. */
function described(errorId: string, wrong: string, noteId = "") {
  return {
    ...fieldError(errorId, wrong),
    "aria-describedby": [wrong ? errorId : "", noteId].filter(Boolean).join(" ") || undefined,
  };
}

function Note({ id, children }: { id: string; children: string }) {
  return (
    <p id={id} className="mt-1 text-xs text-text-muted">
      {children}
    </p>
  );
}

/** Add a source's form for a worker subject's connection: every field of an assignment,
 *  pasted from the host. It renders inside the add dialog's frame, under its Account
 *  group, and puts Review and Save in its footer. It creates a source and never changes
 *  one: a name already assigned here is not saved. */
export function AssignedSourceCreate({
  org,
  namespace,
  name,
  noun,
  draft,
  onDraft,
  destination,
  destinationReady,
  phase,
  onPhase,
  footer,
  onAssigned,
  onOpenChange,
  onUploadMail,
}: CreateProps) {
  const mounted = useMounted();
  const id = useId();
  const expired = useStore((s) => s.sessionExpired);
  const [shown, setShown] = useState<Reviewed | null>(null);
  // The acknowledgement box, ticked for the review it is held with.
  const [ackedFor, setAckedFor] = useState<Reviewed | null>(null);
  // A mail source's mailboxes and attestations: kept here, so another account starts clear.
  const [mail, setMail] = useState<MailDraft>(EMPTY_MAIL);
  // What the last call or the last read of the audience said, with the request it was said
  // of. `self`: the server refused the worker subject, so its field says it too; `trust`:
  // it refused the bound, which its field says alone.
  const [said, setSaid] = useState<{
    request: string;
    words: string;
    as: "alert" | "status";
    self?: boolean;
    trust?: boolean;
  } | null>(null);
  // Whether a mirrored source is offered; until it is read, none is.
  const lists = useAccessLists();
  const listsReady = lists === "enforced";
  const reader = draft.reader.trim();
  const owner = OWNER_READERS.includes(reader);
  // A mapped spec declares nothing: read by everyone, it needs the acknowledgement.
  const declares = declaresRights(reader);
  // The namespace's webhooks that take the erasure notice, read once a table or push reader
  // is named; null when they could not be read.
  const [ownerHooks, setOwnerHooks] = useState<Webhook[] | null>([]);
  useAbortableEffect(
    async (signal, live) => {
      if (!owner) return;
      try {
        const out = await listWebhooks({ org, namespace }, { signal });
        if (live()) setOwnerHooks(out.webhooks.filter((h) => h.events.includes(ERASURE_NOTICE)));
      } catch {
        if (live()) setOwnerHooks(null);
      }
    },
    [owner, org, namespace],
  );
  // Where the focus goes once the call has let go of the controls.
  const [focusOn, setFocusOn] = useState<"review" | "subject" | null>(null);
  const reviewButton = useRef<HTMLSpanElement>(null);
  const review = useRef<AbortController | null>(null);
  // The form leaves with a review in flight when the account is withdrawn: the review is
  // dropped and the dialog's other fields are let go.
  useEffect(
    () => () => {
      review.current?.abort();
      onPhase(null);
    },
    [onPhase],
  );
  useEffect(() => {
    if (focusOn === null || phase !== null) return;
    if (focusOn === "review") reviewButton.current?.querySelector("button")?.focus();
    else document.getElementById(`${id}-subject`)?.focus();
    setFocusOn(null);
  }, [focusOn, phase, id]);

  const busy = phase !== null;
  const listed = draft.selection === "listed";
  const itemsText = listed ? draft.container : draft.documents;
  const ids = idsOf(itemsText, listed);
  const idsWrong = idsProblem(ids, listed);
  const generation = limitOf(draft.generation);
  const max = limitOf(draft.maxDocuments);
  const digest = draft.profileDigest.trim().toLowerCase();
  const worker = draft.workerSubject.trim();
  const ref = draft.ref.trim();
  const mirrored = listsReady && draft.access === "mirrored";
  const trust = draft.trust.trim() === "" ? null : limitOf(draft.trust);
  const trustInvalid = mirrored && draft.trust.trim() !== "" && trust === null;
  // A mirrored source lists everything on each pass, so it asks for no changes alone.
  const since = listed && draft.changedSince && !mirrored;
  // Every reader of the namespace reads the copies: the upstream's permissions are declared.
  const rights = mirrored || !declares ? null : draft.upstreamRights || null;
  const mailed = mailFields(mail);
  // The local rules only save a round trip the server would refuse.
  const body: SourceAssignment | null =
    mailed === null ||
    sourceNameProblem(name) ||
    !worker ||
    !reader ||
    !ref ||
    generation === null ||
    max === null ||
    !DIGEST_RE.test(digest) ||
    idsWrong ||
    trustInvalid ||
    (!mirrored && declares && rights === null)
      ? null
      : {
          name: normalisedName(name),
          worker_subject: worker,
          reader,
          ref,
          generation,
          profile_digest: digest,
          selection: draft.selection,
          changed_since: since,
          items: ids.map((item) => ({ id: item })),
          max_documents: max,
          paused: draft.paused,
          ...(owner && draft.ownerWebhook ? { owner_webhook: draft.ownerWebhook } : {}),
          ...(owner && draft.derived ? { derived: true } : {}),
          ...mailed,
          ...(rights ? { upstream_rights: rights } : {}),
          // Left out for everyone in the namespace: a new source reads `namespace` then. A
          // mail source reads `mirrored` when left out, so its `namespace` is sent.
          ...(mirrored
            ? {
                access: "mirrored" as const,
                ...(trust !== null
                  ? { permission_lag_bound_s: trust * (draft.trustUnit === "hours" ? 3600 : 60) }
                  : {}),
              }
            : mail.on
              ? { access: "namespace" as const }
              : {}),
        };
  // A review and a refusal stand only for the request the fields now hold.
  const request = body ? JSON.stringify([namespace, body]) : null;
  const reviewKey = body ? JSON.stringify([namespace, destination?.stamp ?? "", body]) : null;
  const reviewed = shown !== null && shown.key === reviewKey ? shown : null;
  const acked = !!reviewed?.ack && ackedFor === reviewed;
  const saveReady = !!reviewed?.savable && (!reviewed.ack || acked);
  const note = said !== null && said.request === request ? said : null;
  const reviewable = body !== null && destinationReady && !busy;
  const to = destination ? { namespace, title: destination.title } : undefined;

  // A problem shows once its field holds text; a blank field only keeps Review off.
  const subjectWrong = note?.self ? note.words : "";
  const generationWrong = draft.generation !== "" && generation === null ? ASSIGN_WORDS.generationWrong : "";
  const digestWrong = draft.profileDigest !== "" && !DIGEST_RE.test(digest) ? ASSIGN_WORDS.digestNote : "";
  const itemsWrong = itemsText !== "" ? idsWrong : "";
  const limitWrong = draft.maxDocuments !== "" && max === null ? LIMIT_WRONG : "";
  const trustWrong = trustInvalid ? ASSIGN_WORDS.trustWrong : note?.trust ? note.words : "";
  const bounds = reviewed?.bounds ?? null;
  const change = (next: Partial<AssignmentDraft>) => onDraft({ ...draft, ...next });

  const refused = (e: unknown, of: string, saving: boolean) => {
    const mailboxes = mailboxRefusals(e);
    const refusal: ReturnType<typeof refusalOf> = mailboxes
      ? { words: mailboxes.join(" "), dropped: true }
      : refusalOf(e, saving);
    setSaid({ request: of, words: refusal.words, as: "alert", self: refusal.self, trust: refusal.trust });
    if (refusal.dropped) setShown(null);
    if (refusal.self) setFocusOn("subject");
    else if (refusal.dropped) setFocusOn("review");
    return refusal;
  };

  const runReview = async () => {
    if (!body || request === null || reviewKey === null || !reviewable || expired) return;
    const running = new AbortController();
    review.current = running;
    onPhase("reviewing");
    setShown(null);
    setSaid(null);
    try {
      const out = await previewAssignment({ org, namespace }, body, { signal: running.signal });
      if (running.signal.aborted) return;
      const rule = accessRuleWords(out.access_rule, noun);
      // A refused mailbox is not saved: the review names each one and its rule. Nor is a
      // mail source a server a release behind would take as a plain one.
      const refusedMailbox = anyRefused(out.mailboxes);
      const unapplied = mailUnapplied(body, out);
      // Nor one a server that runs the guard but not the sender rules would store with the
      // default rules in place of those sent.
      const sendersMissed = unapplied ? [] : sendersUnapplied(body, out);
      const savable = out.created && rule.stated && !refusedMailbox && !unapplied && !sendersMissed.length;
      setShown({
        key: reviewKey,
        body,
        place: savable && destination ? { title: destination.title, who: destination.who } : null,
        lines: !out.created
          ? [ASSIGN_WORDS.alreadyAssigned(body.name)]
          : !rule.stated
            ? [ASSIGN_WORDS.ruleUnstated]
            : [
                rule.policy,
                ...rule.limits,
                ...copyLines(out),
                ASSIGN_WORDS.named(out.item_count, listed),
                ...mailboxLines(out.mailboxes),
                ...(out.created && out.preview_sha256 ? [MAIL_WORDS.wide(out.readers ?? 0, noun)] : []),
                ...mailTermsLines(out),
                ...(refusedMailbox ? [MAIL_WORDS.refused] : []),
                ...(unapplied ? [MAIL_WORDS.unapplied] : []),
                ...(sendersMissed.length ? [sendersLine(sendersMissed)] : []),
              ],
        savable,
        confirm: out.created ? (out.preview_sha256 ?? "") : "",
        bounds: boundsOf(out),
        // A mirrored source is read per item, so the server stores no acknowledgement for it.
        ack: savable && body.access !== "mirrored" ? ackOf(out) : null,
      });
    } catch (e) {
      if (!running.signal.aborted) refused(e, request, false);
    } finally {
      if (!running.signal.aborted) {
        review.current = null;
        onPhase(null);
      }
    }
  };

  const save = async () => {
    if (!reviewed || !saveReady || request === null || busy || expired) return;
    const sent = reviewed.body;
    // What this save says when it leaves the dialog open.
    let words: string | undefined;
    onPhase("saving");
    setSaid(null);
    try {
      if (destination) {
        // Who can see the destination is read again: the source is assigned only where the
        // audience is the one the review described.
        const audience = await destination.confirm();
        if (!mounted.current) return;
        if (audience.kind !== "same") {
          words =
            audience.kind === "changed"
              ? ASSIGN_WORDS.audienceChanged(destination.title)
              : ASSIGN_WORDS.audienceUnread(destination.title);
          setShown(null);
          setSaid({ request, as: "status", words });
          setFocusOn("review");
          return;
        }
        // Sent from here: until it answers, whether this pick holds a source is not known.
        destination.adding.current = namespace;
      }
      // The reviewed request, never one built again from the fields.
      const out = await assignSource(
        { org, namespace },
        {
          ...sent,
          ...(reviewed.ack ? { collection_wide_ack: reviewed.ack.hash } : {}),
          ...(reviewed.confirm ? { preview_sha256: reviewed.confirm } : {}),
        },
      );
      if (!mounted.current) return;
      const saved = out.name || sent.name;
      // A server a release behind took the mail fields as unknown: the source it made reads
      // its items with no guard, which the admin must hear until they dismiss it.
      const sendersMissed = sendersUnapplied(sent, out);
      if (mailUnapplied(sent, out)) toast(MAIL_WORDS.unappliedSaved(saved), "error", { stays: true });
      // Its threads keep what the default rules keep, which may be more than the admin asked.
      else if (sendersMissed.length) toast(sendersLine(sendersMissed, saved), "error", { stays: true });
      else if (out.created) toast(ASSIGN_WORDS.assigned(saved, sent.worker_subject, sent.paused), "ok");
      // The same assignment was made between the review and the save.
      else toast(out.changed ? ASSIGN_WORDS.assignedMeanwhile(saved) : UNCHANGED, "info");
      onAssigned?.(saved, to, true);
      onOpenChange(false);
    } catch (e) {
      if (!mounted.current) return;
      const refusal = refused(e, request, true);
      words = refusal.words;
      // The answer was lost, so the assignment may be stored: the list is read again.
      if (refusal.lost) onAssigned?.(sent.name, to, false);
    } finally {
      if (destination) destination.adding.current = null;
      if (mounted.current) onPhase(null, words);
    }
  };

  return (
    <>
      <div>
        <TextField
          id={`${id}-subject`}
          label={ASSIGN_WORDS.workerSubject}
          autoComplete="off"
          spellCheck={false}
          value={draft.workerSubject}
          onChange={(value: string) => change({ workerSubject: value })}
          disabled={busy}
          {...described(`${id}-subject-error`, subjectWrong, subjectWrong ? "" : `${id}-subject-note`)}
        />
        {!subjectWrong && <Note id={`${id}-subject-note`}>{ASSIGN_WORDS.workerSubjectNote}</Note>}
      </div>
      <ChoiceGroup
        label={ASSIGN_WORDS.sender}
        value={reader === PUSH_READER ? "push" : "worker"}
        // Back to a worker, the reader is named again and the push values are let go.
        onChange={(value) =>
          change(value === "push" ? PUSH_ASSIGNMENT : { reader: "", profileDigest: "", container: "" })
        }
        disabled={busy}
        options={[
          { value: "worker", label: ASSIGN_WORDS.senderWorker },
          { value: "push", label: ASSIGN_WORDS.senderPush, hint: ASSIGN_WORDS.senderPushHint },
        ]}
      />
      <div>
        <TextField
          label={ASSIGN_WORDS.reader}
          autoComplete="off"
          spellCheck={false}
          value={draft.reader}
          onChange={(value: string) => change({ reader: value })}
          disabled={busy}
          aria-describedby={`${id}-reader-note`}
        />
        <Note id={`${id}-reader-note`}>{ASSIGN_WORDS.readerNote}</Note>
      </div>
      {owner && (
        <>
          <div>
            <Select
              label={ASSIGN_WORDS.ownerWebhook}
              value={draft.ownerWebhook || NO_WEBHOOK}
              onSelect={(value: string) => change({ ownerWebhook: value === NO_WEBHOOK ? "" : value })}
              disabled={busy}
              triggerProps={{ "aria-describedby": `${id}-owner-note` }}
            >
              <Select.Item value={NO_WEBHOOK}>{ASSIGN_WORDS.ownerWebhookNone}</Select.Item>
              {(ownerHooks ?? []).map((h) => (
                <Select.Item key={h.webhook_id} value={h.webhook_id}>
                  {h.url}
                </Select.Item>
              ))}
            </Select>
            <Note id={`${id}-owner-note`}>
              {ownerHooks === null ? ASSIGN_WORDS.ownerWebhooksUnread : ASSIGN_WORDS.ownerWebhookNote}
            </Note>
          </div>
          <div>
            <Checkbox
              label={ASSIGN_WORDS.derived}
              checked={draft.derived}
              onCheckedChange={(on) => change({ derived: on === true })}
              disabled={busy}
              aria-describedby={`${id}-derived-note`}
            />
            <Note id={`${id}-derived-note`}>{ASSIGN_WORDS.derivedNote}</Note>
          </div>
        </>
      )}
      <fieldset aria-describedby={`${id}-host-note`} className="space-y-4">
        <legend className="mb-1.5 block text-xs font-medium text-text-muted">{ASSIGN_WORDS.host}</legend>
        <p id={`${id}-host-note`} className="text-xs text-text-muted">
          {ASSIGN_WORDS.hostNote}
        </p>
        <TextField
          label={ASSIGN_WORDS.ref}
          autoComplete="off"
          spellCheck={false}
          value={draft.ref}
          onChange={(value: string) => change({ ref: value })}
          disabled={busy}
        />
        <NumberField
          label={ASSIGN_WORDS.generation}
          value={draft.generation}
          onChange={(value: string) => change({ generation: value })}
          disabled={busy}
          {...described(`${id}-generation-error`, generationWrong)}
        />
        <div>
          <TextField
            label={ASSIGN_WORDS.digest}
            autoComplete="off"
            spellCheck={false}
            className="font-mono"
            value={draft.profileDigest}
            onChange={(value: string) => change({ profileDigest: value })}
            disabled={busy}
            {...described(`${id}-digest-error`, digestWrong, digestWrong ? "" : `${id}-digest-note`)}
          />
          {!digestWrong && <Note id={`${id}-digest-note`}>{ASSIGN_WORDS.digestNote}</Note>}
        </div>
      </fieldset>
      <ChoiceGroup
        label={ASSIGN_WORDS.selection}
        value={draft.selection}
        onChange={(value) => change({ selection: value })}
        disabled={busy}
        options={[
          { value: "selected", label: ASSIGN_WORDS.selected },
          { value: "listed", label: ASSIGN_WORDS.listed },
        ]}
      />
      <div>
        {listed ? (
          <TextField
            label={ASSIGN_WORDS.items}
            autoComplete="off"
            spellCheck={false}
            value={draft.container}
            onChange={(value: string) => change({ container: value })}
            disabled={busy}
            {...described(`${id}-items-error`, itemsWrong, `${id}-items-note`)}
          />
        ) : (
          <TextAreaField
            label={ASSIGN_WORDS.items}
            rows={4}
            spellCheck={false}
            value={draft.documents}
            onChange={(value: string) => change({ documents: value })}
            disabled={busy}
            {...described(`${id}-items-error`, itemsWrong, `${id}-items-note`)}
          />
        )}
        <Note id={`${id}-items-note`}>{listed ? ASSIGN_WORDS.containerNote : IDS_NOTE}</Note>
      </div>
      <MailSourceFields
        draft={mail}
        onDraft={(next) => {
          // A mail source reads per thread by default: its mailbox's delegates or members.
          if (next.on && !mail.on && listsReady) change({ access: "mirrored" });
          setMail(next);
        }}
        disabled={busy}
        onUpload={onUploadMail}
      />
      <ChoiceGroup
        label={ASSIGN_WORDS.whoReads}
        value={mirrored ? "mirrored" : "namespace"}
        onChange={(value) => change({ access: value })}
        disabled={busy}
        options={[
          { value: "namespace", label: ASSIGN_WORDS.everyone },
          {
            value: "mirrored",
            label: ASSIGN_WORDS.listedPeople,
            unavailable: listsReady ? undefined : listsUnavailable(lists),
          },
        ]}
      />
      {!mirrored && declares && (
        <ChoiceGroup
          label={ASSIGN_WORDS.upstreamRights}
          value={draft.upstreamRights}
          onChange={(value) => change({ upstreamRights: value })}
          disabled={busy}
          description={ASSIGN_WORDS.upstreamRightsNote}
          options={RIGHTS_OPTIONS}
        />
      )}
      {mirrored && (
        <div className="space-y-2">
          <NumberField
            label={ASSIGN_WORDS.trust}
            value={draft.trust}
            onChange={(value: string) => change({ trust: value })}
            disabled={busy}
            {...described(`${id}-trust-error`, trustWrong, trustWrong ? "" : `${id}-trust-note`)}
          />
          <ChoiceGroup
            label={ASSIGN_WORDS.trustUnit}
            inline
            value={draft.trustUnit}
            onChange={(value) => change({ trustUnit: value })}
            disabled={busy}
            options={[
              { value: "hours", label: ASSIGN_WORDS.hours },
              { value: "minutes", label: ASSIGN_WORDS.minutes },
            ]}
          />
          {!trustWrong && (
            <Note id={`${id}-trust-note`}>
              {bounds ? ASSIGN_WORDS.limits(bounds.min, bounds.max, bounds.fallback) : ASSIGN_WORDS.limitsLater}
            </Note>
          )}
        </div>
      )}
      {listed && !mirrored && (
        <div>
          <Checkbox
            label={ASSIGN_WORDS.changedSince}
            checked={draft.changedSince}
            onCheckedChange={(on) => change({ changedSince: on === true })}
            disabled={busy}
            aria-describedby={`${id}-since-note`}
          />
          <Note id={`${id}-since-note`}>{ASSIGN_WORDS.changedSinceNote}</Note>
        </div>
      )}
      <div>
        <NumberField
          label="Document limit"
          value={draft.maxDocuments}
          onChange={(value: string) => change({ maxDocuments: value })}
          disabled={busy}
          {...described(`${id}-limit-error`, limitWrong, `${id}-limit-note`)}
        />
        <Note id={`${id}-limit-note`}>{LIMIT_NOTE}</Note>
      </div>
      <div>
        <Checkbox
          label={ASSIGN_WORDS.paused}
          checked={draft.paused}
          onCheckedChange={(on) => change({ paused: on === true })}
          disabled={busy}
          aria-describedby={`${id}-paused-note`}
        />
        <Note id={`${id}-paused-note`}>{ASSIGN_WORDS.pausedNote}</Note>
      </div>
      {note?.as === "alert" && !note.trust && <ErrorNote>{note.words}</ErrorNote>}
      {/* Mounted before it has text, so the review is announced when it arrives. */}
      <div role="status" className="space-y-1 text-sm">
        {reviewed?.place && (
          <>
            <p className="m-0">
              Destination: <strong>{reviewed.place.title}</strong>
            </p>
            <p className="m-0">{reviewed.place.who}</p>
            <p className="m-0">{ASSIGN_WORDS.ofThePeople(reviewed.place.title)}</p>
          </>
        )}
        {reviewed?.lines.map((line) => (
          <p key={line} className="m-0">
            {line}
          </p>
        ))}
        {note?.as === "status" && <p className="m-0">{note.words}</p>}
      </div>
      {reviewed?.ack && (
        <AcknowledgementPanel
          exposure={reviewed.ack.exposure}
          readerCount={reviewed.ack.readerCount}
          noun={noun}
          checked={acked}
          onChange={(v) => setAckedFor(v ? reviewed : null)}
          disabled={busy}
        />
      )}
      {footer &&
        createPortal(
          <>
            <span ref={reviewButton} className="contents">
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
            </span>
            <Unavailable reason={expired ? SIGN_IN : null}>
              <Button
                type="primary"
                htmlType="button"
                loading={phase === "saving"}
                disabled={!saveReady || busy}
                onClick={() => void save()}
              >
                Save
              </Button>
            </Unavailable>
          </>,
          footer,
        )}
    </>
  );
}
