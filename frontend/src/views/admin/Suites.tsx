// The Regression suites page: a namespace's suites with New suite and Retire, and one
// suite at its address (`?suite=<name>`), where the keys and documents it covers and its
// cases are edited and
// the draft cases agents filed are added or dismissed. Edits are unpublished changes
// until Publish sends them as one revision, on the revision the page read. Every name,
// count and revision shown is the server's.
import { useId, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { Switch } from "@clickhouse/click-ui/Switch";
import { Table } from "@clickhouse/click-ui/Table";
import {
  documentsIgnored,
  getSuite,
  listSuites,
  publishSuite,
  retireSuite,
  type SuiteCase,
  type SuiteDetail,
  type SuiteDocument,
  type SuiteHead,
} from "../../api/suites";
import { NameBadge } from "../../components/AgentBadge";
import { confirmAction } from "../../components/ConfirmDialog";
import { ScopeBadge } from "../../components/ScopeBadge";
import { TableSkeleton } from "../../components/Skeleton";
import { errorToastMs, toast, toastError } from "../../components/Toast";
import { Alert, ExternalLink, ListTime, Loading, PageHeader, SectionHeading, Unavailable } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { RowMenu } from "../../components/ui/RowMenu";
import { PageContainer } from "../../layout/PageContainer";
import { docsUrl } from "../../lib/docsLinks";
import { errorLine } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { readBackLabel } from "../../lib/place";
import { useIdentity, useStore } from "../../lib/state";
import {
  applyChanges,
  bothChanged,
  changeCount,
  documentProblem,
  NO_CHANGES,
  rebase,
  setRequired,
  removeCase,
  saveCase,
  setName,
  type SuiteChanges,
  unreadDocuments,
} from "../../lib/suiteChanges";
import { useLeaveGuard } from "../../lib/useLeaveGuard";
import { useOpReason } from "../../lib/useOpReason";
import { useRowNav } from "../../lib/useRowNav";
import { useUrlParam } from "../../lib/useUrlParam";
import { NewSuiteDialog, NOT_SERVED } from "./NewSuiteDialog";
import { KINDS, kindLabel } from "../../lib/suiteCaseWords";
import { SuiteCaseForm } from "./SuiteCaseForm";
import { SuiteDrafts } from "./SuiteDrafts";
import { SELECTION, SelectionField } from "./SuiteSelection";

const PAGE = "Regression suites";
/** The names of one selection a list row shows before it counts the rest. */
const ROW_NAMES = 3;

type Covered = Pick<SuiteHead, "memory_keys" | "memory_key_prefixes" | "source_uris" | "source_uri_prefixes">;

/** A suite that covers no key and no document: retired. */
const coversNothing = (s: Covered) =>
  s.memory_keys.length +
    s.memory_key_prefixes.length +
    (s.source_uris?.length ?? 0) +
    (s.source_uri_prefixes?.length ?? 0) ===
  0;

/** "2 Expected answer · 1 Must not state", from the server's counts by kind. */
function casesByKind(counts: Record<string, number>): string {
  const known: string[] = KINDS.map(([kind]) => kind);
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
  return <p className={MUTED_LINE}>{NOT_SERVED}</p>;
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
  // The suite whose retirement left its document selection in force.
  const [kept, setKept] = useState<string | null>(null);
  const [retiring, setRetiring] = useState(false);
  const [creating, setCreating] = useState(false);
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
      message: `This suite will cover no key and no document. Its cases stay stored until the namespace is erased. Results recorded for revision ${fmtInt(row.revision)} stop counting.`,
      confirmLabel: "Retire",
      danger: true,
    });
    if (!ok) return;
    setChanged(null);
    setKept(null);
    setRetiring(true);
    try {
      // The list holds no case: the cases are read, then published on the revision the
      // row showed, so a suite published since is refused and stays as it is.
      const head = await getSuite(identity, row.suite);
      const answer = head.found ? await retireSuite(identity, row.suite, row.revision, head) : null;
      if (answer === null || answer.conflict) setChanged(row.suite);
      // A server a release behind names the empty document lists it did not take: the
      // selection stays in force on a server that holds one.
      else if (documentsIgnored(answer)) setKept(row.suite);
      else toast(`${row.suite} retired`);
      setReload((n) => n + 1);
    } catch (e) {
      if (isOpAbsent(e)) setRead({ at: reload, suites: [], error: e });
      else toastError(`Couldn't retire ${row.suite}`, e);
    } finally {
      setRetiring(false);
    }
  };

  // New suite is the header's action once the list has rows; the empty list offers it
  // in the rows' place, and a list that could not be read offers neither.
  const listed = !reason && read !== null && read.error == null && read.suites.length > 0;
  const header = (
    <PageHeader
      title={PAGE}
      actions={
        listed && (
          <Button type="primary" htmlType="button" iconLeft="plus" onClick={() => setCreating(true)}>
            New suite
          </Button>
        )
      }
    >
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

  const open = (suite: string) => navigate("admin:suites", { query: { suite }, back: PAGE });
  return (
    <PageContainer>
      {header}
      {creating && (
        <NewSuiteDialog
          onClose={() => setCreating(false)}
          onCreated={(suite, revision, ignored) => {
            const made = `${suite} created at revision ${fmtInt(revision)}`;
            if (ignored) {
              // The suite's page opens without the documents typed here: the line says
              // why, and stays long enough to be read.
              const line = `${made} without its documents: this server runs a release that does not hold a document selection. Add them on the suite's page once the server is upgraded.`;
              toast(line, "info", { durationMs: errorToastMs(line) });
            } else toast(made);
            open(suite);
          }}
        />
      )}
      {changed !== null && (
        <Alert
          role="alert"
          state="warning"
          className="mb-3"
          text={`${changed} changed since this list was read, so it was not retired.`}
        />
      )}
      {kept !== null && (
        <Alert
          role="alert"
          state="warning"
          className="mb-3"
          text={`${kept} still covers its documents. This server did not take the document selection: it runs a release that does not hold one. Retire it again once the server is upgraded.`}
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
          description="A regression suite holds the cases a change to this namespace's memory must not break. Create one here, or publish it from a file."
          action={{ label: "New suite", onClick: () => setCreating(true) }}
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
                          onClick={() => open(row.suite)}
                        >
                          {row.suite}
                        </Link>
                        {retired && <div className="text-xs text-text-muted">Covers nothing</div>}
                        {row.required && <div className="text-xs text-text-muted">Required</div>}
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
                        <Names label="Documents" names={row.source_uris ?? []} />
                        <Names label="Document prefixes" names={row.source_uri_prefixes ?? []} />
                      </div>
                    ),
                    overflowMode: "wrap",
                  },
                  {
                    label: (
                      <div className="min-w-0">
                        {casesByKind(row.case_counts) || DASH}
                        {(row.pending_drafts ?? 0) > 0 && (
                          <div className="text-xs text-text-muted">{plural(row.pending_drafts ?? 0, "draft case")}</div>
                        )}
                      </div>
                    ),
                    overflowMode: "wrap" as const,
                  },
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

/** A publish refused as stale: the revision the suite moved to, and the cases changed
 *  both here and there. */
interface Moved {
  revision: number;
  both: string[];
}

const plural = (n: number, one: string) => `${fmtInt(n)} ${n === 1 ? one : `${one}s`}`;

function SuitePage({ name }: { name: string }) {
  const identity = useIdentity();
  const navigate = useStore((s) => s.navigate);
  const reason = useOpReason("knowledge.suites.get", identity.namespace);
  const [retry, setRetry] = useState(0);
  const [read, setRead] = useState<SuiteRead | null>(null);
  // The unpublished changes, made on the revision `read` holds. They live in this
  // component, which is keyed by the namespace and the suite: another scope starts with
  // none, and a reload drops them after the browser's own prompt.
  const [changes, setChanges] = useState<SuiteChanges>(NO_CHANGES);
  const [moved, setMoved] = useState<Moved | null>(null);
  // A publish found the suite gone (its namespace was erased): the changes had no suite
  // to go to.
  const [gone, setGone] = useState(false);
  // Why the last Publish wrote nothing, in the server's words.
  const [refusal, setRefusal] = useState<string | null>(null);
  // The requirement the last Publish sent, when the answer does not hold it.
  const [untaken, setUntaken] = useState<boolean | null>(null);
  // The last Publish stated a document selection the server named as ignored.
  const [ignored, setIgnored] = useState(false);
  // The case form holds text that is not one of the changes yet.
  const [drafting, setDrafting] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);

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

  const count = changeCount(changes);
  const unsent = [count > 0 && plural(count, "unpublished change"), drafting && "a case that is not saved"].filter(
    Boolean,
  );
  useLeaveGuard(unsent.length > 0, () =>
    confirmAction({
      title: "Discard unpublished changes?",
      message: `${name} has ${unsent.join(" and ")}. Leaving this page discards ${count + Number(drafting) === 1 ? "it" : "them"}.`,
      confirmLabel: "Discard",
      cancelLabel: "Keep editing",
      danger: true,
    }),
  );
  const edit = (next: SuiteChanges) => {
    setChanges(next);
    // The alert about a newer revision is about the changes kept on it: it goes with them.
    if (changeCount(next) === 0) setMoved(null);
  };
  const next = detail ? applyChanges(detail, changes) : null;
  const unavailable =
    count === 0
      ? "This suite has no unpublished changes."
      : detail && next && (unreadDocuments(next, detail) ?? documentProblem(next, detail));

  const publish = async () => {
    if (!detail || !next) return;
    setBusy(true);
    setRefusal(null);
    setUntaken(null);
    setIgnored(false);
    try {
      const answer = await publishSuite(identity, name, detail.revision, next);
      if (answer.conflict) {
        // The suite moved. Its head is read and the changes are kept, read again on it:
        // nothing goes out under the newer revision before a second Publish.
        const head = await getSuite(identity, name);
        const again = head.found ? rebase(head, changes) : NO_CHANGES;
        const kept = changeCount(again) > 0;
        if (head.found && !kept) toast(`Revision ${fmtInt(head.revision)} already holds these changes.`, "info");
        setMoved(head.found && kept ? { revision: head.revision, both: bothChanged(detail, head, changes) } : null);
        setGone(!head.found);
        setChanges(again);
        setRead({ detail: head, error: null });
      } else {
        toast(
          answer.written
            ? `Published revision ${fmtInt(answer.revision)}`
            : "Nothing changed: the suite already holds these changes.",
          answer.written ? "ok" : "info",
        );
        setMoved(null);
        setChanges(NO_CHANGES);
        // A server a release behind ignores the requirement and answers without one.
        setUntaken(next.required !== undefined && answer.required !== next.required ? next.required : null);
        // A server a release behind names the document lists it did not take.
        const dropped = documentsIgnored(answer);
        setIgnored(dropped);
        // What was sent is the suite now, with the requirement the answer holds and without
        // a document selection the server ignored; the read after it brings who wrote it
        // and when.
        const required = answer.required ?? detail.required;
        const { source_uris, source_uri_prefixes } = dropped ? detail : { ...detail, ...next };
        setRead({
          detail: { ...detail, ...next, source_uris, source_uri_prefixes, required, revision: answer.revision },
          error: null,
        });
        setRetry((n) => n + 1);
      }
    } catch (e) {
      // The server's words (the case and the field, the key and the other suite, or to
      // retry), with the changes kept.
      setRefusal(isOpAbsent(e) ? NOT_SERVED : errorLine(e));
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };

  // The way back: the entry the row was opened from (its scroll and focus restored), else
  // the list, for a page a link or a reload opened. With unpublished changes either asks.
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
      <PageHeader
        title={detail ? name : PAGE}
        tab={detail ? PAGE : undefined}
        actions={
          detail && (
            <Unavailable reason={unavailable}>
              <Button type="primary" htmlType="button" onClick={() => setConfirming(true)}>
                {count > 0 ? `Publish (${fmtInt(count)})` : "Publish"}
              </Button>
            </Unavailable>
          )
        }
      >
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </span>
      </PageHeader>
      {reason && <p className={MUTED_LINE}>{reason}</p>}
      {/* One state for a name the namespace does not hold, and nothing of the address in it. */}
      {missing &&
        (gone ? (
          <Alert
            role="alert"
            state="warning"
            text="This suite no longer exists in this namespace, so your changes were not published."
          />
        ) : (
          <Alert role="status" state="info" text="No regression suite with this name in this namespace." />
        ))}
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
      {detail && moved && count > 0 && (
        <Alert
          role="alert"
          state="warning"
          className="mb-3"
          text={
            `${name} was published while you were editing and is now at revision ${fmtInt(moved.revision)}. ` +
            `Your ${count === 1 ? "change is" : "changes are"} kept and now ${count === 1 ? "applies" : "apply"} to that revision. ` +
            (moved.both.length > 0
              ? `Changed here and there: ${moved.both.join(", ")}. Check ${moved.both.length === 1 ? "it" : "them"}, then publish again.`
              : "Publish again to send them.")
          }
        />
      )}
      {detail && refusal && (
        <Alert
          role="alert"
          state="danger"
          className="mb-3"
          text={`Couldn't publish, and your changes are kept. ${refusal}`}
        />
      )}
      {detail && untaken !== null && (
        <Alert
          role="alert"
          state="warning"
          className="mb-3"
          text={
            untaken
              ? "This server did not take the requirement: it runs a release that does not check a required suite. A write of new text or an acceptance on these keys needs no results. Turn it on again once the server is upgraded."
              : "This server did not turn the requirement off: it runs a release that does not read it. The suite is still required, and a server on the newer release still holds writes of new text on these keys. Turn it off again once the server is upgraded."
          }
        />
      )}
      {detail && ignored && (
        <Alert
          role="alert"
          state="warning"
          className="mb-3"
          text="This server did not take the document selection: it runs a release that does not hold one. Publish it again once the server is upgraded."
        />
      )}
      {detail && next && (
        <SuiteBody
          name={name}
          detail={detail}
          next={next}
          changes={changes}
          onChange={edit}
          onDrafting={setDrafting}
          // The draft leaves this read alone: a second read here would move the
          // unpublished changes to a newer revision unseen.
          onDismissed={(caseId) =>
            setRead({
              detail: { ...detail, drafts: (detail.drafts ?? []).filter((d) => d.case_id !== caseId) },
              error: null,
            })
          }
        />
      )}
      {confirming && detail && (
        <PublishDialog
          name={name}
          revision={detail.revision}
          changes={changes}
          required={next?.required ?? detail.required ?? false}
          busy={busy}
          onCancel={() => setConfirming(false)}
          onPublish={() => void publish()}
        />
      )}
    </PageContainer>
  );
}

/** The switch that makes a suite's checks a condition of every write of new text under its keys
 *  and its documents. */
const REQUIRE_LABEL = "Require passing results for new text under these keys and documents";

/** What Publish is about to send, by kind of change, before it sends it. */
function PublishDialog({
  name,
  revision,
  changes,
  required,
  busy,
  onCancel,
  onPublish,
}: {
  name: string;
  /** The revision the changes were made on, which this publish replaces. */
  revision: number;
  changes: SuiteChanges;
  /** Whether the suite is required once this is published. */
  required: boolean;
  busy: boolean;
  onCancel: () => void;
  onPublish: () => void;
}) {
  const cases = (change: "add" | "edit" | "remove") =>
    changes.cases
      .filter((c) => c.change === change)
      .map((c) => c.case_id)
      .sort();
  const groups: Array<[string, string[]]> = [
    ["Cases added", cases("add")],
    ["Cases edited", cases("edit")],
    ["Cases removed", cases("remove")],
    ["Memory keys added", changes.keys.added],
    ["Memory keys removed", changes.keys.removed],
    ["Key prefixes added", changes.prefixes.added],
    ["Key prefixes removed", changes.prefixes.removed],
    ["Documents added", changes.documents.added],
    ["Documents removed", changes.documents.removed],
    ["Document prefixes added", changes.documentPrefixes.added],
    ["Document prefixes removed", changes.documentPrefixes.removed],
    [REQUIRE_LABEL, changes.required === undefined ? [] : [changes.required ? "Turned on" : "Turned off"]],
  ];
  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onCancel()}
      title={`Publish ${name}?`}
      description={`These changes are published together, as the suite's next revision. Results recorded for revision ${fmtInt(revision)} stop counting${required ? `; every write of new text under these keys and documents is refused until results are recorded for revision ${fmtInt(revision + 1)}` : ""}.`}
      className="w-full max-w-[520px]"
    >
      <div className="space-y-3">
        {groups
          .filter(([, names]) => names.length > 0)
          .map(([label, names]) => (
            <div key={label}>
              <div className="text-xs text-text-muted">{label}</div>
              <ul aria-label={label} className="m-0 list-none space-y-0.5 p-0">
                {names.map((n) => (
                  <li key={n} className={label === REQUIRE_LABEL ? "text-sm" : "break-all font-mono text-sm"}>
                    {n}
                  </li>
                ))}
              </ul>
            </div>
          ))}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
        <Button type="primary" htmlType="button" loading={busy} onClick={onPublish}>
          Publish
        </Button>
      </ModalFooter>
    </Modal>
  );
}

