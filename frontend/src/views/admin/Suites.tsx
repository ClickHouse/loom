// The Regression suites page: a namespace's suites, one suite's selection and cases at its
// address (`?suite=<name>`), and Retire. Every name, count and revision shown is the
// server's; a suite is created and changed from a file.
import { useId, useState } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { getSuite, listSuites, retireSuite, type SuiteCase, type SuiteDetail, type SuiteHead } from "../../api/suites";
import { NameBadge } from "../../components/AgentBadge";
import { confirmAction } from "../../components/ConfirmDialog";
import { ScopeBadge } from "../../components/ScopeBadge";
import { TableSkeleton } from "../../components/Skeleton";
import { toast, toastError } from "../../components/Toast";
import { Alert, ExternalLink, ListTime, Loading, PageHeader, SectionHeading } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { RowMenu } from "../../components/ui/RowMenu";
import { PageContainer } from "../../layout/PageContainer";
import { docsUrl } from "../../lib/docsLinks";
import { ApiError } from "../../lib/errors";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { readBackLabel } from "../../lib/place";
import { useIdentity, useStore } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";
import { useRowNav } from "../../lib/useRowNav";
import { useUrlParam } from "../../lib/useUrlParam";

const PAGE = "Regression suites";
/** The keys, or the prefixes, a list row names before it counts the rest. */
const ROW_NAMES = 3;

/** A case's kind in words, in the order the counts are read. A kind this build does not
 *  hold shows under the server's name for it. */
const KINDS: ReadonlyArray<[string, string]> = [
  ["expect", "Expected answer"],
  ["decline", "Should decline"],
  ["must_not_state", "Must not state"],
];
const kindLabel = (kind: string) => KINDS.find(([k]) => k === kind)?.[1] ?? kind;

/** A suite that covers no key: retired. */
const coversNothing = (s: Pick<SuiteHead, "memory_keys" | "memory_key_prefixes">) =>
  s.memory_keys.length === 0 && s.memory_key_prefixes.length === 0;

/** "2 Expected answer · 1 Must not state", from the server's counts by kind. */
function casesByKind(counts: Record<string, number>): string {
  const known = KINDS.map(([kind]) => kind);
  const kinds = [...known, ...Object.keys(counts).filter((k) => !known.includes(k))];
  return kinds
    .filter((k) => (counts[k] ?? 0) > 0)
    .map((k) => `${fmtInt(counts[k])} ${kindLabel(k)}`)
    .join(" · ");
}

const DASH = <span className="text-text-muted">—</span>;
const MUTED_LINE = "m-0 text-sm text-text-muted";

/** What the page says in place of its content on a server that does not serve suites (a
 *  replica of the build before this one, during a rolling upgrade): one line, with no
 *  Retry and no action. */
function NotServed() {
  return <p className={MUTED_LINE}>Regression suites are not available on this deployment yet.</p>;
}

export function Suites() {
  // A namespace switch drops `?suite=` and draws the page again.
  const identity = useIdentity();
  // The open suite is the address's (`?suite=`): a row opened here, Back and Forward, a
  // reload and a copied link all show the same page.
  const name = useUrlParam("suite");
  // Keyed by the namespace: nothing read for one namespace is drawn under another.
  const scope = `${identity.org}/${identity.namespace}`;
  return name === null ? <SuiteList key={scope} /> : <SuitePage key={`${scope}/${name}`} name={name} />;
}

/** The list's answer, or its failure, with the read it answers. */
interface ListRead {
  at: number;
  suites: SuiteHead[];
  error: unknown;
}

const HEADERS = [
  { label: "Suite" },
  { label: "Covers" },
  { label: "Cases" },
  { label: "Revision", width: "90px" },
  { label: "Written", width: "170px" },
  { label: <span className="sr-only">Actions</span>, width: "56px" },
];

/** The first few names of a selection, then how many more there are. */
function Names({ label, names }: { label: string; names: string[] }) {
  if (names.length === 0) return null;
  const more = names.length - ROW_NAMES;
  return (
    <div className="min-w-0">
      <span className="text-text-muted">{label} </span>
      <span className="break-all font-mono">{names.slice(0, ROW_NAMES).join(" · ")}</span>
      {more > 0 && <span className="text-text-muted"> and {fmtInt(more)} more</span>}
    </div>
  );
}

