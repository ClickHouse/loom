// The Clean up page, the Memories section's second tab: the memories agents reported as
// misleading, never used or were never served, in three groups, each row with why it is
// listed. A writer expires the selected ones, which can be restored for 14 days, or lowers
// their confidence. The Review queue opens the page at one memory (`?clean_up_key=` with its
// `?clean_up_id=`).
import { memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Icon } from "@clickhouse/click-ui/Icon";
import { storedToken } from "../api";
import {
  applyCleanUp,
  type CleanUpAction,
  type CleanUpGroup,
  type CleanUpPage,
  type CleanUpRow,
  readCleanUp,
} from "../api/cleanUp";
import { confirmAction } from "../components/ConfirmDialog";
import { MemoryTabs } from "../components/MemoryTabs";
import { PageLink, referencePage } from "../components/PageLink";
import { ScopeBadge } from "../components/ScopeBadge";
import { RowSkeleton } from "../components/Skeleton";
import { toastError } from "../components/Toast";
import { ExternalLink, ListRow, LoadingSkeleton, PageHeader, SectionHeading, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListState } from "../components/ui/ListState";
import { PageContainer } from "../layout/PageContainer";
import {
  ACTION_WORDS,
  CLEAN_UP,
  CLEAN_UP_ABSENT,
  GROUP_THINGS,
  GROUP_TITLE,
  KEEP_LINE,
  LISTED_FIRST,
  LOWERED,
  NARROWED,
  NONE,
  NOTHING,
  NOTHING_SELECTED,
  lastServed,
  notListed,
  readsKept,
  resultWords,
  selectAll,
} from "../lib/cleanUpWords";
import { displayLink } from "../lib/displayLink";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import { keyedTarget } from "../lib/place";
import { narrowedToken } from "../lib/readScope";
import { setViewParam, useIdentity, useStore } from "../lib/state";
import { useOpReason } from "../lib/useOpReason";
import { useRowNav } from "../lib/useRowNav";
import { useRowSelection } from "../lib/useRowSelection";
import { useUrlParam } from "../lib/useUrlParam";

/** The rows one page adds, and the most one read takes. */
const PAGE = 50;
const PAGE_MAX = 200;
/** The most memories of a group the server's report lists. */
const REPORT_ROWS = 1000;

const NO_IDS: ReadonlySet<string> = new Set();
const NO_ROWS: CleanUpRow[] = [];

/** The `data-focus-key` of a memory's row, which a link to it names too: two groups can list
 *  one memory. */
const focusKey = (group: CleanUpGroup, memoryId: string) => `clean-up:${group}:${memoryId}`;

/** The memory a link opens the page at, by its key and, where the link has it, its id. */
interface Link {
  key: string;
  id: string | null;
}

interface GroupRead {
  name: CleanUpGroup;
  /** The pages read so far, as one; null until the first. */
  list: CleanUpPage | null;
  error: unknown;
  loadingMore: boolean;
  /** Reads on to the last page, or until `more`, the number of rows to read next, is 0.
   *  Answers the list then, or null when a page could not be read. */
  extend: (more: (rows: CleanUpRow[]) => number) => Promise<CleanUpPage | null>;
  /** Reads the rows on screen again. */
  refresh: () => void;
  retry: () => void;
}

/** One group of the namespace's report, read again when a memory was changed in the drawer. */
function useGroup(name: CleanUpGroup): GroupRead {
  const { org, namespace } = useIdentity();
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  const [list, setList] = useState<CleanUpPage | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [asked, setAsked] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const mounted = useMounted();
  const onScreen = useRef(0);
  onScreen.current = list?.rows.length ?? 0;

  const readOn = async (from: CleanUpPage, more: (rows: CleanUpRow[]) => number, signal?: AbortSignal) => {
    let all = from;
    for (let limit = more(all.rows); all.next && limit > 0; limit = more(all.rows)) {
      const page: CleanUpPage = await readCleanUp({ org, namespace }, name, { limit, cursor: all.next, signal });
      // A report made between two pages can list a row again.
      const have = new Set(all.rows.map((r) => r.memory_id));
      all = { ...all, rows: [...all.rows, ...page.rows.filter((r) => !have.has(r.memory_id))], next: page.next };
    }
    return all;
  };

  useAbortableEffect(
    async (signal, live) => {
      const shown = onScreen.current;
      const limit = Math.min(PAGE_MAX, Math.max(PAGE, shown));
      try {
        const first = await readCleanUp({ org, namespace }, name, { limit, signal });
        const all = await readOn(first, (rows) => Math.min(PAGE_MAX, shown - rows.length), signal);
        if (!live()) return;
        setList(all);
        setError(null);
      } catch (e) {
        if (live()) setError(e);
      }
    },
    [org, namespace, name, memoriesVersion, asked],
  );

  const extend: GroupRead["extend"] = async (more) => {
    if (!list) return null;
    setLoadingMore(true);
    try {
      const read = await readOn(list, more);
      setList((was) => (was === list ? read : was));
      return read;
    } catch (e) {
      if (mounted.current) toastError("Couldn't load more", e, { read: true });
      return null;
    } finally {
      setLoadingMore(false);
    }
  };
  const refresh = () => setAsked((n) => n + 1);
  const retry = () => {
    setList(null);
    setError(null);
    refresh();
  };
  return { name, list, error, loadingMore, extend, refresh, retry };
}

