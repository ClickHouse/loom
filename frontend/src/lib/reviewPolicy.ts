/** A namespace's review rule, as the dashboard reads it. The server decides every case:
 *  what is here only keeps a call the server would refuse from being offered. */
import type { WhoAmI } from "../api";

/** The server's words for a guide save by a writer who is not a person, under the rule
 *  (server/memory/domain/review_policy.py). */
export const GUIDE_NEEDS_A_PERSON = "This namespace requires independent review: a person saves the guide.";

/** Don't leave the form waiting indefinitely for its review settings. */
export function reviewReadSignal(cancel: AbortSignal): AbortSignal {
  if (cancel.aborted) return cancel;
  // A browser can support a deadline without AbortSignal.any.
  const deadline = AbortSignal.timeout?.(10_000);
  if (deadline) return AbortSignal.any?.([cancel, deadline]) ?? deadline;
  const read = new AbortController();
  const timer = setTimeout(() => read.abort(), 10_000);
  cancel.addEventListener(
    "abort",
    () => {
      clearTimeout(timer);
      read.abort(cancel.reason);
    },
    { once: true, signal: read.signal },
  );
  return read.signal;
}

/** Whether a stored rule is on: every word but `off`. A row that serves none reads as off. */
export function reviewOn(stored: string | null | undefined): boolean {
  return !!stored && stored !== "off";
}

/** A bot working on a person's behalf needs independent review too.
 *  False while whoami is unread. */
export function notAPerson(whoami: WhoAmI | null): boolean {
  return !!whoami && (!whoami.subject || whoami.is_service_account !== false || whoami.acting_for_mode === "delegated");
}
