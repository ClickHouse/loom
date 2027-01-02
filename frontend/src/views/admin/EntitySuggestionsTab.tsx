import { useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  entityDecide,
  listEntityKinds,
  listEntitySuggestions,
  type DecideAnswer,
  type DecideInput,
  type PairEnd,
  type ReResolved,
  type SuggestedPair,
  type SuggestionsAnswer,
  type SuggestionState,
} from "../../api/entity";
import { PageLink } from "../../components/PageLink";
import { TableSkeleton } from "../../components/Skeleton";
import { ChoiceGroup, Loading, Unavailable } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import * as E from "../../lib/entityIdentity";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { reviewDecided, useIdentity } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";

export const LOADING = "Loading entity suggestions";
export const THINGS = "entity suggestions";
export const UNKNOWN = "Entity suggestions become available when every server runs this release.";
export const INTRO =
  "Pairs of entity addresses that may name one entity: a name-only mention and a record, or two records. Nothing changes until a namespace admin decides one.";
export const EMPTY: Record<SuggestionState, string> = {
  open: "No suggestions wait. Suggestions appear when a name in an item matches an entity record.",
  decided: "No entity suggestion is decided.",
  dropped: "No entity suggestion was dropped.",
};
export const NO_KINDS = "This namespace has no entity kinds; add one in Settings, Structure.";
export const SAME = "Same entity…";
export const DIFFERENT = "Different…";
export const REVOKE = "Revoke…";
export const NO_EXAMPLE = "no example you can read";
export const EXAMPLE_UNREAD = "example not read";
export const PREVIEW_UNREAD = "The mentions this decision changes could not be read in time.";
export const KIND_FILTER = "Entity kind";
export const KEEP_LABEL = "Show the pair as";
export const PAIR_CHANGED = "This pair changed; refresh the list.";
export const DECISION_GONE = "This decision no longer exists; refresh the list.";
export const RECORD_GONE = "This record is gone; refresh the list.";
export const NOT_IN_FORCE = "No decision holds this pair any more; Revoke opens it again.";
const PAGE = 50;
// The re-resolved mentions the dialog lists of the 50 an answer holds.
const SHOWN = 5;
// The kind filter's value for every kind: no entity kind is named `*`.
const ALL_KINDS = "*";
// The `degraded` notes of a page whose example read, and of a dry run whose read of the
// mentions, ran out of time.
const EXAMPLE_UNREAD_NOTE = "identity: mention_examples_unread";
const PREVIEW_UNREAD_NOTE = "identity: mention_preview_unread";

const STATES: { value: SuggestionState; label: string }[] = [
  { value: "open", label: "Open" },
  { value: "decided", label: "Decided" },
  { value: "dropped", label: "Dropped" },
];

/** One end of a pair in words: a record's names and where it comes from, or a mention's
 *  text. */
export function endLine(address: string, v: PairEnd): string {
  if (v.end === "record") {
    const names = (v.names ?? []).join(", ") || address;
    const origin = v.origin ? ` from ${v.origin}` : "";
    const part = v.partition ? `, ${v.partition}` : "";
    return `${names} (record${origin}${part}${v.state === "retired" ? ", retired" : ""})`;
  }
  return `"${v.text ?? address}" (name only)`;
}

/** One end of a pair: what it is first, with a link to the Library document of an item
 *  that mentions a name-only end (in that item's own namespace), then its address. A
 *  name-only end with no example says so, or, when `unread`, that its example was not read. */
function End({ address, view, unread }: { address: string; view: PairEnd; unread: boolean }) {
  const example = view.end === "mention" && view.example_item && view.example_namespace;
  return (
    <div>
      <p className="m-0 [overflow-wrap:anywhere]">
        {endLine(address, view)}
        {view.end === "mention" && !example && `, ${unread ? EXAMPLE_UNREAD : NO_EXAMPLE}`}
        {example && (
          <>
            , mentioned in {view.example_namespace}:{" "}
            <PageLink
              view="knowledge"
              query={{ doc: view.example_item ?? "" }}
              namespace={view.example_namespace ?? ""}
              mono={false}
            >
              {view.example_item}
            </PageLink>
          </>
        )}
      </p>
      <p className="m-0 text-text-muted [overflow-wrap:anywhere]">{address}</p>
    </div>
  );
}