/** The rows still on the list, without the ones expired here: the server lists those for a
 *  moment more. */
const rowsLeft = (list: CleanUpPage, expired: ReadonlySet<string>) =>
  list.rows.filter((r) => !expired.has(r.memory_id));

/** How many memories the group holds: on its last page, the rows on screen. */
const countOf = (list: CleanUpPage, rows: readonly CleanUpRow[]) =>
  list.next || list.total > REPORT_ROWS ? list.total - (list.rows.length - rows.length) : rows.length;

/** The link in the address until its lookup ends, and what ends it. */
function useLink(): [Link | null, (link: Link) => void] {
  const key = useUrlParam("clean_up_key");
  const id = useUrlParam("clean_up_id");
  const navSeq = useStore((s) => s.navSeq);
  // An object for each navigation: the same link opened again is looked up again.
  const link = useMemo(() => (key ? { key, id } : null), [key, id, navSeq]);
  const [ended, setEnded] = useState<Link | null>(null);
  return [link === ended ? null : link, setEnded];
}

export function CleanUp() {
  const { org, namespace } = useIdentity();
  // Keyed by the namespace: nothing read or changed in one is drawn under another.
  return <Report key={`${org}/${namespace}`} />;
}

function Report() {
  const { namespace } = useIdentity();
  const misleading = useGroup("misleading");
  const unused = useGroup("unused");
  const notServed = useGroup("not_served");
  const groups = [misleading, unused, notServed];
  // The memories expired and the ones lowered here, in whichever group lists them.
  const [expired, setExpired] = useState(NO_IDS);
  const [lowered, setLowered] = useState(NO_IDS);
  const onApplied = useCallback((action: CleanUpAction, rows: readonly CleanUpRow[]) => {
    const set = action === "expire" ? setExpired : setLowered;
    set((ids) => new Set([...ids, ...rows.map((r) => r.memory_id)]));
  }, []);
  const [link, endLink] = useLink();

  const absent = groups.some((g) => isOpAbsent(g.error));
  const nothing = groups.every(
    ({ list, error }) => list && !error && list.since === null && countOf(list, rowsLeft(list, expired)) === 0,
  );
  return (
    <PageContainer>
      <PageHeader title="Memories" tab={CLEAN_UP}>
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={namespace} />
        </span>
      </PageHeader>
      <MemoryTabs active="clean-up" />
      {absent ? (
        <p className="m-0 text-sm text-text-muted">{CLEAN_UP_ABSENT}</p>
      ) : (
        <div className="space-y-6">
          {nothing ? (
            <div className="flex items-center gap-2 text-sm text-text-muted">
              <Icon name="check-in-circle" size="sm" color="var(--color-success)" aria-hidden="true" />
              {NOTHING}
            </div>
          ) : (
            <p className="m-0 text-sm text-text-muted">{KEEP_LINE}</p>
          )}
          {groups.map((group) => (
            <Group
              key={group.name}
              group={group}
              expired={expired}
              lowered={lowered}
              onApplied={onApplied}
              link={group.name === "misleading" ? link : null}
              onLinkEnd={endLink}
            />
          ))}
        </div>
      )}
    </PageContainer>
  );
}

