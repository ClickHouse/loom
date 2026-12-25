/**
 * The credential inventory's rows, as every surface shows them: Users → Credentials, and
 * the pages where a namespace admin manages a source, a live registration, a query-history
 * registration, a repository or a tracker source. Each row is the server's
 * `credentials.list` row, with its kind's removal sentence, and the answer's line on uses
 * is printed above the rows. No row shows a value: the server never sends one.
 */
import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import {
  listCredentials,
  type CredentialEntry,
  type CredentialHolder,
  type CredentialKind,
  type CredentialsList,
  type HolderKind,
} from "../api/credentials";
import { ListTime } from "./ui/ListTime";
import { PageLink } from "./PageLink";
import { useAbortableEffect } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import { refusalLine } from "../lib/errorWords";
import {
  AGE_NOTE,
  KIND_LABEL,
  PROFILE_NOTE,
  REFERENCE_NOTE,
  REMOVAL_BY_KIND,
  ROOT_LABEL,
} from "../lib/credentialRemoval";
import { useStore, type View } from "../lib/state";

const ABSENT = "—";
// The holders one call may name (the server's cap) and the rows one page may hold.
export const HOLDERS_PER_CALL = 100;
const PAGE = 500;

/** The credential kinds a holder's own row can be: what a namespace page asks for. */
export const KINDS_OF_HOLDER: Record<HolderKind, CredentialKind[]> = {
  source: ["source", "push_source"],
  repository: ["repository"],
  registration: ["live_registration"],
  query_history_registration: ["query_history_registration"],
  tracker_source: ["tracker_source"],
};

function holderText(h: CredentialHolder): string {
  return h.namespace ? `${h.namespace}/${h.name}` : h.name;
}

/** The page where a holder's admins manage it, and the namespace it opens in: a source's
 *  and a live registration's Sources panel, the Library that lists a query-history
 *  registration, a repository's Access tab, and the Trackers list of Repositories. */
function holderPage(
  h: CredentialHolder,
  home: string,
): { view: View; query: Record<string, string>; namespace: string } {
  const ns = h.namespace ?? "";
  switch (h.kind) {
    case "source":
      return { view: "knowledge", query: { sources: "open" }, namespace: ns };
    case "registration":
      return { view: "knowledge", query: { sources: "open", sources_tab: "live" }, namespace: ns };
    case "query_history_registration":
      return { view: "knowledge", query: {}, namespace: ns };
    case "repository":
      return { view: "code", query: { repo: ns, tab: "access" }, namespace: home };
    case "tracker_source":
      return { view: "code", query: {}, namespace: home };
  }
}

function HolderLink({ holder }: { holder: CredentialHolder }) {
  const home = useStore((s) => s.identity?.namespace ?? "");
  const page = holderPage(holder, home);
  return (
    <PageLink view={page.view} query={page.query} namespace={page.namespace} mono={false}>
      {holderText(holder)}
    </PageLink>
  );
}

function useText(u: CredentialEntry["uses"][number]): string {
  const where = u.namespace ? `${u.namespace}/` : "";
  if (u.kind === "bot_role") return `${where}${u.name}=${u.role}`;
  if (u.kind === "tracker_namespace") return u.namespace;
  if (!u.namespace && u.kind === u.name) return u.kind.replaceAll("_", " ");
  return `${where}${u.name}`;
}

function referenceLine(row: CredentialEntry): string | null {
  const ref = row.reference;
  if (!ref) return null;
  if (ref.connection_id) {
    return `Worker ${ref.worker_id}, connection ${ref.connection_id}, generation ${ref.generation}.`;
  }
  if (ref.worker_subject || ref.profile_digest) {
    const digest = ref.profile_digest ? ref.profile_digest.slice(0, 12) : "unreadable";
    return `Sync-worker profile of ${ref.worker_subject || "an unreadable registration"} (digest ${digest}). ${PROFILE_NOTE}`;
  }
  return "Sync-worker profile: the registration could not be read.";
}

function FeedLine({ row }: { row: CredentialEntry }) {
  const feed = row.feed;
  if (!feed) return null;
  return (
    <div>
      Feed: {feed.reference}.{" "}
      {feed.last_run ? (
        <span>{feed.last_run[0].toUpperCase() + feed.last_run.slice(1)}.</span>
      ) : feed.last_run_at ? (
        <span>
          Last run by {feed.provider || "an unnamed provider"} <ListTime time={feed.last_run_at} quiet />:{" "}
          {feed.ok ? "ok" : `failed${feed.error ? ` (${feed.error})` : ""}`}.
        </span>
      ) : null}
    </div>
  );
}

/** One table of rows, under the answer's line on uses. With `linkHolders`, each holder
 *  links to the page where it is managed: a namespace page shows its own holders' rows. */
