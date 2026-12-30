import { listGrants, type GrantEntry } from "../api";
import { readWaiting } from "./waitingRequests";
import { mySpellings, namesMe } from "./grantSubject";
import { allows, isMinRole } from "./canCall";
import { roleWord } from "./namespace";
import type { NamespaceRole } from "./namespaceRole";

/** Grants read per page, and the pages read on one namespace before a list counts as cut. */
const GRANTS_PAGE = 500;
const GRANTS_PAGES = 20;
/** The most grants read on one namespace. */
export const GRANTS_READ = GRANTS_PAGE * GRANTS_PAGES;

/** The grants on one namespace. `cut`: more pages followed than were read. `defined`: the
 *  field classes a grant may list. */
export interface GrantsAt {
  namespace: string;
  rows: GrantEntry[];
  cut?: boolean;
  defined?: string[];
}

/** Every grant on `namespace` (`grants.list`, newest first), page by page, up to
 *  `GRANTS_PAGES` pages: the oldest grants, such as a creator's, are on the last page. */
export async function allGrants(
  id: { org: string; namespace: string },
  signal?: AbortSignal,
  current?: () => boolean,
): Promise<GrantsAt> {
  const rows: GrantEntry[] = [];
  let cursor: string | null = null;
  let defined: string[] | undefined;
  for (let page = 0; page < GRANTS_PAGES; page++) {
    if (current && !current()) throw new Error("The sign-in changed.");
    const r = await listGrants(id, { limit: GRANTS_PAGE, cursor, signal });
    rows.push(...r.rows);
    defined ??= r.defined_field_classes;
    cursor = r.next_cursor ?? null;
    if (!cursor) return { namespace: id.namespace, rows, defined };
  }
  return { namespace: id.namespace, rows, cut: true, defined };
}

/** A grant may be on any page under any of the caller's names. Their own grant
 *  is no approval to announce. */
async function grantOrigin(id: { org: string; namespace: string }, subject: string, current: () => boolean) {
  const { rows } = await allGrants(id, undefined, current);
  const spellings = mySpellings(subject, rows);
  const granter = rows.find((g) => namesMe(g, spellings))?.granted_by ?? "";
  return { granter, self: spellings.includes(granter.toLowerCase()) };
}

type Notice = { namespace: string; role: NamespaceRole; kind?: string; asked: string; key: string };

/** Loading this module or a later page can outlive the sign-in. Keep the marker for the next visit. */
export async function announceRequests(
  org: string,
  subject: string,
  pendingKey: string,
  notices: Notice[],
  current: () => boolean,
  toast: (message: string, tone: "ok" | "info") => void,
) {
  for (const item of notices) {
    if (!current()) return;
    const notice = await requestNotice(org, subject, item, current);
    if (!current()) return;
    // Another tab may have withdrawn this request or filed a new one.
    const remaining = readWaiting(pendingKey);
    if (!remaining?.includes(item.key)) continue;
    localStorage.setItem(pendingKey, JSON.stringify(remaining.filter((e) => e !== item.key)));
    if (notice) toast(notice.message, notice.tone);
  }
}

/** A grant below the role requested only tells us the person's current access. */
async function requestNotice(
  org: string,
  subject: string,
  request: Notice,
  current: () => boolean,
): Promise<{ message: string; tone: "ok" | "info" } | null> {
  const { namespace, role, kind, asked } = request;
  const origin = await grantOrigin({ org, namespace }, subject, current).catch(() => null);
  if (origin?.self) return null;
  const granter = origin?.granter;
  const word = (value: string) => roleWord(kind, value);
  if (isMinRole(asked) && allows(asked, role)) {
    const message = granter
      ? `${granter} approved your ${word(asked)} request on ${namespace}`
      : `Your ${word(asked)} request on ${namespace} was approved`;
    return { message, tone: "ok" };
  }
  if (!granter) return null;
  return {
    message: `Your ${word(asked)} request on ${namespace} is no longer waiting: you're a ${word(role)} there`,
    tone: "info",
  };
}