function Group({
  group,
  expired,
  lowered,
  onApplied,
  link,
  onLinkEnd,
}: {
  group: GroupRead;
  expired: ReadonlySet<string>;
  lowered: ReadonlySet<string>;
  onApplied: (action: CleanUpAction, rows: readonly CleanUpRow[]) => void;
  /** The link to look up in the group. */
  link: Link | null;
  onLinkEnd: (link: Link) => void;
}) {
  const { name, list, error, loadingMore } = group;
  const identity = useIdentity();
  const headingId = useId();
  const mounted = useMounted();
  const inspect = useStore((s) => s.inspect);
  const openKey = useStore((s) => s.inspectedMemoryKey);
  const openAgent = useStore((s) => s.inspectedAgent);
  const openOwner = useStore((s) => s.inspectedOwner);
  const narrowed = useStore((s) => !!s.whoami?.read_scope) || narrowedToken(storedToken());
  const roleReason = useOpReason("memory.apply", identity.namespace);
  const reason = roleReason ?? (narrowed ? NARROWED : null);

  const rows = useMemo(() => (list ? rowsLeft(list, expired) : NO_ROWS), [list, expired]);
  const count = list ? countOf(list, rows) : 0;
  const selectable = useMemo(
    () => (reason === null ? rows.filter((r) => !lowered.has(r.memory_id)).map((r) => r.memory_id) : []),
    [rows, lowered, reason],
  );
  const selection = useRowSelection(selectable, { enabled: openKey === null });
  const { selected } = selection;
  const nav = useRowNav({ enabled: openKey === null && rows.length > 0 });
  const [writing, setWriting] = useState(false);
  const [said, setSaid] = useState("");
  // The row a link opened the page at, and the row that takes the focus once it is drawn.
  const [marked, setMarked] = useState<string | null>(null);
  const [landing, setLanding] = useState<string | null>(null);
  useLayoutEffect(() => {
    const row = landing && keyedTarget(focusKey(name, landing));
    if (!row) return;
    setLanding(null);
    row.closest(".list-row")?.scrollIntoView?.({ block: "nearest" });
    row.focus({ preventScroll: true });
  }, [landing, rows]);
  const focusHeading = () => document.getElementById(headingId)?.focus();

  const read = list !== null && error === null;
  useEffect(() => {
    if (!link || !read) return;
    let live = true;
    const isLinked = (r: CleanUpRow) => (link.id ? r.memory_id === link.id : r.memory_key === link.key);
    void group
      .extend((all) => (all.some(isLinked) ? 0 : PAGE_MAX))
      .then((all) => {
        if (!live) return;
        const row = all?.rows.find(isLinked);
        if (row) {
          setMarked(row.memory_id);
          setLanding(row.memory_id);
        } else if (all) setSaid(notListed(link.key));
        // A link whose page could not be read stays in the address, for a reload to look up.
        if (all) {
          setViewParam("clean_up_key", null);
          setViewParam("clean_up_id", null);
        }
        onLinkEnd(link);
      });
    return () => {
      live = false;
    };
  }, [link, read]);

  const loadMore = async () => {
    const from = document.activeElement;
    const shown = new Set(rows.map((r) => r.memory_id));
    const isNew = (r: CleanUpRow) => !shown.has(r.memory_id) && !expired.has(r.memory_id);
    const all = await group.extend((read) => (read.some(isNew) ? 0 : PAGE));
    // A person who moved on while the page was read keeps the focus; the last page takes the
    // button, and its focus, with it.
    const at = document.activeElement;
    if (!all || !mounted.current || (at !== from && at !== document.body)) return;
    const first = all.rows.find(isNew);
    if (first) setLanding(first.memory_id);
    else focusHeading();
  };

  const act = async (action: CleanUpAction) => {
    const chosen = rows.filter((r) => selected.has(r.memory_id));
    const words = ACTION_WORDS[action];
    if (!(await confirmAction(words.confirm(chosen.length)))) return;
    setWriting(true);
    setSaid("");
    const result = await applyCleanUp(identity, chosen, action, GROUP_TITLE[name]);
    setWriting(false);
    onApplied(action, result.applied);
    if (result.error === null || result.applied.length > 0) setSaid(resultWords(action, result));
    // A row that was left is read again, at the version it has now.
    if (result.applied.length < chosen.length) group.refresh();
    if (result.error === null) {
      selection.clear();
      focusHeading();
    } else toastError(words.failed, result.error);
  };
  const button = (action: CleanUpAction) => (
    <Unavailable reason={reason ?? (selected.size === 0 ? NOTHING_SELECTED : null)}>
      <BusyButton type="secondary" htmlType="button" busy={writing} onClick={() => void act(action)}>
        {ACTION_WORDS[action].button(selected.size)}
      </BusyButton>
    </Unavailable>
  );

  const open = useCallback(
    (row: CleanUpRow) =>
      inspect(row.memory_key, {
        agent: row.agent,
        userId: row.user_id,
        sessionId: row.session_id,
        namespace: identity.namespace,
        exact: true,
      }),
    [inspect, identity.namespace],
  );
  const isOpen = (r: CleanUpRow) =>
    r.memory_key === openKey &&
    r.agent === openAgent &&
    r.user_id === openOwner?.user_id &&
    r.session_id === openOwner.session_id;

  return (
    <section aria-labelledby={headingId}>
      <SectionHeading
        level={2}
        id={headingId}
        focusable
        label={GROUP_TITLE[name]}
        count={read && list.since === null ? count : undefined}
      />
      {/* Mounted before it says anything, so that a screen reader hears it. */}
      <p role="status" className="m-0 mb-2 text-sm empty:m-0">
        {said}
      </p>
      {link?.id && error === null && <span hidden data-focus-pending={focusKey(name, link.id)} />}
      {error !== null ? (
        <ListState kind="error" things={GROUP_THINGS[name]} error={error} onRetry={group.retry} />
      ) : list === null ? (
        <LoadingSkeleton label={`Loading ${GROUP_THINGS[name]}`} className="space-y-2">
          <RowSkeleton />
        </LoadingSkeleton>
      ) : list.since !== null ? (
        <p className="m-0 text-sm text-text-muted">{readsKept(list.since)}</p>
      ) : count === 0 ? (
        <p className="m-0 text-sm text-text-muted">{NONE}</p>
      ) : (
        <>
          {rows.length > 0 && (
            <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-2">
              {selectable.length > 0 && (
                <Checkbox
                  label={selectAll(selectable.length)}
                  checked={selection.allSelected || (selected.size > 0 && "indeterminate")}
                  onCheckedChange={selection.toggleAll}
                />
              )}
              {list.mayExpire ? button("expire") : <span className="text-sm text-text-muted">{list.whyNot}</span>}
              {button("demote")}
            </div>
          )}
          <div ref={nav} className="space-y-2">
            {rows.map((r) => (
              <Row
                key={r.memory_id}
                group={name}
                row={r}
                namespace={identity.namespace}
                active={isOpen(r) || r.memory_id === marked}
                lowered={lowered.has(r.memory_id)}
                checked={selected.has(r.memory_id)}
                onToggle={reason === null ? selection.toggle : null}
                onOpen={open}
              />
            ))}
          </div>
          {list.next ? (
            <BusyButton
              type="secondary"
              htmlType="button"
              className="mt-2"
              busy={loadingMore}
              onClick={() => void loadMore()}
            >
              Load more
            </BusyButton>
          ) : (
            count > rows.length && <p className="m-0 mt-2 text-xs text-text-muted">{LISTED_FIRST}</p>
          )}
        </>
      )}
    </section>
  );
}