function SuiteList() {
  const identity = useIdentity();
  const navigate = useStore((s) => s.navigate);
  // Why the caller cannot read the list; with a reason the page says it and reads nothing.
  const reason = useOpReason("knowledge.suites.list", identity.namespace);
  const [reload, setReload] = useState(0);
  const [read, setRead] = useState<ListRead | null>(null);
  // The suite a publish refused as stale, until the next Retire.
  const [changed, setChanged] = useState<string | null>(null);
  const [retiring, setRetiring] = useState(false);
  const rowNav = useRowNav();

  useAbortableEffect(
    async (signal, live) => {
      if (reason) return;
      try {
        const answer = await listSuites(identity, { signal });
        if (live()) setRead({ at: reload, suites: answer.suites ?? [], error: null });
      } catch (e) {
        if (live()) setRead({ at: reload, suites: [], error: e });
      }
    },
    [identity.org, identity.namespace, reload, reason],
  );

  const retire = async (row: SuiteHead) => {
    const ok = await confirmAction({
      title: `Retire ${row.suite}?`,
      message: "This suite will cover no key. Its cases stay stored until the namespace is erased.",
      confirmLabel: "Retire",
      danger: true,
    });
    if (!ok) return;
    setChanged(null);
    setRetiring(true);
    try {
      // The list holds no case: the cases are read, then published on the revision the
      // row showed, so a suite published since is refused and stays as it is.
      const head = await getSuite(identity, row.suite);
      const answer = head.found ? await retireSuite(identity, row.suite, row.revision, head.cases) : null;
      if (answer === null || answer.conflict) setChanged(row.suite);
      else toast(`${row.suite} retired`);
      setReload((n) => n + 1);
    } catch (e) {
      if (isOpAbsent(e)) setRead({ at: reload, suites: [], error: e });
      else toastError(`Couldn't retire ${row.suite}`, e);
    } finally {
      setRetiring(false);
    }
  };

  const header = (
    <PageHeader title={PAGE}>
      <span className="hidden sm:contents">
        <ScopeBadge kind="namespace" value={identity.namespace} />
      </span>
    </PageHeader>
  );
  if (reason || (read?.error != null && isOpAbsent(read.error))) {
    return (
      <PageContainer>
        {header}
        {reason ? <p className={MUTED_LINE}>{reason}</p> : <NotServed />}
      </PageContainer>
    );
  }

  const open = (row: SuiteHead) => navigate("admin:suites", { query: { suite: row.suite }, back: PAGE });
  return (
    <PageContainer>
      {header}
      {changed !== null && (
        <Alert
          role="alert"
          state="warning"
          className="mb-3"
          text={`${changed} changed since this list was read, so it was not retired.`}
        />
      )}
      {read?.error != null ? (
        <ListState
          kind="error"
          things="regression suites"
          error={read.error}
          onRetry={() => {
            // The failed read is dropped, so the read in flight shows in its place.
            setRead(null);
            setReload((n) => n + 1);
          }}
        />
      ) : read?.suites.length === 0 ? (
        <ListState
          kind="empty"
          icon="double-check"
          title="No regression suites"
          description="A regression suite holds the cases a change to this namespace's memory must not break. A suite is published from a file."
        >
          <div className="mt-2 text-sm">
            <ExternalLink href={docsUrl("features/regression-suites.md", "maintain-a-suite-from-a-file")}>
              Publish a suite from a file
            </ExternalLink>
          </div>
        </ListState>
      ) : (
        <div ref={rowNav}>
          <Table
            aria-label={PAGE}
            aria-busy={read === null || read.at !== reload || undefined}
            noDataMessage={read === null ? <TableSkeleton label="Loading regression suites" /> : undefined}
            size="sm"
            headers={HEADERS}
            rows={(read?.suites ?? []).map((row) => {
              const retired = coversNothing(row);
              return {
                id: row.suite,
                items: [
                  {
                    label: (
                      <div className="min-w-0">
                        <Link
                          component="button"
                          type="button"
                          data-row-open=""
                          // Back from the suite puts the focus on this row again.
                          data-focus-key={`suite:${row.suite}`}
                          size="sm"
                          weight="mono"
                          className="min-w-0 max-w-full break-all text-left"
                          onClick={() => open(row)}
                        >
                          {row.suite}
                        </Link>
                        {retired && <div className="text-xs text-text-muted">Covers nothing</div>}
                      </div>
                    ),
                    overflowMode: "wrap",
                  },
                  {
                    label: retired ? (
                      DASH
                    ) : (
                      <div className="min-w-0 text-xs">
                        <Names label="Keys" names={row.memory_keys} />
                        <Names label="Prefixes" names={row.memory_key_prefixes} />
                      </div>
                    ),
                    overflowMode: "wrap",
                  },
                  { label: casesByKind(row.case_counts) || DASH, overflowMode: "wrap" as const },
                  { label: <span className="tabular">{fmtInt(row.revision)}</span> },
                  {
                    label: (
                      <div className="min-w-0">
                        <ListTime time={row.written_at} quiet />
                        {/* A flex box, so a long name is cut at the cell's width. */}
                        {row.written_by && (
                          <div className="flex min-w-0">
                            <NameBadge name={row.written_by} quiet />
                          </div>
                        )}
                      </div>
                    ),
                    overflowMode: "wrap",
                  },
                  {
                    label: (
                      <RowMenu
                        name={row.suite}
                        items={[
                          {
                            label: "Retire…",
                            danger: true,
                            disabled: retiring,
                            reason: retired ? "This suite already covers nothing." : null,
                            onSelect: () => void retire(row),
                          },
                        ]}
                      />
                    ),
                  },
                ],
              };
            })}
          />
        </div>
      )}
    </PageContainer>
  );
}

