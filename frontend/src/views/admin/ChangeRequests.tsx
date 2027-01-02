import { useCallback, useEffect, useId, useRef, useState } from "react";
import { type ChangeRequest, LIST_MAX, listChangeRequests } from "../../api/changeRequests";
import { cardHeadingId, ChangeRequestCard } from "../../components/ChangeRequestCard";
import { TableSkeleton } from "../../components/Skeleton";
import { SectionHeading } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListState } from "../../components/ui/ListState";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { reviewDecided, useIdentity, useStore } from "../../lib/state";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { CHANGES_ASKED } from "../../lib/worklistWords";

export const HEADING = CHANGES_ASKED;
export const LOADING = "Loading the changes agents ask for";
export const THINGS = "the changes agents ask for";
export const MORE_WAIT =
  "Agents ask to change more memories than this list holds. Those asked about earlier show here as these are decided.";

const PAGE = 20;

/** The pages read, in order; `total` counts the cards of every page, and `truncated` says
 *  more memories wait than the list holds. */
interface Loaded {
  cards: ChangeRequest[];
  next: string;
  total: number;
  truncated: boolean;
}
const NOTHING: Loaded = { cards: [], next: "", total: 0, truncated: false };

/** A change that was decided, and where its card stood. */
interface Decided {
  card: ChangeRequest;
  fingerprint: string;
  index: number;
}

function without(loaded: Loaded, { card, fingerprint }: Decided): Loaded {
  const cards = loaded.cards
    .map((c) => (c === card ? { ...c, suggestions: c.suggestions.filter((s) => s.fingerprint !== fingerprint) } : c))
    .filter((c) => c.suggestions.length > 0);
  return { ...loaded, cards };
}

/**
 * The Suggestions tab's first half: a card for each memory agents ask a person to change.
 * It draws nothing while none waits, or when the server lacks the op. `onEmpty` hears
 * whether that is known, and `onLast` moves the focus once the last card is decided.
 */
export function ChangeRequests({ onEmpty, onLast }: { onEmpty: (empty: boolean) => void; onLast: () => void }) {
  const { org, namespace } = useIdentity();
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [error, setError] = useState<unknown>(null);
  // A read, or a card's decision, runs: one at a time.
  const [busy, setBusy] = useState(true);
  // With a cursor, the page after the list; else the list from its start, as long as it was.
  const [asked, setAsked] = useState<{ cursor?: string; fresh?: boolean }>({});
  const read = useCallback((next: { cursor?: string; fresh?: boolean }) => {
    setBusy(true);
    setError(null);
    setAsked(next);
  }, []);
  const decided = useRef<Decided | null>(null);
  const headingId = useId();

  useAbortableEffect(
    (signal, live) => {
      const limit = asked.cursor ? PAGE : Math.min(LIST_MAX, Math.max(PAGE, loaded?.cards.length ?? 0));
      listChangeRequests({ org, namespace }, { ...asked, limit }, { signal })
        .then((page) => {
          if (!live()) return;
          const cards = page.cards ?? [];
          const total = page.total ?? cards.length;
          // A card asked about again between two pages is listed once, as read last.
          const before = asked.cursor
            ? (loaded?.cards ?? []).filter((c) => !cards.some((r) => r.memory_id === c.memory_id))
            : [];
          setLoaded({
            cards: [...before, ...cards],
            next: page.next_cursor ?? "",
            total,
            truncated: page.truncated ?? false,
          });
          // A change made in the drawer moved the count the tab and the sidebar's badge show.
          // After a decision here it is read again already.
          if (loaded && !decided.current && loaded.total !== total) reviewDecided();
        })
        .catch((e: unknown) => {
          if (!live()) return;
          if (isOpAbsent(e)) return setLoaded(NOTHING);
          setError(e);
          // The decided change leaves the list that could not be read again.
          const gone = decided.current;
          if (gone) setLoaded((held) => held && without(held, gone));
        })
        .finally(() => live() && setBusy(false));
    },
    [org, namespace, asked],
  );

  // A change the person makes in the memory drawer settles its card.
  useEffect(
    () =>
      useStore.subscribe((now, was) => {
        if (now.memoriesVersion !== was.memoriesVersion) read({ fresh: true });
      }),
    [read],
  );

  // As the server said: a decided card leaves a list that could not be read again.
  const empty = loaded?.total === 0 && error === null;
  useEffect(() => onEmpty(empty), [empty, onEmpty]);

  // After a decision's read: the card that held the change, else the one now in its place.
  useEffect(() => {
    const at = decided.current;
    if (!at || busy || !loaded) return;
    decided.current = null;
    const { cards } = loaded;
    const next = cards.find((c) => c.memory_id === at.card.memory_id) ?? cards[Math.min(at.index, cards.length - 1)];
    if (next || error !== null) document.getElementById(next ? cardHeadingId(next.memory_id) : headingId)?.focus();
    else onLast();
  }, [busy, loaded, error, headingId, onLast]);

  const markShown = useLastPageFocus({
    loading: busy,
    more: !!loaded?.next,
    rows: () =>
      (loaded?.cards ?? []).flatMap(({ memory_id }) => {
        const heading = document.getElementById(cardHeadingId(memory_id));
        return heading ? [[memory_id, heading] as [string, HTMLElement]] : [];
      }),
    fallback: () => null,
  });

  if (empty) return null;
  if (loaded === null && error === null) return <TableSkeleton label={LOADING} rows={2} />;
  return (
    <section aria-labelledby={headingId} className="space-y-3">
      <SectionHeading label={HEADING} level={2} id={headingId} focusable />
      {loaded?.cards.map((card, index) => (
        <ChangeRequestCard
          key={card.memory_id}
          card={card}
          busy={busy}
          onBusy={setBusy}
          onDecided={(fingerprint) => {
            // First: the person may leave the tab before the list is read again.
            reviewDecided();
            decided.current = { card, fingerprint, index };
            read({ fresh: true });
          }}
        />
      ))}
      {busy && loaded?.cards.length === 0 && <TableSkeleton label={LOADING} rows={2} />}
      {error !== null && <ListState kind="error" things={THINGS} error={error} onRetry={() => read({ ...asked })} />}
      {loaded?.next && (
        <BusyButton
          type="secondary"
          htmlType="button"
          busy={busy}
          onClick={() => {
            markShown(loaded.cards.map((c) => c.memory_id));
            read({ cursor: loaded.next });
          }}
        >
          Load more
        </BusyButton>
      )}
      {error === null && loaded?.truncated && !loaded.next && <p className="text-xs text-text-muted">{MORE_WAIT}</p>}
    </section>
  );
}
