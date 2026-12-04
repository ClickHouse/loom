import { memo, useEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { listDefinitions, type DefinitionEntry, type DefinitionList } from "../../api/definitions";
import { useIdentity, useStore } from "../../lib/state";
import { useAbortableEffect } from "../../lib/hooks";
import { fmtInt } from "../../lib/format";
import { useRowNav } from "../../lib/useRowNav";
import { MORE_SHOWN, useShowMore } from "../../lib/useShowMore";
import { SectionHeading } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { RowMenu } from "../../components/ui/RowMenu";
import { TableSkeleton } from "../../components/Skeleton";

/** Why a shared definition lapsed and what brings it back, by the server's reason. A reason
 *  this build does not hold shows as lapsed with no line. */
const LAPSE: Record<string, { why: string; next: string }> = {
  not_namespace_wide: {
    why: "It was shared from a memory other than the namespace-wide definition under its key.",
    next: "Stop sharing it, then share the namespace-wide definition.",
  },
  no_term: {
    why: "The shared text has no term, or its aliases are not a list of names.",
    next: "Give the definition a term and write any aliases as a list of names, then share it again.",
  },
  gone: {
    why: "Its definition was deleted.",
    next: "Restore it from Memories → Recently deleted, or write the definition again under the same key.",
  },
  superseded: {
    why: "Its definition was retired in favour of another memory.",
    next: "Restore it (the Auto-resolved tab lists what Loom retired), or stop sharing it.",
  },
  conflicted: {
    why: "Its definition is marked as conflicting with another memory.",
    next: "Resolve it on the Conflicts tab.",
  },
  duplicate: {
    why: "Its definition is marked as a duplicate of another memory.",
    next: "Settle it on the Duplicates tab.",
  },
  not_active: { why: "Its definition was rejected or replaced.", next: "Write the definition again." },
  expired: { why: "Its definition is past its expiry.", next: "Write it again with no expiry." },
  ended: { why: "Its definition is past the end of its validity.", next: "Write it again with no end date." },
  changed: {
    why: "Its definition was edited after it was shared.",
    next: "Open it and share the edited text, or revert the edit.",
  },
  sensitive: {
    why: "Its definition reads as sensitive.",
    next: "Correct its sensitivity label, or edit out the sensitive text and share it again.",
  },
};

// The memory drawer finds no memory for a definition that is deleted or past its expiry, so a
// row with one of these reasons has no open button.
const NO_DRAWER = new Set(["gone", "expired"]);

const HEADERS = [
  { label: "Term" },
  { label: "Status" },
  { label: "Served by another definition" },
  { label: "Shared", width: "110px" },
];
// With a menu column, for an answer where more than one definition serves a row's names.
const HEADERS_WITH_MENU = [...HEADERS, { label: <span className="sr-only">Actions</span>, width: "56px" }];

// One empty list for every render before the first answer: the memos key on it.
const NONE: DefinitionEntry[] = [];

/** How the list's rows are told apart, and each one's open button found. */
const ROWS = {
  key: (d: DefinitionEntry) => d.memory_key,
  rows: (box: HTMLDivElement | null): Array<[string, HTMLElement]> =>
    [...(box?.querySelectorAll<HTMLElement>("[data-row-open]") ?? [])].map((el) => [el.dataset.key ?? "", el]),
};

/** A definition that serves some of an entry's names: its key, its term when the same answer
 *  lists it, whether another listed definition has that term (`keyed`: the key then follows
 *  the term), and the names as their definition writes them. */
interface Winner {
  key: string;
  term: string | null;
  keyed: boolean;
  names: string[];
}

function winnersOf(entry: DefinitionEntry, terms: Map<string, string | null>, repeated: Set<string>): Winner[] {
  const names = new Map<string, string[]>();
  for (const { name, winner } of entry.lost) names.set(winner, [...(names.get(winner) ?? []), name]);
  return [...names].map(([key, held]) => {
    const term = terms.get(key) ?? null;
    return { key, term, keyed: term !== null && repeated.has(term), names: held };
  });
}

/** What a control calls a definition: its term, followed by its key where another listed
 *  definition has the same term, or its key when it has no term. */
const nameOf = (key: string, term: string | null, keyed: boolean) =>
  term === null ? key : keyed ? `${term} (${key})` : term;

/** The key after a term that another listed definition has too. */
const keyAfter = ({ key, keyed }: Winner) => keyed && <span className="font-mono text-xs"> ({key})</span>;

const servedBy = (names: string[]) =>
  `${names.map((n) => `"${n}"`).join(", ")} ${names.length === 1 ? "is" : "are"} served by`;

/** A definition's status badge and, under it, what the status asks of the reader. A memo
 *  over the entry, which is the same object between reads: Click UI's Badge measures its
 *  text on every render. */
const Status = memo(function Status({ entry, ceiling }: { entry: DefinitionEntry; ceiling: number }) {
  if (entry.capped)
    return (
      <div className="min-w-0">
        <Badge text="Not checked" state="neutral" size="sm" />
        <div className="text-xs text-text-muted">Only the {fmtInt(ceiling)} most recently shared are checked.</div>
      </div>
    );
  if (entry.verdict === "governed") return <Badge text="Governed" state="success" size="sm" />;
  const lapse = LAPSE[entry.lapse_reason ?? ""];
  return (
    <div className="min-w-0">
      <Badge text="Lapsed" state="warning" size="sm" />
      {lapse && (
        <div className="text-xs text-text-muted">
          {lapse.why} {lapse.next}
        </div>
      )}
    </div>
  );
});

/** The names another definition serves. One winner is a link that opens it; several are
 *  plain lines, opened from the row's menu, so a row holds one action beside its term. */
function Served({ winners, onOpen }: { winners: Winner[]; onOpen: (key: string) => void }) {
  if (winners.length === 0) return <span className="text-text-muted">—</span>;
  if (winners.length === 1) {
    const [winner] = winners;
    const { key, term, keyed, names } = winner;
    return (
      <span>
        {servedBy(names)}{" "}
        <Link
          component="button"
          type="button"
          size="sm"
          weight={term === null ? "mono" : undefined}
          aria-label={`Open ${nameOf(key, term, keyed)}`}
          onClick={() => onOpen(key)}
        >
          {term ?? key}
          {keyAfter(winner)}
        </Link>
      </span>
    );
  }
  return (
    <div className="min-w-0">
      {winners.map((winner) => (
        <div key={winner.key}>
          {servedBy(winner.names)} {winner.term ?? <span className="font-mono text-xs">{winner.key}</span>}
          {keyAfter(winner)}
        </div>
      ))}
    </div>
  );
}

/**
 * Definitions: the namespace's shared definitions, the most recently shared first, each with
 * whether it is governed, why a lapsed one lapsed and what brings it back, and the names
 * another definition serves. A row opens its definition in the memory drawer, where an admin
 * edits it, shares it or stops sharing it; the panel writes nothing. A row whose definition
 * is deleted or past its expiry has no drawer to open: its line says what brings it back.
 *
 * `listReason` is why the caller cannot read the list (the role it needs, or that the role is
 * not known yet); with one the panel shows it and reads nothing.
 */
export function DefinitionsPanel({ listReason }: { listReason: string | null }) {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const inspectedMemoryKey = useStore((s) => s.inspectedMemoryKey);
  // Bumped by every write the memory drawer makes, and by the header's New memory and New
  // document: the list is read again.
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  const [list, setList] = useState<DefinitionList | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  // The read asked for, and the one the rows on screen answer. Compared in render, so a
  // change and the drawer's close that land in one update find the list being read.
  const asked = `${reload}/${memoriesVersion}`;
  const [answered, setAnswered] = useState<string | null>(null);
  const reading = !listReason && answered !== asked;
  const panel = useRef<HTMLDivElement>(null);

  useAbortableEffect(
    (signal, live) => {
      if (listReason) {
        // The next read is the first again: what is held may be another role's answer.
        setAnswered(null);
        return;
      }
      setError(null);
      listDefinitions({ org: identity.org, namespace: identity.namespace }, { signal })
        .then((r) => live() && setList(r))
        .catch((e) => live() && setError(e))
        .finally(() => live() && setAnswered(asked));
    },
    [identity.org, identity.namespace, reload, memoriesVersion, listReason],
  );

  const definitions = list?.definitions ?? NONE;
  const {
    shown,
    list: box,
    moreLabel,
    showMore,
  } = useShowMore<DefinitionEntry, HTMLDivElement>(definitions, MORE_SHOWN, ROWS, null, () => panel.current);
  // The terms are one tab stop, as every row list (lib/useRowNav).
  const nav = useRowNav({ enabled: !inspectedMemoryKey && shown.length > 0 });
  const terms = useMemo(() => new Map(definitions.map((d) => [d.memory_key, d.term])), [definitions]);
  // The terms more than one listed definition has, as written: their rows show the key too.
  const repeated = useMemo(() => {
    const seen = new Set<string>();
    const again = new Set<string>();
    for (const { term } of definitions) {
      if (term === null) continue;
      if (seen.has(term)) again.add(term);
      seen.add(term);
    }
    return again;
  }, [definitions]);
  const menus = useMemo(
    () => definitions.some((d) => winnersOf(d, terms, repeated).length > 1),
    [definitions, terms, repeated],
  );

  // The row whose control opened the drawer. Once the drawer is closed and the list read, a
  // control that is gone (a winner's link, the menu, the row itself) left the focus on the
  // page: it goes to that row's term, or to the panel when the row is not drawn.
  const opener = useRef<string | null>(null);
  const open = (row: string, key: string) => {
    opener.current = row;
    inspect(key, { agent: "-" });
  };
  useEffect(() => {
    const row = opener.current;
    if (row === null || inspectedMemoryKey || reading) return;
    opener.current = null;
    if (document.activeElement !== document.body) return;
    (ROWS.rows(box.current).find(([key]) => key === row)?.[1] ?? panel.current)?.focus();
  }, [inspectedMemoryKey, reading]);

  // One wrapper in every state, so the focus a closed drawer leaves it survives any answer.
  return (
    <div ref={panel} tabIndex={-1} className="outline-none">
      {listReason ? (
        <p className="m-0 text-sm text-text-muted">{listReason}</p>
      ) : (
        <>
          <SectionHeading
            label="Shared definitions"
            level={2}
            caption={
              list === null
                ? undefined
                : list.count <= list.ceiling
                  ? `${fmtInt(list.count)} shared`
                  : `${fmtInt(list.ceiling)} of ${fmtInt(list.count)} checked`
            }
          />
          {error ? (
            <ListState kind="error" things="shared definitions" error={error} onRetry={() => setReload((n) => n + 1)} />
          ) : list?.definitions.length === 0 ? (
            <ListState
              kind="empty"
              icon="book"
              title="No shared definitions"
              description="A definition shared with every agent appears here with its status. An admin shares one from the memory's menu."
            />
          ) : (
            <>
              <div ref={nav}>
                <div ref={box}>
                  <Table
                    aria-label="Shared definitions"
                    aria-busy={list === null || reading || undefined}
                    noDataMessage={list === null ? <TableSkeleton label="Loading shared definitions" /> : undefined}
                    size="sm"
                    headers={menus ? HEADERS_WITH_MENU : HEADERS}
                    rows={shown.map((d) => {
                      const keyed = d.term !== null && repeated.has(d.term);
                      const winners = winnersOf(d, terms, repeated);
                      return {
                        id: d.memory_key,
                        items: [
                          {
                            label: (
                              <div className="min-w-0">
                                {NO_DRAWER.has(d.lapse_reason ?? "") ? (
                                  <div className={d.term === null ? "truncate font-mono text-xs" : "truncate"}>
                                    {d.term ?? d.memory_key}
                                  </div>
                                ) : (
                                  <Link
                                    component="button"
                                    type="button"
                                    data-row-open=""
                                    data-key={d.memory_key}
                                    size="sm"
                                    weight={d.term === null ? "mono" : undefined}
                                    className="min-w-0 max-w-full truncate text-left"
                                    aria-label={keyed ? nameOf(d.memory_key, d.term, keyed) : undefined}
                                    onClick={() => open(d.memory_key, d.memory_key)}
                                  >
                                    {d.term ?? d.memory_key}
                                  </Link>
                                )}
                                {keyed && (
                                  <div className="break-all font-mono text-xs text-text-muted">{d.memory_key}</div>
                                )}
                                {d.aliases.length > 0 && (
                                  <div className="line-clamp-2 break-words text-xs text-text-muted">
                                    {d.aliases.join(" · ")}
                                  </div>
                                )}
                              </div>
                            ),
                            overflowMode: "wrap",
                          },
                          { label: <Status entry={d} ceiling={list?.ceiling ?? 0} />, overflowMode: "wrap" },
                          {
                            label: <Served winners={winners} onOpen={(key) => open(d.memory_key, key)} />,
                            overflowMode: "wrap",
                          },
                          { label: <ListTime time={d.promoted_at} quiet className="text-text-muted" /> },
                          ...(menus
                            ? [
                                {
                                  label: winners.length > 1 && (
                                    <RowMenu
                                      name={nameOf(d.memory_key, d.term, keyed)}
                                      items={winners.map((w) => ({
                                        label: `Open ${nameOf(w.key, w.term, w.keyed)}`,
                                        onSelect: () => open(d.memory_key, w.key),
                                      }))}
                                    />
                                  ),
                                },
                              ]
                            : []),
                        ],
                      };
                    })}
                  />
                </div>
              </div>
              {moreLabel && (
                <Button type="secondary" htmlType="button" className="mt-3" onClick={showMore}>
                  {moreLabel}
                </Button>
              )}
              {list !== null && list.count > list.definitions.length && (
                <p className="mt-2 text-xs text-text-muted">
                  The {fmtInt(list.definitions.length)} most recently shared are listed.
                </p>
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}