/** One memory: its key, which opens it, why it is listed, when it was last served and what
 *  it was written from. Memoised, so a tick draws one row again. */
const Row = memo(function Row({
  group,
  row,
  namespace,
  active,
  lowered,
  checked,
  onToggle,
  onOpen,
}: {
  group: CleanUpGroup;
  row: CleanUpRow;
  namespace: string;
  active: boolean;
  /** Its confidence was lowered here: it is not taken again. */
  lowered: boolean;
  checked: boolean;
  /** Null for a caller who can change nothing here. */
  onToggle: ((memoryId: string, range: boolean) => void) | null;
  onOpen: (row: CleanUpRow) => void;
}) {
  const whyId = useId();
  return (
    <ListRow
      data-focus-key={focusKey(group, row.memory_id)}
      active={active}
      checked={checked}
      leading={
        onToggle && (
          <Checkbox
            checked={checked}
            disabled={lowered}
            aria-label={`Select ${row.memory_key}`}
            aria-describedby={whyId}
            onClick={(e) => {
              e.stopPropagation();
              onToggle(row.memory_id, e.shiftKey);
            }}
            className="list-row-control"
          />
        )
      }
    >
      <button
        type="button"
        data-row-open=""
        aria-describedby={whyId}
        onClick={() => onOpen(row)}
        className="list-row-open block max-w-full break-all font-mono text-sm"
      >
        {row.memory_key}
      </button>
      <div className="mt-1 flex flex-col gap-x-4 gap-y-0.5 text-xs text-text-muted sm:flex-row sm:flex-wrap">
        <span id={whyId}>
          {row.reason}
          {lowered && ` · ${LOWERED}`}
        </span>
        {row.last_served_on && <span>{lastServed(row.last_served_on)}</span>}
        {row.source_ref && <Source reference={row.source_ref} namespace={namespace} />}
      </div>
    </ListRow>
  );
});

const CONVERSATION = "conversation:";

/** What a memory was written from: a link where it has a page to open. */
function Source({ reference, namespace }: { reference: string; namespace: string }) {
  const link = displayLink(reference);
  const page = reference.startsWith(CONVERSATION)
    ? { view: "sessions" as const, query: { thread: reference.slice(CONVERSATION.length) } }
    : referencePage(reference);
  if (!link && !page) return <span className="min-w-0 break-all font-mono">{reference}</span>;
  return (
    <span className="list-row-control min-w-0 break-all">
      {link ? (
        <ExternalLink href={link} size="sm">
          {link}
        </ExternalLink>
      ) : (
        page && (
          <PageLink {...page} namespace={namespace} label={`Open ${reference}`}>
            {reference}
          </PageLink>
        )
      )}
    </span>
  );
}