/** A pair's evidence in words. */
export function evidenceLine(p: SuggestedPair): string {
  const parts = [`name match ${Math.round(p.evidence.name_score * 100)}%`];
  if (p.evidence.shared_keys.length) parts.push(`shared keys: ${p.evidence.shared_keys.join(", ")}`);
  if (p.evidence.co_mentions) parts.push(`mentioned together ${p.evidence.co_mentions} times`);
  return parts.join("; ");
}

type Resolved = ReResolved["before"];

const targets = (r: Resolved) => (r.targets.length ? r.targets.join(", ") : "unresolved");

const withRule = (r: Resolved) => (r.rule ? `${targets(r)} (${r.rule})` : targets(r));

const sameTargets = (a: Resolved, b: Resolved) =>
  a.targets.length === b.targets.length && a.targets.every((t, i) => t === b.targets[i]);

/** A re-resolved mention in words: the item, then what it resolves to now and after. When
 *  both name the same targets, each names its rule too, so a change of rule alone shows. */
export const movedLine = (r: ReResolved) => {
  const shown = sameTargets(r.before, r.after) ? withRule : targets;
  return `${r.namespace}: ${r.item}: ${shown(r.before)} → ${shown(r.after)}`;
};

const pairKey = (p: SuggestedPair) => `${p.kind}/${p.left}/${p.right}`;

/** The pairs of a page whose example read ran out of time: the page does not say which
 *  end's read it left, so each of its name-only ends with no example says it was not read. */
const unreadOn = (page: SuggestionsAnswer) =>
  page.degraded?.includes(EXAMPLE_UNREAD_NOTE) ? page.pairs.map(pairKey) : [];

/** How many mentions a decision resolves differently, in words, or that they could not be
 *  read in time. A repeat of a decision in force reads none and answers no count either. */
export function previewLine(a: DecideAnswer): string {
  if (a.re_resolved_total == null && a.degraded?.includes(PREVIEW_UNREAD_NOTE)) return PREVIEW_UNREAD;
  const n = a.re_resolved_total ?? 0;
  const more = a.re_resolved_capped ? " or more" : "";
  return `${n}${more} mention${n === 1 && !more ? "" : "s"} you can read resolve${n === 1 && !more ? "s" : ""} differently.`;
}

type Asked = { pair: SuggestedPair; decision: "same" | "different" | "revoke" };

/** A refusal of a decision in the dialog's words, and whether it says the list is stale: a
 *  record of the pair gone or retired, or the decision to revoke gone. */
function refusal(e: unknown, decision: Asked["decision"]): { line: string; stale: boolean } {
  if (E.rollingOut(e)) return { line: E.ROLLOUT, stale: false };
  if (!(e instanceof ApiError)) return { line: errorLine(e), stale: false };
  if (e.detail.reason === "rollout_incomplete") return { line: E.ROLLOUT, stale: false };
  const blocking = Array.isArray(e.detail.blocking_decisions) ? e.detail.blocking_decisions : [];
  if (e.status === 409 && blocking.length)
    return { line: blocking.map((b) => E.blockingLine(b)).join(" "), stale: false };
  if (e.status === 403) return { line: E.ONLY_ADMIN, stale: false };
  if (e.status === 422 && e.detail.reason === "pair_invalid") return { line: PAIR_CHANGED, stale: true };
  if (e.status === 404) return { line: decision === "revoke" ? DECISION_GONE : RECORD_GONE, stale: true };
  return { line: errorLine(e), stale: false };
}

