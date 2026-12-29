// What the sharing dialogs call a grant's subject. Apart from grantSubject.ts, which the boot
// chunk holds: only pages and dialogs that load on demand ask.
import { displaySubject, isServiceSubject } from "./grantSubject";
import { PUBLIC_LABEL, PUBLIC_SUBJECT } from "./publicGrantWords";

/** The people who can review work, matching server.core.principals.has_aliases. */
export function isPersonSubject(subject: string): boolean {
  return !!subject && subject !== "*" && subject !== "everyone" && !/^(sa|group|agent|user):/.test(subject);
}

/** A subject as a person reads it: a group, an agent (a service account is one), an end
 *  user by their id ("user bob", apart from a login "bob"), the whole org, the public (a
 *  reserved subject no account takes), else the subject itself. */
export function subjectLabel(subject: string, org = ""): string {
  if (subject === "everyone") return org ? `Everyone in ${org}` : "Everyone";
  if (subject === PUBLIC_SUBJECT) return PUBLIC_LABEL;
  if (subject.startsWith("group:")) return `group ${subject.slice(6)}`;
  if (subject.startsWith("agent:")) return `agent ${subject.slice(6)}`;
  if (isServiceSubject(subject)) return displaySubject(subject);
  if (subject.startsWith("user:")) return `user ${subject.slice(5)}`;
  return subject;
}

/** An agent's subject: one an end-user token signs in, or a service account. */
export function isAgentSubject(subject: string): boolean {
  return subject.startsWith("agent:") || isServiceSubject(subject);
}