/** One read of a suite, or its failure. */
interface SuiteRead {
  detail: SuiteDetail | null;
  error: unknown;
}

function SuitePage({ name }: { name: string }) {
  const identity = useIdentity();
  const navigate = useStore((s) => s.navigate);
  const reason = useOpReason("knowledge.suites.get", identity.namespace);
  const [retry, setRetry] = useState(0);
  const [read, setRead] = useState<SuiteRead | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      if (reason) return;
      try {
        const detail = await getSuite(identity, name, { signal });
        if (live()) setRead({ detail, error: null });
      } catch (e) {
        // A name the server refuses (422) is a name no suite has: the not-found state.
        const refused = e instanceof ApiError && e.status === 422;
        if (live()) setRead({ detail: null, error: refused ? null : e });
      }
    },
    [identity.org, identity.namespace, name, retry, reason],
  );
  const detail = !reason && read?.detail?.found ? read.detail : null;
  const missing = !reason && read !== null && read.error === null && detail === null;

  // The way back: the entry the row was opened from (its scroll and focus restored), else
  // the list, for a page a link or a reload opened.
  const back = readBackLabel();
  return (
    <PageContainer>
      <div className="mb-2">
        <Link
          component="button"
          type="button"
          size="sm"
          onClick={() => (back ? history.back() : navigate("admin:suites", { query: {} }))}
        >
          <Icon name="arrow-left" size="sm" aria-hidden="true" />
          Back to {back ?? PAGE}
        </Link>
      </div>
      <PageHeader title={detail ? name : PAGE} tab={detail ? PAGE : undefined}>
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </span>
      </PageHeader>
      {reason && <p className={MUTED_LINE}>{reason}</p>}
      {/* One state for a name the namespace does not hold, and nothing of the address in it. */}
      {missing && <Alert role="status" state="info" text="No regression suite with this name in this namespace." />}
      {!reason &&
        read?.error != null &&
        (isOpAbsent(read.error) ? (
          <NotServed />
        ) : (
          <ListState
            kind="error"
            things="this regression suite"
            error={read.error}
            onRetry={() => {
              setRead(null);
              setRetry((n) => n + 1);
            }}
          />
        ))}
      {!reason && read === null && <Loading label="Loading regression suite" />}
      {detail && <SuiteBody detail={detail} />}
    </PageContainer>
  );
}

const CASE_HEADERS = [{ label: "Case" }, { label: "Kind", width: "150px" }, { label: "Prompt" }];

