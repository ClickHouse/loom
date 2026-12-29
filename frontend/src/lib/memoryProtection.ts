/** A namespace's Protected memories rule (`memory_protection`): the words its control says,
 *  and the save that turns it on, which waits until every server runs the release. Also the
 *  create of a namespace, which can set the rule: the read of its name, then the register. */
import { useEffect, useRef, useState } from "react";
import {
  getNamespace,
  registerNamespace,
  setMemoryProtection,
  type Identity,
  type MemoryProtection,
  type NamespaceInfo,
  type NamespaceRegisterFields,
  type ProtectedCounts,
  type WhoAmI,
} from "../api";
import { toast, toastError } from "../components/Toast";
import { ApiError, isPublicationPending, writeWarning } from "./errors";
import { isRolloutIncomplete, refusalLine } from "./errorWords";
import { fmtInt } from "./format";
import { NAMESPACE_FIELD_LABELS } from "./namespaceFields";
import { notApplied, NotAppliedError } from "./notApplied";
import { notAPerson } from "./reviewPolicy";
import { useStore, type ProtectionTurnOn } from "./state";
import { wait } from "./wait";

type Place = Pick<Identity, "org" | "namespace">;

const FIELD = "memory_protection";
const LABEL = NAMESPACE_FIELD_LABELS[FIELD];
const RETRY_MS = 30_000;

export const PROTECTION_COVERS =
  "Who may change a memory that a person pinned or verified: anyone who may write here, or only people. An agent connected with a person's sign-in counts as an agent.";
export const TURNING_ON =
  "Turning on. Agents can still change these memories until every server runs this release. Keep this page open.";
export const COUNTING = "Counting the memories this protects…";
export const PROTECT_LATER = "Turn on protection in Namespace settings once every server runs this release.";
const ONLY_A_PERSON = "Only a person can change this. Sign in as a person.";
const SIGN_IN_OFF = "Sign-in is off on this server, so memories cannot be protected.";
const NOT_IN_FORCE = "Not in force while this server does not require sign-in.";

/** What turning the rule on does, by the memories it covers; null when they were not counted. */
export function protectionEffect(counts: ProtectedCounts | null): string {
  return `${covered(counts)} Agents cannot change, unpin or remove them. What they want to change waits in the Review queue. People edit as before.`;
}

function covered(counts: ProtectedCounts | null): string {
  if (!counts) return "Pinned memories and memories a person verified will be protected.";
  const { pinned, verified } = counts;
  const total = pinned + verified;
  if (!total) return "No memory here is pinned or verified by a person yet. Each one will be protected when it is.";
  const parts = [pinned && `${fmtInt(pinned)} pinned`, verified && `${fmtInt(verified)} verified by a person`];
  return `${fmtInt(total)} ${total === 1 ? "memory" : "memories"} will be protected: ${parts.filter(Boolean).join(", ")}.`;
}

/** Whether the server takes a change of the rule from the caller: a signed-in person with a
 *  token of their own, not one made for an agent. */
export function setsProtection(whoami: WhoAmI | null): boolean {
  return !!whoami?.authenticated && !notAPerson(whoami) && !whoami.delegated;
}

/** Why the caller cannot change the stored rule, whatever their role; null for a person, and
 *  while whoami is unread. */
export function protectionReason(whoami: WhoAmI | null, stored: string): string | null {
  if (!whoami || setsProtection(whoami)) return null;
  if (whoami.authenticated) return ONLY_A_PERSON;
  return stored === "off" ? SIGN_IN_OFF : NOT_IN_FORCE;
}

/** Runs a register that sets the rule: true once it is stored, false while a server that does
 *  not keep the rule still runs, one that answers that it ignored the field included. */
async function ruleStored(register: Promise<{ ignored_args?: string[] }>): Promise<boolean> {
  try {
    return notApplied(await register, [FIELD]).length === 0;
  } catch (e) {
    if (isPublicationPending(e)) return true;
    if (isRolloutIncomplete(e)) return false;
    throw e;
  }
}

/** A namespace stored under a name: live, or deleted, which keeps its row and its grants. */
export type StoredName = "live" | "deleted";