export function CredentialTable({
  rows,
  usesNote,
  label,
  linkHolders = false,
}: {
  rows: CredentialEntry[];
  usesNote: string;
  label: string;
  linkHolders?: boolean;
}) {
  return (
    <div className="space-y-2">
      <p className="m-0 text-xs text-text-muted">{usesNote}</p>
      <div className="overflow-x-auto">
        <table className="native-table text-xs" aria-label={label}>
          <thead>
            <tr>
              <th scope="col">Kind</th>
              <th scope="col">Owner</th>
              <th scope="col">Holder</th>
              <th scope="col">Verified scope</th>
              <th scope="col">Last verification</th>
              <th scope="col">Age</th>
              <th scope="col">Sealed under</th>
              <th scope="col">Uses</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <CredentialRow key={row.credential_id} row={row} linkHolder={linkHolders} />
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function CredentialRow({ row, linkHolder }: { row: CredentialEntry; linkHolder: boolean }) {
  const reference = row.held_by === "operator_secret_store";
  const refLine = referenceLine(row);
  return (
    <>
      <tr className="border-t border-border align-top">
        <td>
          {KIND_LABEL[row.kind] ?? row.kind}
          {row.org && row.owner_scope !== "deployment" ? <div className="text-text-muted">{row.org}</div> : null}
        </td>
        <td className="break-all">{row.owner || ABSENT}</td>
        <td className="break-all">
          {!row.holder ? ABSENT : linkHolder ? <HolderLink holder={row.holder} /> : holderText(row.holder)}
        </td>
        <td className="break-all">{row.scope.length ? row.scope.join(", ") : ABSENT}</td>
        <td>{row.verified_at ? <ListTime time={row.verified_at} quiet /> : ABSENT}</td>
        <td>
          {row.age_days === null ? (
            reference ? (
              <span className="text-text-muted">{REFERENCE_NOTE}</span>
            ) : (
              ABSENT
            )
          ) : (
            <span title={AGE_NOTE}>
              {row.age_days === 1 ? "1 day" : `${row.age_days} days`}
              {row.overdue && (
                <span className="ml-1">
                  <Badge text="Overdue" state="warning" size="sm" />
                </span>
              )}
            </span>
          )}
        </td>
        <td>{row.root ? ROOT_LABEL[row.root] : ""}</td>
        <td className="break-all">
          {row.uses.length ? row.uses.map(useText).join(", ") : ABSENT}
          {row.uses_total > row.uses.length ? (
            <div className="text-text-muted">{`${row.uses_total - row.uses.length} more`}</div>
          ) : null}
        </td>
      </tr>
      <tr className="align-top">
        <td colSpan={8} className="text-text-muted">
          {refLine && <div>{refLine}</div>}
          <FeedLine row={row} />
          <div>{REMOVAL_BY_KIND[row.kind]}</div>
        </td>
      </tr>
    </>
  );
}

/** Every row of `holders`, of their kinds alone: one call per hundred holders, in
 *  parallel, each followed to its last page. Each row names one holder, so none comes
 *  twice. */
async function holderRows(org: string, holders: CredentialHolder[], signal: AbortSignal): Promise<CredentialsList> {
  const kinds = [...new Set(holders.flatMap((h) => KINDS_OF_HOLDER[h.kind]))];
  const calls: CredentialHolder[][] = [];
  for (let i = 0; i < holders.length; i += HOLDERS_PER_CALL) calls.push(holders.slice(i, i + HOLDERS_PER_CALL));
  const pages = await Promise.all(
    calls.map(async (some) => {
      const query = { holders: some, kinds, limit: PAGE };
      let page = await listCredentials(org, query, { signal });
      const rows = [...page.credentials];
      while (page.next_cursor) {
        page = await listCredentials(org, { ...query, cursor: page.next_cursor }, { signal });
        rows.push(...page.credentials);
      }
      return { ...page, credentials: rows };
    }),
  );
  return { ...pages[0], credentials: pages.flatMap((p) => p.credentials) };
}

/**
 * The rows of the holders one section lists, read by calls that ask for their kinds
 * alone, so no bot key or account reaches a namespace page. A server without the op shows
 * nothing; a refusal says so in one line.
 */
export function CredentialRows({
  org,
  holders,
  label = "Stored credentials",
}: {
  org: string;
  holders: CredentialHolder[];
  label?: string;
}) {
  const [data, setData] = useState<CredentialsList | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [absent, setAbsent] = useState(false);
  const key = JSON.stringify(holders);
  useAbortableEffect(
    (signal, live) => {
      // Other holders are another read: nothing of the last one stays on screen meanwhile.
      setData(null);
      setError(null);
      setAbsent(false);
      if (!org || holders.length === 0) return;
      holderRows(org, holders, signal).then(
        (out) => {
          if (!live()) return;
          setData(out);
          setError(null);
        },
        (e: unknown) => {
          if (!live()) return;
          if (isOpAbsent(e)) setAbsent(true);
          else setError(e);
        },
      );
    },
    [org, key],
  );
  if (absent || holders.length === 0) return null;
  if (error) return <p className="m-0 text-xs text-text-muted">{refusalLine(error)}</p>;
  if (!data) return null;
  return (
    <section className="space-y-2">
      <h3 className="m-0 text-sm font-semibold">{label}</h3>
      {data.credentials.length === 0 ? (
        <p className="m-0 text-xs text-text-muted">No stored credentials</p>
      ) : (
        <CredentialTable rows={data.credentials} usesNote={data.uses_note} label={label} />
      )}
    </section>
  );
}