/**
 * The Review queue's Entity suggestions tab: the pairs of entity addresses entity resolution
 * suggested, each with its evidence and what each end is, by state and entity kind. A
 * namespace admin lists them and decides one (`entity.decide` on the two addresses) after a
 * dry run that says which mentions resolve differently; a decided one can be revoked, and so
 * can one no decision holds any more, which finishes the revoke that left it decided.
 */
export function EntitySuggestionsPanel() {
  const { org, namespace } = useIdentity();
  const readReason = useOpReason("entity.suggestions", namespace);
  const decideReason = useOpReason("entity.decide", namespace);
  const [state, setState] = useState<SuggestionState>("open");
  const [kind, setKind] = useState(ALL_KINDS);
  // The namespace's entity kinds; null until read, or when they could not be read.
  const [kinds, setKinds] = useState<string[] | null>(null);
  const [page, setPage] = useState<SuggestionsAnswer | null>(null);
  // The pairs of the pages read whose example read ran out of time (`unreadOn`).
  const [unread, setUnread] = useState<ReadonlySet<string>>(new Set());
  const [error, setError] = useState<unknown>(null);
  const [absent, setAbsent] = useState(false);
  const [reads, setReads] = useState(0);
  const [more, setMore] = useState<{ reading: boolean; error: unknown }>({
    reading: false,
    error: null,
  });
  // A Load more in flight, aborted when the list is read again for other filters.
  const moreRead = useRef<AbortController | null>(null);
  const [asked, setAsked] = useState<Asked | null>(null);
  const filters = { state, limit: PAGE, ...(kind === ALL_KINDS ? {} : { kind }) };

  useAbortableEffect(
    (signal, live) => {
      if (readReason) return;
      setKinds(null);
      listEntityKinds({ org, namespace }, { signal }).then(
        (k) => live() && setKinds(k),
        () => undefined,
      );
    },
    [org, namespace, readReason],
  );

  useAbortableEffect(
    (signal, live) => {
      if (readReason) return;
      moreRead.current?.abort();
      setMore({ reading: false, error: null });
      setPage(null);
      setError(null);
      listEntitySuggestions({ org, namespace }, filters, { signal })
        .then((p) => {
          if (!live()) return;
          setPage(p);
          setUnread(new Set(unreadOn(p)));
        })
        .catch((e: unknown) => {
          if (!live()) return;
          if (isOpAbsent(e)) setAbsent(true);
          else setError(e);
        });
    },
    [org, namespace, state, kind, reads, readReason],
  );

  if (readReason) return <p className="m-0 text-sm text-text-muted">{readReason}</p>;
  if (absent) return <p className="m-0 text-sm text-text-muted">{UNKNOWN}</p>;

  const loadMore = async () => {
    if (!page?.next_cursor) return;
    const read = new AbortController();
    moreRead.current = read;
    setMore({ reading: true, error: null });
    try {
      const next = await listEntitySuggestions(
        { org, namespace },
        { ...filters, cursor: page.next_cursor },
        { signal: read.signal },
      );
      if (read.signal.aborted) return;
      setPage({ ...next, pairs: [...page.pairs, ...next.pairs] });
      setUnread((u) => new Set([...u, ...unreadOn(next)]));
      setMore({ reading: false, error: null });
    } catch (e) {
      if (!read.signal.aborted) setMore({ reading: false, error: e });
    }
  };

  const action = (p: SuggestedPair, i: number) => {
    const name = (text: string) => `${text.replace("…", "")} ${i + 1}: ${p.left} and ${p.right}`;
    const button = (text: string, decision: Asked["decision"]) => (
      <Unavailable reason={decideReason}>
        <Button
          type="secondary"
          htmlType="button"
          aria-label={name(text)}
          onClick={() => setAsked({ pair: p, decision })}
        >
          {text}
        </Button>
      </Unavailable>
    );
    if (p.state === "open")
      return (
        <div className="flex flex-wrap gap-2">
          {button(SAME, "same")}
          {button(DIFFERENT, "different")}
        </div>
      );
    if (p.state === "decided") return button(REVOKE, "revoke");
    return null;
  };

  return (
    <div className="space-y-4">
      <p className="m-0 max-w-2xl text-sm text-text-muted">{INTRO}</p>
      <div className="flex flex-wrap items-end gap-4">
        <ChoiceGroup label="Show" inline value={state} onChange={setState} options={STATES} />
        {kinds !== null && (
          <Select label={KIND_FILTER} value={kind} onSelect={setKind} className="w-56">
            <Select.Item value={ALL_KINDS}>All kinds</Select.Item>
            {kinds.map((k) => (
              <Select.Item key={k} value={k}>
                {k}
              </Select.Item>
            ))}
          </Select>
        )}
      </div>
      {error !== null ? (
        <ListState kind="error" things={THINGS} error={error} onRetry={() => setReads((k) => k + 1)} />
      ) : page === null ? (
        <TableSkeleton label={LOADING} />
      ) : (
        <>
          <p className="m-0 text-sm" role="status">
            {page.open_total} open, {page.dropped_total} dropped.
          </p>
          {page.pairs.length === 0 && (
            <p className="m-0 text-sm text-text-muted">{kinds?.length === 0 ? NO_KINDS : EMPTY[state]}</p>
          )}
          <ol className="m-0 list-none space-y-3 p-0">
            {page.pairs.map((p, i) => (
              <li key={pairKey(p)} className="space-y-1 rounded-md border border-border p-3 text-sm">
                <p className="m-0 font-medium">{p.kind}</p>
                <End address={p.left} view={p.left_view} unread={unread.has(pairKey(p))} />
                <End address={p.right} view={p.right_view} unread={unread.has(pairKey(p))} />
                <p className="m-0 text-text-muted">{evidenceLine(p)}</p>
                <p className="m-0 text-text-muted">
                  Opened <ListTime time={p.opened_at} quiet />
                </p>
                {p.dropped_reason && <p className="m-0 text-text-muted">Dropped: {p.dropped_reason}</p>}
                {p.decision && (
                  <p className="m-0 text-text-muted [overflow-wrap:anywhere]">
                    {p.decision.decision === "same" ? `Same entity, shown as ${p.decision.keep}` : "Different"} — by{" "}
                    {p.decision.actor}
                    {p.decision.reason ? `: ${p.decision.reason}` : ""}
                  </p>
                )}
                {p.state === "decided" && !p.decision && <p className="m-0 text-text-muted">{NOT_IN_FORCE}</p>}
                {action(p, i)}
              </li>
            ))}
          </ol>
          {page.next_cursor && (
            <Button type="secondary" htmlType="button" disabled={more.reading} onClick={() => void loadMore()}>
              Load more
            </Button>
          )}
          {more.error !== null && <p className="m-0 text-sm text-danger">{errorLine(more.error, { read: true })}</p>}
        </>
      )}
      {asked && (
        <DecideDialog
          asked={asked}
          onClose={() => setAsked(null)}
          onStale={() => setReads((k) => k + 1)}
          onDone={() => {
            setAsked(null);
            reviewDecided();
            setReads((k) => k + 1);
          }}
        />
      )}
    </div>
  );
}