/** A suite's current revision: who wrote it, what it covers, and its cases. */
function SuiteBody({ detail }: { detail: SuiteDetail }) {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const panels = useId();
  const toggle = (id: string) =>
    setOpen((was) => {
      const next = new Set(was);
      if (!next.delete(id)) next.add(id);
      return next;
    });
  return (
    <div className="space-y-5">
      <p className={MUTED_LINE}>
        Revision {fmtInt(detail.revision)}
        {detail.written_by && (
          <>
            , written by <span className="break-all font-mono text-xs">{detail.written_by}</span>
          </>
        )}{" "}
        <ListTime time={detail.written_at} />
      </p>
      <section aria-labelledby={`${panels}covers`}>
        <SectionHeading id={`${panels}covers`} level={2} label="Covers" />
        {coversNothing(detail) ? (
          <p className={MUTED_LINE}>Covers nothing. This suite is retired.</p>
        ) : (
          <div className="space-y-3">
            <Selection label="Memory keys" names={detail.memory_keys} />
            <Selection label="Key prefixes" names={detail.memory_key_prefixes} />
          </div>
        )}
      </section>
      <section aria-labelledby={`${panels}cases`}>
        <SectionHeading id={`${panels}cases`} level={2} label="Cases" count={detail.cases.length} />
        {detail.cases.length === 0 ? (
          <p className={MUTED_LINE}>This suite holds no case.</p>
        ) : (
          <Table
            aria-label="Cases"
            size="sm"
            headers={CASE_HEADERS}
            rows={detail.cases.map((c, i) => {
              const shown = open.has(c.case_id);
              const panel = `${panels}case-${i}`;
              return {
                id: c.case_id,
                items: [
                  {
                    label: (
                      <button
                        type="button"
                        aria-expanded={shown}
                        aria-controls={shown ? panel : undefined}
                        onClick={() => toggle(c.case_id)}
                        className="flex min-h-6 min-w-0 cursor-pointer items-center gap-1 text-left font-mono text-xs text-text underline-offset-2 hover:underline pointer-coarse:min-h-11"
                      >
                        <Icon
                          name={shown ? "chevron-down" : "chevron-right"}
                          size="xs"
                          aria-hidden="true"
                          className="shrink-0"
                        />
                        <span className="min-w-0 break-all">{c.case_id}</span>
                      </button>
                    ),
                    overflowMode: "wrap",
                  },
                  { label: kindLabel(c.kind) },
                  {
                    label: (
                      <div className="min-w-0">
                        <p className={`m-0 whitespace-pre-wrap wrap-anywhere ${shown ? "" : "line-clamp-2"}`}>
                          {c.prompt}
                        </p>
                        {shown && <CaseDetail id={panel} suiteCase={c} />}
                      </div>
                    ),
                    overflowMode: "wrap",
                  },
                ],
              };
            })}
          />
        )}
      </section>
    </div>
  );
}

/** One of a suite's two selections, whole, under its name. */
function Selection({ label, names }: { label: string; names: string[] }) {
  if (names.length === 0) return null;
  return (
    <div>
      <div className="text-xs text-text-muted">{label}</div>
      <ul aria-label={label} className="m-0 list-none space-y-0.5 p-0">
        {names.map((n) => (
          <li key={n} className="break-all font-mono text-sm">
            {n}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** What an open case row adds under its prompt: the expected behaviour or rubric, the
 *  withdrawn statement, and the origin runs the server served this caller, as text (a run
 *  of another namespace is not a link this page can promise opens). */
function CaseDetail({ id, suiteCase: c }: { id: string; suiteCase: SuiteCase }) {
  const origin = c.origin ?? [];
  return (
    <div id={id} className="mt-2 space-y-2">
      {c.expectation && <CaseField label="Expected behaviour or rubric">{c.expectation}</CaseField>}
      {c.withdrawn && <CaseField label="Withdrawn statement">{c.withdrawn}</CaseField>}
      {origin.length > 0 && (
        <div>
          <div className="text-xs text-text-muted">Origin runs</div>
          <ul aria-label="Origin runs" className="m-0 list-none p-0">
            {origin.map((o) => (
              <li key={`${o.namespace}/${o.run_id}`} className="break-all font-mono text-xs">
                {o.namespace} / {o.run_id}
              </li>
            ))}
          </ul>
        </div>
      )}
      {!c.expectation && !c.withdrawn && origin.length === 0 && (
        <p className="m-0 text-xs text-text-muted">Nothing more is stored for this case.</p>
      )}
    </div>
  );
}

function CaseField({ label, children }: { label: string; children: string }) {
  return (
    <div>
      <div className="text-xs text-text-muted">{label}</div>
      <p className="m-0 whitespace-pre-wrap text-sm wrap-anywhere">{children}</p>
    </div>
  );
}