const CASE_HEADERS = [
  { label: "Case" },
  { label: "Kind", width: "150px" },
  { label: "Prompt" },
  { label: <span className="sr-only">Actions</span>, width: "56px" },
];

/** What a case's row says of its unpublished change. */
const CHANGE_WORDS = { add: "Added", edit: "Edited", remove: "Removed" } as const;

/** A suite as Publish would leave it: who wrote the revision it was read at, what it
 *  covers and its cases, each of them editable, and the draft cases filed for it. A
 *  removed published case stays listed until Publish, so it can be put back. */
function SuiteBody({
  name,
  detail,
  next,
  changes,
  onChange,
  onDrafting,
  onDismissed,
}: {
  name: string;
  /** The revision the page read. */
  detail: SuiteDetail;
  /** `detail` with the changes. */
  next: SuiteDocument;
  changes: SuiteChanges;
  onChange: (next: SuiteChanges) => void;
  /** Whether the case form holds typed text that is not saved. */
  onDrafting: (drafting: boolean) => void;
  /** A draft case was dismissed. */
  onDismissed: (caseId: string) => void;
}) {
  const panels = useId();
  // The case the dialog holds: an id, or null for a case being added.
  const [editing, setEditing] = useState<{ caseId: string | null } | null>(null);
  const change = new Map(changes.cases.map((c) => [c.case_id, c.change]));
  const published = (caseId: string) => detail.cases.some((c) => c.case_id === caseId);
  // A draft added to the suite is one of its cases until Publish, or until it is removed.
  const drafted = (caseId: string) => (detail.drafts ?? []).some((d) => d.case_id === caseId);
  const drafts = (detail.drafts ?? []).filter((d) => !next.cases.some((c) => c.case_id === d.case_id));
  const rows = [...next.cases, ...detail.cases.filter((c) => change.get(c.case_id) === "remove")].sort((a, b) =>
    a.case_id < b.case_id ? -1 : 1,
  );
  const edited = editing?.caseId == null ? null : (next.cases.find((c) => c.case_id === editing.caseId) ?? null);
  // The four selections as Publish would leave them: the document lists are the suite's
  // own while no change states them.
  const covered = {
    memory_keys: next.memory_keys,
    memory_key_prefixes: next.memory_key_prefixes,
    source_uris: next.source_uris ?? detail.source_uris ?? [],
    source_uri_prefixes: next.source_uri_prefixes ?? detail.source_uri_prefixes ?? [],
  };
  const selection = (which: keyof typeof SELECTION, base: string[]) => ({
    onAdd: (n: string) => onChange({ ...changes, [which]: setName(base, changes[which], n, true) }),
    onRemove: (n: string) => onChange({ ...changes, [which]: setName(base, changes[which], n, false) }),
  });
  // Restore puts a removed published case back as it was published. Text that was never
  // published (an added case, an edit) has nothing to come back from, so its removal asks.
  const remove = async (caseId: string) => {
    const unpublished = change.get(caseId);
    const sure =
      !unpublished ||
      (await confirmAction({
        title: `Remove ${caseId}?`,
        message: drafted(caseId)
          ? "This case goes back to Draft cases as it was drafted: what you changed in it is discarded."
          : unpublished === "add"
            ? "This case is not published, so removing it discards its text."
            : "Its unpublished edit is discarded: Restore brings back the published case.",
        confirmLabel: "Remove",
        danger: true,
      }));
    if (sure) onChange(removeCase(detail, changes, caseId));
  };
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
      <section aria-labelledby={`${panels}covers`} className="space-y-3">
        <SectionHeading id={`${panels}covers`} level={2} label="Covers" />
        {coversNothing(covered) && (
          <p className={MUTED_LINE}>
            {coversNothing(detail)
              ? "Covers nothing. This suite is retired: add a memory key, a key prefix or a document address and publish to cover again."
              : "Published like this, the suite covers nothing and is retired."}
          </p>
        )}
        <SelectionField {...SELECTION.keys} names={next.memory_keys} {...selection("keys", detail.memory_keys)} />
        <SelectionField
          {...SELECTION.prefixes}
          names={next.memory_key_prefixes}
          {...selection("prefixes", detail.memory_key_prefixes)}
        />
        <SelectionField
          {...SELECTION.documents}
          names={covered.source_uris}
          {...selection("documents", detail.source_uris ?? [])}
        />
        <SelectionField
          {...SELECTION.documentPrefixes}
          names={covered.source_uri_prefixes}
          {...selection("documentPrefixes", detail.source_uri_prefixes ?? [])}
        />
        <div>
          <Switch
            label={REQUIRE_LABEL}
            checked={next.required ?? detail.required ?? false}
            onCheckedChange={(on) => onChange(setRequired(detail, changes, on === true))}
            aria-describedby={`${panels}required`}
          />
          <p id={`${panels}required`} className={`${MUTED_LINE} mt-1`}>
            Every write of new text under these keys and documents is refused until passing results are recorded for
            that text: a direct write, an update, a restore, a copy, an accepted proposal and a promotion to shared
            memory, and a document upload, edit, restore, move or sync.
          </p>
        </div>
      </section>
      <section aria-labelledby={`${panels}cases`}>
        <SectionHeading
          id={`${panels}cases`}
          level={2}
          label="Cases"
          count={next.cases.length}
          actions={
            <Button type="secondary" htmlType="button" iconLeft="plus" onClick={() => setEditing({ caseId: null })}>
              Add case
            </Button>
          }
        />
        {rows.length === 0 ? (
          <p className={MUTED_LINE}>This suite holds no case.</p>
        ) : (
          <Table
            aria-label="Cases"
            size="sm"
            headers={CASE_HEADERS}
            rows={rows.map((c) => {
              const state = change.get(c.case_id);
              const gone = state === "remove";
              return {
                id: c.case_id,
                items: [
                  {
                    label: (
                      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                        {gone ? (
                          <span className="min-w-0 break-all font-mono text-xs text-text-muted">{c.case_id}</span>
                        ) : (
                          <Link
                            component="button"
                            type="button"
                            size="sm"
                            weight="mono"
                            className="min-w-0 max-w-full break-all text-left"
                            onClick={() => setEditing({ caseId: c.case_id })}
                          >
                            {c.case_id}
                          </Link>
                        )}
                        {state && <Badge size="sm" state="neutral" text={CHANGE_WORDS[state]} />}
                      </div>
                    ),
                    overflowMode: "wrap",
                  },
                  { label: kindLabel(c.kind) },
                  {
                    label: <p className="m-0 line-clamp-2 whitespace-pre-wrap wrap-anywhere">{c.prompt}</p>,
                    overflowMode: "wrap",
                  },
                  {
                    label: (
                      <RowMenu
                        name={c.case_id}
                        items={
                          gone
                            ? [
                                {
                                  label: "Restore",
                                  onSelect: () =>
                                    onChange({
                                      ...changes,
                                      cases: changes.cases.filter((x) => x.case_id !== c.case_id),
                                    }),
                                },
                              ]
                            : [{ label: "Remove", danger: true, onSelect: () => void remove(c.case_id) }]
                        }
                      />
                    ),
                  },
                ],
              };
            })}
          />
        )}
      </section>
      <SuiteDrafts
        suite={name}
        drafts={drafts}
        onAdd={(draft) => onChange(saveCase(detail, changes, draft.case, null))}
        onDismissed={onDismissed}
      />
      {editing && (
        <SuiteCaseForm
          suiteCase={edited}
          published={edited !== null && published(edited.case_id)}
          drafted={edited !== null && drafted(edited.case_id)}
          others={next.cases.map((c) => c.case_id).filter((caseId) => caseId !== edited?.case_id)}
          onSave={(saved: SuiteCase) => {
            onChange(saveCase(detail, changes, saved, edited?.case_id ?? null));
            setEditing(null);
          }}
          onClose={() => setEditing(null)}
          onDrafting={onDrafting}
        />
      )}
    </div>
  );
}