/** The address a `same` shows the pair as: the record of a mention and a record, or the
 *  chosen end of two records. */
function shownAs(pair: SuggestedPair, keep: "entity" | "other"): string {
  if (pair.pair_kind === "record_record") return keep === "entity" ? pair.left : pair.right;
  return pair.left_view.end === "record" ? pair.left : pair.right;
}

const TITLES: Record<Asked["decision"], string> = {
  same: "Same entity",
  different: "Different entities",
  revoke: "Revoke the decision",
};

/** The dry run of a decision on a pair, then its reason and Confirm. The dry run runs when
 *  the dialog opens, and again when the kept end of two records changes; Confirm stays off
 *  until a reason is typed. A `same` says which address the pair is shown as: the record of
 *  a mention and a record, or the end chosen of two records (the right one by default). A
 *  revoke names the decision the row shows by its id, so it never revokes another one made
 *  since; a row no decision holds revokes by its two addresses, which finishes the revoke
 *  that left it, and a dry run that finds a decision in force there finds the list stale. A
 *  refusal that says the list is stale reads the list again. */
function DecideDialog({
  asked,
  onClose,
  onStale,
  onDone,
}: {
  asked: Asked;
  onClose: () => void;
  onStale: () => void;
  onDone: () => void;
}) {
  const { org, namespace } = useIdentity();
  const { pair, decision } = asked;
  const [preview, setPreview] = useState<DecideAnswer | null>(null);
  const [refused, setRefused] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [keep, setKeep] = useState<"entity" | "other">("other");
  const records = pair.pair_kind === "record_record";
  const shown = decision === "same" ? shownAs(pair, keep) : null;
  const byAddresses = decision === "revoke" && !pair.decision;
  const input: DecideInput =
    decision === "revoke" && pair.decision
      ? { decision, decision_id: pair.decision.decision_id }
      : { decision, entity: pair.left, other: pair.right, ...(decision === "same" && records ? { keep } : {}) };
  const refuse = (e: unknown) => {
    const { line, stale } = refusal(e, decision);
    setRefused(line);
    if (stale) onStale();
  };

  useAbortableEffect(
    (signal, live) => {
      setPreview(null);
      setRefused("");
      entityDecide({ org, namespace }, input, { signal })
        .then((a) => {
          if (!live()) return;
          if (byAddresses && a.address_decision && !a.address_decision.revoked_at) {
            // A decision in force on the pair was made since the list was read.
            setRefused(PAIR_CHANGED);
            onStale();
          } else setPreview(a);
        })
        .catch((e: unknown) => live() && refuse(e));
    },
    [org, namespace, pair.left, pair.right, decision, keep],
  );

  const confirm = async () => {
    setBusy(true);
    setRefused("");
    try {
      await entityDecide({ org, namespace }, { ...input, dry_run: false, reason: reason.trim() });
      onDone();
    } catch (e) {
      refuse(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(o) => !o && onClose()}
      title={TITLES[decision]}
      description={`${pair.left} and ${pair.right}`}
    >
      <div className="space-y-3 text-sm">
        {decision === "same" && records && (
          <ChoiceGroup
            label={KEEP_LABEL}
            value={keep}
            onChange={setKeep}
            options={[
              { value: "entity", label: endLine(pair.left, pair.left_view) },
              { value: "other", label: endLine(pair.right, pair.right_view) },
            ]}
          />
        )}
        {shown && <p className="m-0 [overflow-wrap:anywhere]">Shown as {shown}.</p>}
        {preview === null && !refused && <Loading label="Checking what this decision changes" />}
        {preview && (
          <>
            <p className="m-0">{previewLine(preview)}</p>
            {(preview.re_resolved ?? []).length > 0 && (
              <ul className="m-0 list-none space-y-1 p-0">
                {(preview.re_resolved ?? []).slice(0, SHOWN).map((r) => (
                  <li key={`${r.namespace}/${r.item}/${r.address}`} className="[overflow-wrap:anywhere]">
                    {movedLine(r)}
                  </li>
                ))}
              </ul>
            )}
            {preview.next && <p className="m-0 text-text-muted">{preview.next}</p>}
          </>
        )}
        {refused && (
          <p className="m-0 text-danger" role="alert">
            {refused}
          </p>
        )}
        <TextAreaField id="entity-suggestion-reason" label={E.REASON} value={reason} onChange={setReason} rows={2} />
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Cancel
        </Button>
        <Button
          type="primary"
          htmlType="button"
          disabled={preview === null || !reason.trim() || busy}
          loading={busy}
          onClick={() => void confirm()}
        >
          {E.CONFIRM}
        </Button>
      </ModalFooter>
    </Modal>
  );
}