/** What is stored under the name a create is about to register: null when no namespace is,
 *  which a name that only holds rows answers too. Null also where the server refuses the
 *  caller the read for want of a role, as it does for a name the caller holds no role on,
 *  registered or not: the register that follows creates the name, is refused, or writes the
 *  settings of a namespace the server lets the caller update. Any other failure throws, so
 *  that the create writes nothing: a lost answer, and a refusal by the org's policy or one
 *  whose role check could not run, after which the caller may hold a role on the name. */
async function storedName(id: Place): Promise<StoredName | null> {
  try {
    const row = await getNamespace(id);
    if (!row) return null;
    return row.active ? "live" : "deleted";
  } catch (e) {
    // `retryable` marks a role check that could not run: the caller may hold a role there.
    const noRole = e instanceof ApiError && e.status === 403 && e.code === "AUTH_INSUFFICIENT";
    if (noRole && e.detail.retryable !== true) return null;
    throw e;
  }
}

/** Why a create of `namespace` writes nothing, for its name field. A register of a deleted
 *  name would make that namespace active again with the grants it kept. */
export function takenLine(namespace: string, stored: StoredName): string {
  return stored === "deleted"
    ? `${namespace} is the name of a deleted namespace. Choose another name.`
    : `${namespace} already exists. Choose another name.`;
}

/** The name field of a form whose create reads the name first. `taken` is why the name is
 *  not created, "" until a read answers a stored name; `field` takes the focus with it.
 *  `read` is `storedName`, and answers "dropped" for a read that `forget` or the form's
 *  leaving the page ended first, a failed one too: nobody waits for that create, which shows
 *  no reason and sends no register. `forget`, for an edit of the name and a reset of the
 *  form, clears the reason and says whether a read was in flight. */
export function useNameTaken() {
  const [taken, setTaken] = useState("");
  const field = useRef<HTMLInputElement>(null);
  // The focus goes to the field the reason is on, where a screen reader says it.
  useEffect(() => {
    if (taken) field.current?.focus();
  }, [taken]);
  // The read a create waits on, until it answers.
  const reading = useRef<object | null>(null);
  useEffect(
    () => () => {
      reading.current = null;
    },
    [],
  );
  const read = async (id: Place): Promise<StoredName | null | "dropped"> => {
    const mine = {};
    reading.current = mine;
    try {
      const stored = await storedName(id);
      return reading.current === mine ? stored : "dropped";
    } catch (e) {
      if (reading.current === mine) throw e;
      return "dropped";
    } finally {
      if (reading.current === mine) reading.current = null;
    }
  };
  const forget = (): boolean => {
    const waited = reading.current !== null;
    reading.current = null;
    setTaken("");
    return waited;
  };
  return { taken, setTaken, field, read, forget };
}

/** Registers the name, with the rule on when `protect`. `ruleKept` is false when the
 *  namespace was written without the rule it asked for, since not every server keeps it yet.
 *  `existed` is true when the server says the name was registered before the call, which
 *  then wrote its settings instead of creating it. */
export async function createNamespace(
  id: Place,
  fields: NamespaceRegisterFields,
  protect: boolean,
): Promise<{ ruleKept: boolean; existed: boolean }> {
  try {
    const answer = await registerNamespace(id, protect ? { ...fields, memory_protection: "people" } : fields);
    return { ruleKept: notApplied(answer, [FIELD]).length === 0, existed: answer.created === false };
  } catch (e) {
    // The write landed and its answer did not: nothing says the name was registered before.
    if (isPublicationPending(e)) return { ruleKept: true, existed: false };
    if (!protect || !isRolloutIncomplete(e)) throw e;
    // The refusal comes before any write: the second call's answer says what it did.
    return { ...(await createNamespace(id, fields, false)), ruleKept: false };
  }
}

/** Saves the rule of the namespace whose settings are `row`: true once it is stored, false
 *  for a turn-on that waits and is sent again once every server runs the release. Throws the
 *  server's refusal. */
