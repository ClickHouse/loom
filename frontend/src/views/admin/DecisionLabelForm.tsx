// One sampled document labelled with its decisions, by references only: each decision is
// a row ("Decision 1" to "Decision n", sent as `d1` to `dn` in row order) of spans where
// the document states it, who decided it, who carries it out, its due date and where
// another document of the set states it too. Every mark has a visible control, so the
// keyboard alone labels: a turn's own buttons mark the whole turn (a person's whole turn
// is its speaker), and **Mark text** opens a turn's text, or a paragraph of a document
// without turns, where a selection becomes a span in code points. The labeller sees no
// mined decision: the form reads the item and its document only. The draft outlives
// every refusal, and leaving with unsaved edits asks first.
import { type ReactNode, useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { getKnowledge, type HiddenPassage } from "../../api/knowledge";
import {
  decisionLabel,
  type GoldDecision,
  type LabelItem,
  type LabelPointer,
  type LabelSpan,
} from "../../api/decisionStrata";
import { confirmAction } from "../../components/ConfirmDialog";
import { HiddenMarked } from "../../components/docs/DocumentText";
import { TableSkeleton } from "../../components/Skeleton";
import { toast, toastError } from "../../components/Toast";
import { Alert, SectionHeading, Unavailable } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import {
  changedPointers,
  type CodePointSpan,
  codePoints,
  codePointSpan,
  decisionRef,
  labelProblems,
  linesByRow,
  type Paragraph,
  paragraphs,
} from "../../lib/decisionSpans";
import { LABELLING_ABSENT } from "../../lib/decisionStrataWords";
import { codePointSlice } from "../../lib/discussion";
import { errorLine, isRolloutIncomplete, ROLLOUT_LINE } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";
import { truncate } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import type { CollectionScope } from "../../lib/suitesPlace";
import { useLeaveGuard } from "../../lib/useLeaveGuard";

export const SELECT_FIRST = "Select text first.";
export const STALE =
  "Your saved label changed in another tab or window. Reload it to see it; your edits stay here until you leave.";
export const CHANGED =
  "This document changed after you labelled it, so your label no longer counts. Give the set back or keep it to read.";
export const CLOSED = "An admin closed this sample. Your saved labels stay in its report.";
export const LOST = "This item is no longer yours.";
export const ADJUDICATOR_SEAT = "You hold this set to adjudicate; its two labellers label this document.";
export const BOTH_IN =
  "Both labels of this document are in, so yours no longer changes. If they disagree, the set's adjudicator settles it.";
const MOVED = "This document changed since it was read. Read it again to label it.";
export const REPINNED = "A document this label names changed since it was read. Read it again to label it.";
export const MARK_AGAIN =
  "Some marks were made before their document changed. Remove them and mark their passages again to save the label.";

/** Asks before unsaved edits to a label are dropped; true to drop them. */
export const confirmLeave = () =>
  confirmAction({
    title: "Leave without saving?",
    message: "Your edits to this label are lost.",
    confirmLabel: "Leave",
    cancelLabel: "Keep editing",
    danger: true,
  });

/** A span of the draft, with the revision of the text it was marked in: the label names
 *  that revision as the one its document was read at. */
type Mark = LabelSpan & { revision: number };

/** A pointer of the draft, with the revision of the other document's text it was marked in. */
type PointerMark = LabelPointer & { revision: number };

/** One decision of the draft. */
interface Row {
  support: Mark[];
  maker: Mark | null;
  owner: Mark | null;
  /** A calendar date (`YYYY-MM-DD`), or '' for none. */
  due: string;
  sameAs: PointerMark[];
}

const EMPTY_ROW: Row = { support: [], maker: null, owner: null, due: "", sameAs: [] };

/** A saved label as the draft: its spans marked at `revision`, the item's, and each pointer
 *  at `revisionOf` the document it names. */
const rowsOf = (label: GoldDecision[], revision: number, revisionOf: (itemId: string) => number): Row[] =>
  label.map((d) => {
    const mark = (span: LabelSpan): Mark => ({ ...span, revision });
    return {
      support: d.support.map(mark),
      maker: d.maker ? mark(d.maker) : null,
      owner: d.owner ? mark(d.owner) : null,
      due: d.due ?? "",
      sameAs: (d.same_as ?? []).map((p) => ({ ...p, revision: revisionOf(p.item_id) })),
    };
  });

/** A span as the label sends it. */
const spanOf = ({ turn, start, end }: LabelSpan): LabelSpan => ({ turn, start, end });

/** The draft as the label it sends: `d1` to `dn` in row order. */
const decisionsOf = (rows: Row[]): GoldDecision[] =>
  rows.map((r, i) => ({
    ref: decisionRef(i),
    support: r.support.map(spanOf),
    ...(r.maker ? { maker: spanOf(r.maker) } : {}),
    ...(r.owner ? { owner: spanOf(r.owner) } : {}),
    ...(r.due ? { due: r.due } : {}),
    same_as: r.sameAs.map(({ item_id, span }) => ({ item_id, span })),
  }));

const sameSpan = (a: LabelSpan, b: LabelSpan) => a.turn === b.turn && a.start === b.start && a.end === b.end;

/** `marks` with `mark`, in place of the one `same` finds (the same span marked in an
 *  earlier text), else after them. */
function withMark<M>(marks: M[], mark: M, same: (m: M) => boolean): M[] {
  return marks.some(same) ? marks.map((m) => (same(m) ? mark : m)) : [...marks, mark];
}

/** Where the form says the original hid some of a document's text. */
export const HIDDEN_LINE = "Dimmed text was hidden in the original; agents don't read the struck-through parts.";

/** A turn of a document, by its number in the document's turn map (from 1), with its own
 *  text and the passages the original hid in it, in code points of that text. */
interface TurnText {
  n: number;
  speaker: string;
  text: string;
  hidden: HiddenPassage[];
}

/** A paragraph of a document without turns, with the passages the original hid in it, in
 *  code points of its text. */
interface ParagraphText extends Paragraph {
  hidden: HiddenPassage[];
}

/** A document as the form marks it: its turns, or its paragraphs when it has none, and
 *  whether the original hid any of its text. */
interface ItemText {
  revision: number;
  turns: TurnText[] | null;
  paragraphs: ParagraphText[];
  hides: boolean;
}

/** The document of `item` as the server counts a label's spans in it: every page of its
 *  stored turns, each turn's text cut by its code-point range from the whole stored text,
 *  hidden passages included (a person's read); or, without turns, the text a read serves,
 *  without the passages agents don't read. Each turn and paragraph carries the hidden
 *  passages within it, which the form marks as the document's text does. */
async function readText(scope: CollectionScope, item: LabelItem, signal: AbortSignal): Promise<ItemText> {
  const at = { org: scope.org, namespace: item.namespace };
  const read = { includeHidden: true, includeTurns: true, signal };
  const stored = await getKnowledge(at, item.source_uri, read);
  const turns = [...(stored.discussion?.turns ?? [])];
  // Each later page is its turns alone: the first read holds the text and its hidden passages.
  for (let cursor = stored.discussion?.next_turns_cursor ?? null; cursor; ) {
    const page = await getKnowledge(at, item.source_uri, { ...read, turnsCursor: cursor, fields: ["discussion"] });
    turns.push(...(page.discussion?.turns ?? []));
    cursor = page.discussion?.next_turns_cursor ?? null;
  }
  // Without turns a span counts the text a read serves: the stored text, unless it leaves
  // out a passage agents don't read.
  const doc =
    turns.length === 0 && stored.hidden_passages?.some((p) => p.excluded)
      ? await getKnowledge(at, item.source_uri, { signal })
      : stored;
  const content = doc.content ?? "";
  const hidden = doc.hidden_passages ?? [];
  // The hidden passages within code points [start, end) of the text, counted from `start`.
  const hiddenIn = (start: number, end: number): HiddenPassage[] =>
    hidden.flatMap((p) =>
      p.start < end && p.end > start
        ? [{ ...p, start: Math.max(p.start, start) - start, end: Math.min(p.end, end) - start }]
        : [],
    );
  return {
    revision: doc.revision ?? 0,
    turns: turns.length
      ? turns.map((t) => ({
          n: t.turn_id,
          speaker: t.speaker,
          text: codePointSlice(content, t.char_start, t.char_end),
          hidden: hiddenIn(t.char_start, t.char_end),
        }))
      : null,
    paragraphs: turns.length
      ? []
      : paragraphs(content).map((p) => ({ ...p, hidden: hiddenIn(p.start, p.start + codePoints(p.text)) })),
    hides: hidden.length > 0,
  };
}

/** What a span marks, in words: a whole turn (its speaker, for a person), characters of a
 *  turn, or characters of a document without turns. */
export function spanWords(span: LabelSpan, person = false): string {
  if (span.start < 0)
    return span.turn ? (person ? `Turn ${span.turn}'s speaker` : `Turn ${span.turn}`) : "The whole text";
  const chars = `characters ${span.start}–${span.end}`;
  return span.turn ? `Turn ${span.turn}, ${chars}` : `Characters ${span.start}–${span.end}`;
}

/** The words a span of `text` covers, for the reader to check the span against: none for
 *  a span marked in another revision, whose characters may now be other words. */
function excerpt(text: ItemText | null, span: LabelSpan, revision: number): string {
  if (!text || text.revision !== revision || span.start < 0) return "";
  if (span.turn === 0) {
    // The last paragraph that starts at or before the span holds it.
    let p: Paragraph | undefined;
    for (const x of text.paragraphs) if (x.start <= span.start) p = x;
    return p ? truncate(codePointSlice(p.text, span.start - p.start, span.end - p.start), 80) : "";
  }
  const turn = text.turns?.find((t) => t.n === span.turn);
  return turn ? truncate(codePointSlice(turn.text, span.start, span.end), 80) : "";
}

/** A label read only: each decision's spans, people, due date and pointers. */
export function LabelSummary({ label, title }: { label: GoldDecision[]; title: string }) {
  return (
    <section className="space-y-1 rounded border border-border p-3 text-sm" aria-label={title}>
      <h4 className="m-0 text-sm font-semibold">{title}</h4>
      {label.length === 0 ? (
        <p className="m-0 text-text-muted">No decision.</p>
      ) : (
        <ol className="m-0 list-decimal space-y-1 pl-5">
          {label.map((d) => (
            <li key={d.ref}>
              Supported by {d.support.map((s) => spanWords(s)).join("; ")}
              {d.maker ? `. Decided by ${spanWords(d.maker, true)}` : ""}
              {d.owner ? `. Owner: ${spanWords(d.owner, true)}` : ""}
              {d.due ? `. Due ${d.due}` : ""}
              {d.same_as.length
                ? `. Same decision in ${d.same_as.length} other document${d.same_as.length === 1 ? "" : "s"}`
                : ""}
              .
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

/** A turn's or a paragraph's text in a read-only text area, where Shift with the arrow
 *  keys, or a pointer, selects; each action under it takes the selection as a span of
 *  `turn` counted from `base`, marked at `revision`, and is unavailable until something is
 *  selected. */
function MarkText({
  label,
  text,
  turn,
  base,
  revision,
  actions,
}: {
  label: string;
  text: string;
  turn: number;
  base: number;
  revision: number;
  actions: { label: string; run: (mark: Mark) => void }[];
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const [selected, setSelected] = useState<CodePointSpan | null>(null);
  const read = () => {
    const el = ref.current;
    if (!el) return;
    const { selectionStart: from, selectionEnd: to } = el;
    setSelected(from === to ? null : codePointSpan(text, from, to, base));
  };
  return (
    <div className="mt-2 space-y-2">
      <TextAreaField
        ref={ref}
        label={label}
        value={text}
        readOnly
        rows={Math.min(8, Math.max(2, Math.ceil(text.length / 80)))}
        onChange={() => {}}
        onSelect={read}
        onKeyUp={read}
        onMouseUp={read}
      />
      <div className="flex flex-wrap gap-2">
        {actions.map((a) => (
          <Unavailable key={a.label} reason={selected ? null : SELECT_FIRST}>
            <Button
              type="secondary"
              htmlType="button"
              onClick={() => selected && a.run({ turn, start: selected.start, end: selected.end, revision })}
            >
              {a.label}
            </Button>
          </Unavailable>
        ))}
      </div>
    </div>
  );
}

/** A document's turns, or its paragraphs, each with its controls (`turnActions` for a
 *  whole turn, `markActions` under its text) and its **Mark text**, which mark at the
 *  text's revision. Text the original hid is dimmed as the document's text dims it, under
 *  a line that says so. */
function Passages({
  name,
  text,
  turnActions,
  markActions,
}: {
  /** What the passages' groups are named after: the item, to tell two documents apart. */
  name: string;
  text: ItemText;
  turnActions: { label: string; run: (mark: Mark) => void }[];
  markActions: { label: string; run: (mark: Mark) => void }[];
}) {
  const [open, setOpen] = useState<string | null>(null);
  const passage = (
    key: string,
    heading: string,
    { text: body, hidden }: TurnText | ParagraphText,
    turn: number,
    base: number,
    wholeActions: boolean,
  ) => (
    <li key={key}>
      <fieldset className="m-0 min-w-0 rounded border border-border p-2">
        <legend className="float-left w-full p-0 text-xs text-text-muted">{heading}</legend>
        <p className="m-0 mt-1 text-sm whitespace-pre-wrap [overflow-wrap:anywhere]">
          <HiddenMarked text={body} passages={hidden} />
        </p>
        <div className="mt-2 flex flex-wrap gap-2">
          {wholeActions &&
            turnActions.map((a) => (
              <Button
                key={a.label}
                type="secondary"
                htmlType="button"
                onClick={() => a.run({ turn, start: -1, end: -1, revision: text.revision })}
              >
                {a.label}
              </Button>
            ))}
          <Button
            type="empty"
            htmlType="button"
            aria-expanded={open === key}
            onClick={() => setOpen(open === key ? null : key)}
          >
            Mark text
          </Button>
        </div>
        {open === key && (
          // A new text drops the selection made in the old one.
          <MarkText
            key={text.revision}
            label={`Text of ${heading.charAt(0).toLowerCase()}${heading.slice(1)}`}
            text={body}
            turn={turn}
            base={base}
            revision={text.revision}
            actions={markActions}
          />
        )}
      </fieldset>
    </li>
  );
  return (
    <>
      {text.hides && <p className="m-0 text-xs text-text-muted">{HIDDEN_LINE}</p>}
      <ol className="m-0 list-none space-y-2 p-0" aria-label={name}>
        {text.turns
          ? text.turns.map((t) =>
              passage(`t${t.n}`, `Turn ${t.n} · ${t.speaker || "Unknown speaker"}`, t, t.n, 0, true),
            )
          : text.paragraphs.map((p, i) => passage(`p${i}`, `Paragraph ${i + 1}`, p, 0, p.start, false))}
      </ol>
    </>
  );
}

/** The draft's marks made in an older text of their document than the one the form read
 *  last (`ownAt` for its own, `textAt` for the others), worded on their rows: the
 *  characters they count may now be others, so each is removed and its passage marked
 *  again before the label is sent. A new mark replaces an old one only at the same
 *  characters, so one whose passage moved stays until it is removed. */
function staleMarks(
  rows: Row[],
  ownAt: number,
  textAt: Record<string, number>,
  name: (itemId: string) => string,
): Map<number, string[]> {
  const byRow = new Map<number, string[]>();
  rows.forEach((r, i) => {
    const older = (m: Mark | null): m is Mark => m !== null && m.revision !== ownAt;
    const lines = [
      ...r.support.filter(older).map((m) => spanWords(m)),
      ...[r.maker, r.owner].filter(older).map((m) => spanWords(m, true)),
    ].map((words) => `${words} (marked before this document changed): remove it and mark the passage again.`);
    for (const p of r.sameAs)
      if (p.revision !== (textAt[p.item_id] ?? p.revision))
        lines.push(
          `${spanWords(p.span)} of ${name(p.item_id)} (marked before that document changed): remove it, then pick the document under Same decision as… and mark the passage again.`,
        );
    if (lines.length > 0)
      byRow.set(
        i,
        lines.map((line) => `Decision ${i + 1}: ${line}`),
      );
  });
  return byRow;
}

/** A refusal the form keeps on screen beside the draft. `repinned`: a document the label
 *  names changed since it was read; `seat`: a write the caller's seat in the set does not
 *  allow, on an item it still holds; `both`: the other labeller's label came in first. */
type Refusal =
  | { kind: "invalid"; byRow: Map<number, string[]>; other: string[] }
  | { kind: "seat"; line: string }
  | { kind: "stale" | "changed" | "repinned" | "both" | "closed" | "lost" | "rollout" };

/** Where a labeller's item stands once both labels of it are in. */
const BOTH_IN_STATES: ReadonlySet<string> = new Set(["agreed", "needs_adjudication", "adjudicated"]);

interface Read {
  item: LabelItem;
  text: ItemText;
}

/** The form for `item`, one of the claimed set `set`. `onChanged` reads the list again (a
 *  save, an item lost); `onGiveBack` asks, then releases the whole set; `onDirty` says
 *  whether the draft holds unsaved edits, so the page asks before it drops the form. */
export function DecisionLabelForm({
  scope,
  taskId,
  item,
  set,
  onChanged,
  onGiveBack,
  onClose,
  onDirty,
}: {
  scope: CollectionScope;
  taskId: string;
  item: LabelItem;
  set: LabelItem[];
  onChanged: () => void;
  onGiveBack: () => void;
  onClose: () => void;
  onDirty: (dirty: boolean) => void;
}) {
  const [again, setAgain] = useState(0);
  const [read, setRead] = useState<Read | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [rows, setRows] = useState<Row[]>([]);
  const [editing, setEditing] = useState(0);
  const [version, setVersion] = useState(0);
  const [dirty, setDirtyState] = useState(false);
  // Whether the draft holds unsaved edits now, for a read whose answer lands after an edit.
  const dirtyNow = useRef(false);
  const setDirty = (value: boolean) => {
    dirtyNow.current = value;
    setDirtyState(value);
  };
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  // The saved label a Reload after a stale save read, shown beside the draft.
  const [saved, setSaved] = useState<GoldDecision[] | null>(null);
  // The latest revision the form knows of each other document of the set: the text it read
  // of it, or the pin an `item_changed` refusal named. A pointer marked in an older text is
  // marked again before the label is sent.
  const [textAt, setTextAt] = useState<Record<string, number>>({});
  const knowAt = (revisions: Record<string, number>) =>
    setTextAt((held) => {
      const next = { ...held };
      for (const [itemId, revision] of Object.entries(revisions)) next[itemId] = Math.max(next[itemId] ?? 0, revision);
      return next;
    });
  // The other document of the set the same-decision pointers go to, and its text.
  const [target, setTarget] = useState<string | null>(null);
  const [targetText, setTargetText] = useState<ItemText | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      setFailure(null);
      try {
        const [answer, text] = await Promise.all([
          decisionLabel(scope, "get", { taskId, itemId: item.item_id, signal }),
          readText(scope, item, signal),
        ]);
        if (!live()) return;
        const got = answer.items[0];
        if (!got) throw new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", detail: { reason: "not_assigned" } });
        setRead({ item: got, text });
        setVersion(got.label_version);
        const listed = (itemId: string) => set.find((i) => i.item_id === itemId)?.revision ?? 0;
        setRows((held) => (dirtyNow.current ? held : rowsOf(got.label, got.revision, listed)));
        // Read again at the revision the server pinned: the label may be sent again.
        setRefusal((held) => (held?.kind === "repinned" ? null : held));
      } catch (e) {
        if (!live()) return;
        if (e instanceof ApiError && e.detail.reason === "not_assigned") {
          setRefusal({ kind: "lost" });
          onChanged();
        }
        setFailure(e);
      }
    },
    [scope.org, scope.namespace, taskId, item.item_id, again],
  );
  useAbortableEffect(
    async (signal, live) => {
      setTargetText(null);
      const other = set.find((i) => i.item_id === target);
      if (!other) return;
      try {
        const text = await readText(scope, other, signal);
        if (!live()) return;
        setTargetText(text);
        knowAt({ [other.item_id]: text.revision });
      } catch (e) {
        if (live()) toastError("Couldn't read the other document", e, { read: true });
      }
    },
    [scope.org, target, again],
  );

  useLeaveGuard(dirty, confirmLeave);
  // The page asks too before it drops the form: another document opened, another tab.
  useEffect(() => {
    if (!dirty) return;
    onDirty(true);
    return () => onDirty(false);
  }, [dirty, onDirty]);

  /** `change` applied to the decision marks go to, made first when there is none. */
  const edit = (change: (row: Row) => Row) => {
    setRows((held) => {
      const at = held.length === 0 ? 0 : Math.min(editing, held.length - 1);
      const base = held.length === 0 ? [EMPTY_ROW] : held;
      return base.map((r, i) => (i === at ? change(r) : r));
    });
    setDirty(true);
  };
  const addSupport = (mark: Mark) =>
    edit((r) => ({ ...r, support: withMark(r.support, mark, (s) => sameSpan(s, mark)) }));
  const setMaker = (mark: Mark) => edit((r) => ({ ...r, maker: mark }));
  const setOwner = (mark: Mark) => edit((r) => ({ ...r, owner: mark }));
  const addPointer = (mark: Mark) =>
    target &&
    edit((r) => ({
      ...r,
      sameAs: withMark(
        r.sameAs,
        { item_id: target, span: spanOf(mark), revision: mark.revision },
        (p) => p.item_id === target && sameSpan(p.span, mark),
      ),
    }));
  const changeRow = (at: number, change: (row: Row) => Row) => {
    setRows((held) => held.map((r, i) => (i === at ? change(r) : r)));
    setDirty(true);
  };
  const addRow = () => {
    setRows((held) => [...held, EMPTY_ROW]);
    setEditing(rows.length);
    setDirty(true);
  };
  const removeRow = (at: number) => {
    setRows((held) => held.filter((_, i) => i !== at));
    setEditing((e) => (e >= at && e > 0 ? e - 1 : e));
    setDirty(true);
  };

  const adjudicating = (read?.item.other_labels.length ?? 0) > 0;
  const drifted = read?.item.state === "drifted";
  const bothIn = !!read && !adjudicating && BOTH_IN_STATES.has(read.item.state);
  const moved = !!read && !drifted && read.text.revision !== read.item.revision;
  const name = (itemId: string) => set.find((i) => i.item_id === itemId)?.source_uri ?? itemId;
  const stale = read ? staleMarks(rows, read.text.revision, textAt, name) : new Map<number, string[]>();
  const kind = refusal?.kind;
  const writeShut = kind === "closed" ? CLOSED : kind === "lost" ? LOST : null;
  const seatShut = refusal?.kind === "seat" ? refusal.line : null;
  // Why Save is unavailable: the first of these that holds, after a refusal of every write
  // or of the caller's seat.
  const saveShuts: [boolean, string][] = [
    [kind === "changed" || drifted, CHANGED],
    [kind === "both" || bothIn, BOTH_IN],
    [kind === "repinned", REPINNED],
    [moved, MOVED],
    [stale.size > 0, MARK_AGAIN],
  ];
  const saveShut = writeShut ?? seatShut ?? saveShuts.find(([holds]) => holds)?.[1] ?? null;

  /** The revision each document the draft is read from was read at: the text of the form's
   *  own, `ownAt`, and the text each pointer was marked in. */
  const revisionsOf = (ownAt: number): Record<string, number> => ({
    ...Object.fromEntries(rows.flatMap((r) => r.sameAs.map((p) => [p.item_id, p.revision]))),
    [item.item_id]: ownAt,
  });

  const save = async () => {
    if (read === null) return;
    // A row the label's shape refuses lands on its row, unsent.
    const problems = labelProblems(rows);
    if (problems) {
      setRefusal({ kind: "invalid", ...problems });
      return;
    }
    setBusy(true);
    try {
      const answer = await decisionLabel(scope, adjudicating ? "adjudicate" : "label", {
        taskId,
        itemId: item.item_id,
        decisions: decisionsOf(rows),
        revisions: revisionsOf(read.text.revision),
        ifVersion: version,
      });
      const got = answer.items[0];
      if (got) {
        setVersion(got.label_version);
        setRead((held) => (held ? { ...held, item: got } : held));
      }
      setDirty(false);
      setRefusal(null);
      setSaved(null);
      toast(adjudicating ? "Adjudication saved." : "Label saved.");
      onChanged();
    } catch (e) {
      const detail: Record<string, unknown> = e instanceof ApiError ? e.detail : {};
      const reason = detail.reason;
      if (reason === "invalid_labels" && Array.isArray(detail.lines)) {
        setRefusal({ kind: "invalid", ...linesByRow(detail.lines.map(String), rows.length) });
      } else if (reason === "stale") setRefusal({ kind: "stale" });
      // With `revisions`, a document the label names is pinned at another revision than the
      // one it was read at; with `items`, a pointer names a document that drifted; with
      // neither, the item itself drifted after it was labelled.
      else if (reason === "item_changed" && detail.revisions) {
        knowAt(detail.revisions as Record<string, number>);
        setRefusal({ kind: "repinned" });
      } else if (reason === "item_changed" && Array.isArray(detail.items)) {
        setRefusal({ kind: "invalid", ...changedPointers(rows, detail.items.map(String), name) });
      } else if (reason === "item_changed") setRefusal({ kind: "changed" });
      else if (reason === "both_labelled") setRefusal({ kind: "both" });
      else if (reason === "task_closed") setRefusal({ kind: "closed" });
      else if (reason === "not_assigned") {
        // A set's third holder labelling an item not in dispute is refused so too, and still
        // holds it: a `get` tells that refusal from an item lost. The form adjudicates only
        // as that third holder, so a refused adjudication is a seat the server words.
        const held = await decisionLabel(scope, "get", { taskId, itemId: item.item_id }).then(
          (answer) => answer.items.length > 0,
          () => false,
        );
        const seat = adjudicating ? errorLine(e) : ADJUDICATOR_SEAT;
        setRefusal(held ? { kind: "seat", line: seat } : { kind: "lost" });
        if (!held) onChanged();
      } else if (isRolloutIncomplete(e)) setRefusal({ kind: "rollout" });
      else toastError(adjudicating ? "Couldn't save the adjudication" : "Couldn't save the label", e);
    } finally {
      setBusy(false);
    }
  };

  /** Reads the saved label after a stale save: shown beside the draft, its version taken,
   *  so the next Save replaces it with the draft. */
  const reloadSaved = async () => {
    try {
      const answer = await decisionLabel(scope, "get", { taskId, itemId: item.item_id });
      const got = answer.items[0];
      if (!got) return;
      setSaved(got.label);
      setVersion(got.label_version);
      setRefusal(null);
    } catch (e) {
      if (e instanceof ApiError && e.detail.reason === "not_assigned") {
        setRefusal({ kind: "lost" });
        onChanged();
      } else toastError("Couldn't read the saved label", e, { read: true });
    }
  };

  const readAgain = () => setAgain((n) => n + 1);
  const close = async () => {
    if (dirty && !(await confirmLeave())) return;
    setDirty(false);
    onClose();
  };

  const heading = (
    <SectionHeading
      label={item.source_uri}
      level={3}
      caption={adjudicating ? "Adjudicate the two labels below." : "Label the decisions this document states."}
      actions={
        <Button type="secondary" htmlType="button" onClick={() => void close()}>
          Close
        </Button>
      }
    />
  );
  if (failure !== null && read === null) {
    return (
      <section className="space-y-3 rounded border border-border p-3" aria-label={item.source_uri}>
        {heading}
        {kind === "lost" ? (
          <p className="m-0 text-sm text-text-muted">{LOST}</p>
        ) : isOpAbsent(failure) ? (
          <p className="m-0 text-sm text-text-muted">{LABELLING_ABSENT}</p>
        ) : (
          <ListState kind="error" things="the document" error={failure} onRetry={readAgain} />
        )}
      </section>
    );
  }
  if (read === null)
    return (
      <section className="space-y-3 rounded border border-border p-3" aria-label={item.source_uri}>
        {heading}
        <TableSkeleton label="Loading the document" />
      </section>
    );

  const others = set.filter((i) => i.item_id !== item.item_id);
  const invalid = refusal?.kind === "invalid" ? refusal : null;
  const rowErrors = (row: number) => [...(invalid?.byRow.get(row) ?? []), ...(stale.get(row) ?? [])];
  const line: ReactNode =
    kind === "stale" ? (
      <div className="flex flex-wrap items-center gap-2">
        <Alert role="alert" state="warning" text={STALE} />
        <Button type="secondary" htmlType="button" onClick={() => void reloadSaved()}>
          Reload
        </Button>
      </div>
    ) : kind === "rollout" ? (
      <Alert role="alert" state="warning" text={ROLLOUT_LINE} />
    ) : invalid && invalid.other.length > 0 ? (
      <Alert role="alert" state="danger" text={invalid.other.join(" ")} />
    ) : invalid ? (
      <Alert role="alert" state="danger" text="The label was not saved: see the decisions below." />
    ) : saveShut ? (
      <Alert role={kind ? "alert" : "status"} state="warning" text={saveShut} />
    ) : null;

  return (
    <section className="space-y-4 rounded border border-border p-3" aria-label={item.source_uri}>
      {heading}
      {failure !== null && kind !== "lost" && (
        <div className="flex flex-wrap items-center gap-2">
          <Alert
            role="alert"
            state="danger"
            text={`Couldn't read the document again: ${errorLine(failure, { read: true })}`}
          />
          <Button type="secondary" htmlType="button" onClick={readAgain}>
            Retry
          </Button>
        </div>
      )}
      {line}
      {(moved || kind === "repinned") && (
        <Button type="secondary" htmlType="button" onClick={readAgain}>
          Read it again
        </Button>
      )}
      {(adjudicating || saved) && (
        <div className="grid gap-3 md:grid-cols-2">
          {read.item.other_labels.map((label, i) => (
            <LabelSummary key={i} label={label} title={`Label ${i + 1}`} />
          ))}
          {saved && <LabelSummary label={saved} title="Your saved label" />}
        </div>
      )}
      <div className="grid gap-4 lg:grid-cols-2">
        <div className="space-y-3">
          <Passages
            name={`Passages of ${item.source_uri}`}
            text={read.text}
            turnActions={[
              { label: "Supports", run: addSupport },
              { label: "Decided by this speaker", run: setMaker },
              { label: "Owner is this speaker", run: setOwner },
            ]}
            markActions={[
              { label: "Add as support", run: addSupport },
              { label: "Set as decision maker", run: setMaker },
              { label: "Set as owner", run: setOwner },
            ]}
          />
          {others.length > 0 && (
            <div className="space-y-2">
              <Select
                label="Same decision as…"
                value={target ?? "-"}
                onSelect={(value) => setTarget(value === "-" ? null : value)}
              >
                <Select.Item value="-">No other document</Select.Item>
                {others.map((o) => (
                  <Select.Item key={o.item_id} value={o.item_id}>
                    {o.source_uri}
                  </Select.Item>
                ))}
              </Select>
              {target &&
                (targetText ? (
                  <Passages
                    name={`Passages of ${name(target)}`}
                    text={targetText}
                    turnActions={[{ label: "Same decision here", run: addPointer }]}
                    markActions={[{ label: "Same decision here", run: addPointer }]}
                  />
                ) : (
                  <TableSkeleton label="Loading the other document" />
                ))}
            </div>
          )}
        </div>
        <div className="space-y-3">
          {rows.length === 0 && (
            <p className="m-0 text-sm text-text-muted">
              No decision yet. Mark a passage, or add a decision, for each decision this document states.
            </p>
          )}
          {rows.map((row, i) => (
            <fieldset key={i} className="m-0 min-w-0 space-y-2 rounded border border-border p-2">
              <legend className="px-1 text-sm font-semibold">{`Decision ${i + 1}`}</legend>
              <div className="flex flex-wrap gap-2">
                <Button
                  type={editing === i ? "primary" : "secondary"}
                  htmlType="button"
                  aria-pressed={editing === i}
                  onClick={() => setEditing(i)}
                >
                  Marks go here
                </Button>
                <Button type="empty" htmlType="button" onClick={() => removeRow(i)}>
                  Remove decision
                </Button>
              </div>
              <Marks
                title="Supported by"
                spans={row.support.map((s, k) => ({
                  key: `s${k}`,
                  words: spanWords(s),
                  quote: excerpt(read.text, s, s.revision),
                  remove: () => changeRow(i, (r) => ({ ...r, support: r.support.filter((_, j) => j !== k) })),
                }))}
              />
              <Marks
                title="Decided by"
                spans={
                  row.maker
                    ? [
                        {
                          key: "m",
                          words: spanWords(row.maker, true),
                          quote: excerpt(read.text, row.maker, row.maker.revision),
                          remove: () => changeRow(i, (r) => ({ ...r, maker: null })),
                        },
                      ]
                    : []
                }
              />
              <Marks
                title="Owner"
                spans={
                  row.owner
                    ? [
                        {
                          key: "o",
                          words: spanWords(row.owner, true),
                          quote: excerpt(read.text, row.owner, row.owner.revision),
                          remove: () => changeRow(i, (r) => ({ ...r, owner: null })),
                        },
                      ]
                    : []
                }
              />
              <label className="flex items-center gap-1.5 text-sm">
                <span className="text-text-muted">Due date</span>
                <input
                  type="date"
                  value={row.due}
                  onChange={(e) => changeRow(i, (r) => ({ ...r, due: e.target.value }))}
                />
              </label>
              <Marks
                title="Same decision in"
                spans={row.sameAs.map((p, k) => ({
                  key: `p${k}`,
                  words: `${name(p.item_id)}: ${spanWords(p.span)}`,
                  quote: p.item_id === target ? excerpt(targetText, p.span, p.revision) : "",
                  remove: () => changeRow(i, (r) => ({ ...r, sameAs: r.sameAs.filter((_, j) => j !== k) })),
                }))}
              />
              {rowErrors(i).map((error) => (
                <p key={error} className="m-0 text-xs text-danger">
                  {error}
                </p>
              ))}
            </fieldset>
          ))}
          <div className="flex flex-wrap gap-2">
            <Button type="secondary" htmlType="button" iconLeft="plus" onClick={addRow}>
              Add decision
            </Button>
            <Unavailable reason={saveShut}>
              <Button type="primary" htmlType="button" loading={busy} onClick={() => void save()}>
                {adjudicating ? "Adjudicate" : "Save"}
              </Button>
            </Unavailable>
            <Unavailable reason={writeShut}>
              <Button type="secondary" htmlType="button" onClick={onGiveBack}>
                Give back
              </Button>
            </Unavailable>
          </div>
        </div>
      </div>
    </section>
  );
}

/** One kind of mark of a decision: each span in words, with the words it covers and its
 *  Remove; "None" when it has none. */
function Marks({
  title,
  spans,
}: {
  title: string;
  spans: { key: string; words: string; quote: string; remove: () => void }[];
}) {
  return (
    <div className="text-sm">
      <span className="text-text-muted">{title}: </span>
      {spans.length === 0 ? (
        <span className="text-text-muted">None</span>
      ) : (
        <ul className="m-0 list-none space-y-1 p-0">
          {spans.map((s) => (
            <li key={s.key} className="flex flex-wrap items-center gap-2">
              <span>{s.words}</span>
              {s.quote && <q className="text-text-muted [overflow-wrap:anywhere]">{s.quote}</q>}
              <Button type="empty" htmlType="button" onClick={s.remove} aria-label={`Remove ${s.words}`}>
                Remove
              </Button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
