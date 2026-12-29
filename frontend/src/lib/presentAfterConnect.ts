// Connect then present as one flow: a person whose account of a source's kind is not
// connected confirms the notice and their opt-in once, the provider's consent page opens,
// and the present is sent when the consent brings them back to Connected accounts. What
// they confirmed waits in this tab's session storage, for this person only and for a
// short while; it holds no credential.

const KEY = "loom_present_after_connect_v1";
// A consent left open longer than this presents nothing on return.
const KEPT_MS = 30 * 60 * 1000;

/** A present the person confirmed before connecting: the source and its name, the notice
 *  version they were shown and their opt-in to storing the items only they can see. */
export interface PendingPresent {
  org: string;
  subject: string;
  sourceId: string;
  name: string;
  noticeVersion: number;
  optIn: boolean;
}

/** Keep a confirmed present for the return from the provider's consent page. */
export function keepPresent(pending: PendingPresent, now = Date.now()): void {
  try {
    sessionStorage.setItem(KEY, JSON.stringify({ ...pending, at: now }));
  } catch {
    // Storage refused: the person presents again after connecting.
  }
}

/** Drop a kept present: its consent did not start. */
export function dropPresent(): void {
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    // Nothing kept.
  }
}

/** The present kept for this person in this org, taken out of storage so it is sent at
 *  most once; null for none, another person's or org's, one past its time, or one that
 *  does not read. */
export function takePresent(org: string, subject: string, now = Date.now()): PendingPresent | null {
  let raw: string | null = null;
  try {
    raw = sessionStorage.getItem(KEY);
    sessionStorage.removeItem(KEY);
  } catch {
    return null;
  }
  if (!raw) return null;
  try {
    const kept = JSON.parse(raw) as Partial<PendingPresent> & { at?: unknown };
    if (
      kept.org !== org ||
      kept.subject !== subject ||
      typeof kept.sourceId !== "string" ||
      typeof kept.name !== "string" ||
      typeof kept.noticeVersion !== "number" ||
      typeof kept.at !== "number" ||
      now - kept.at > KEPT_MS ||
      now < kept.at
    )
      return null;
    return {
      org,
      subject,
      sourceId: kept.sourceId,
      name: kept.name,
      noticeVersion: kept.noticeVersion,
      optIn: kept.optIn === true,
    };
  } catch {
    return null;
  }
}