export async function saveProtection(id: Place, row: NamespaceInfo, value: MemoryProtection): Promise<boolean> {
  const waited = await stopTurningOn(id);
  // Nothing to turn off when no try of the wait can have stored the rule: a register would
  // only fail on the server the wait was for.
  if (value === "off" && waited === false && (row.memory_protection || "off") === "off") return true;
  if (await ruleStored(setMemoryProtection(id, row, value))) {
    ruleChanged(id, value);
    return true;
  }
  if (value === "off") throw new NotAppliedError("namespace.register", [FIELD], { labels: NAMESPACE_FIELD_LABELS });
  const stop = new AbortController();
  setTurnOn(id, { stop, done: turnOn(id, stop.signal) });
  return false;
}

function ruleChanged(id: Place, value: MemoryProtection): void {
  toast(value === "off" ? "Settings saved" : `${LABEL} is on in ${id.namespace}.`, "ok");
  // The lists on screen mark other rows now, which no memory's version tells their refresh.
  useStore.getState().bumpMemoriesVersion();
}

const placeKey = (id: Place) => JSON.stringify([id.org, id.namespace]);

function setTurnOn(id: Place, held?: ProtectionTurnOn): void {
  useStore.setState((s) => {
    const { [placeKey(id)]: _ended, ...others } = s.protectionTurnOns ?? {};
    return { protectionTurnOns: held ? { ...others, [placeKey(id)]: held } : others };
  });
}

/** Whether a turn-on of the namespace's rule waits for the next try. */
export const useTurningOn = (id: Place) => useStore((s) => !!s.protectionTurnOns?.[placeKey(id)]);

// Who is told how a turn-on ended: the namespace's control, while its settings are open.
const watching = new Map<string, (refused: string | null) => void>();

/** Calls `ended` when the namespace's turn-on ends by itself, with the refusal's words or
 *  null once it is saved; answers what stops the watch. Nobody watching reads a refusal as a
 *  toast. */
export function watchTurnOn(id: Place, ended: (refused: string | null) => void): () => void {
  watching.set(placeKey(id), ended);
  return () => void watching.delete(placeKey(id));
}

// Ends the namespace's turn-on and answers what its `done` does; undefined when none waits. A
// try already sent answers first, so that the save which follows is the last to land.
async function stopTurningOn(id: Place): Promise<boolean | undefined> {
  const held = useStore.getState().protectionTurnOns?.[placeKey(id)];
  if (!held) return undefined;
  setTurnOn(id);
  held.stop.abort();
  return held.done;
}

// A try that no server refused, usual while servers restart: a lost connection, a timeout, an
// answer that cannot be read, or a server, or a store behind it, that did not answer. The
// next try settles it.
function unanswered(e: unknown): boolean {
  if (e instanceof ApiError)
    return (
      e.code === "ANSWER_UNREADABLE" || ([502, 503, 504].includes(e.status) && e.detail.category !== "configuration")
    );
  return writeWarning(e) !== "";
}

async function turnOn(id: Place, stop: AbortSignal): Promise<boolean> {
  let stored = false;
  let lost = false;
  let failed: unknown = null;
  while (!stored && failed === null) {
    let sent = false;
    try {
      await wait(RETRY_MS, stop);
      // Read again: the register sends the owner and the tags back, which can have changed.
      const row = await getNamespace(id, { signal: AbortSignal.any([stop, AbortSignal.timeout(RETRY_MS)]) });
      if (!row) throw new Error("This namespace no longer exists.");
      // An older server, which leaves the field out, would also reset settings it does not know.
      if (!row.memory_protection_ready) continue;
      sent = true;
      stored = await ruleStored(setMemoryProtection(id, row, "people"));
    } catch (e) {
      if (unanswered(e)) lost ||= sent;
      else failed = e;
    }
  }
  if (!stop.aborted) {
    setTurnOn(id);
    const ended = watching.get(placeKey(id));
    if (failed === null) ruleChanged(id, "people");
    // Not that it is off: a try whose answer was lost can have stored the rule.
    else if (!ended) toastError(`Turning on ${LABEL} in ${id.namespace} failed`, failed);
    ended?.(failed === null ? null : refusalLine(failed));
  }
  return stored || lost;
}

/** What a create says of a name that already existed: the call wrote that namespace's
 *  settings, as the Audit log words it. */
export const existedLine = (namespace: string): string => `${namespace} already exists: its settings were changed`;
