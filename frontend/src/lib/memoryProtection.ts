/** A namespace's Protected memories rule (`memory_protection`): the words its control says,
 *  and the save that turns it on, sent again until every server runs the release. */
import {
  getNamespace,
  registerNamespace,
  setMemoryProtection,
  type Identity,
  type MemoryProtection,
  type NamespaceRegisterFields,
  type ProtectedCounts,
  type WhoAmI,
} from "../api";
import { toast, toastError } from "../components/Toast";
import { isPublicationPending } from "./errors";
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
export const CREATED_UNPROTECTED =
  "Created. Turn on protection in Namespace settings once every server runs this release.";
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
async function taken(register: Promise<{ ignored_args?: string[] }>): Promise<boolean> {
  try {
    return notApplied(await register, [FIELD]).length === 0;
  } catch (e) {
    if (isPublicationPending(e)) return true;
    if (isRolloutIncomplete(e)) return false;
    throw e;
  }
}

/** Creates a namespace, with the rule on when `protect`; false when it was created without
 *  the rule it asked for, since not every server keeps it yet. */
export async function createNamespace(id: Place, fields: NamespaceRegisterFields, protect: boolean): Promise<boolean> {
  if (protect && (await taken(registerNamespace(id, { ...fields, memory_protection: "people" })))) return true;
  await registerNamespace(id, fields);
  return !protect;
}

/** Saves the rule of the namespace `owner` owns: true once it is stored, false for a turn-on
 *  that waits for every server to run the release and is sent again until then. Throws the
 *  server's refusal. */
export async function saveProtection(id: Place, owner: string, value: MemoryProtection): Promise<boolean> {
  await stopTurningOn(id);
  const stored = await taken(setMemoryProtection(id, owner, value));
  if (value === "off") {
    if (!stored) throw new NotAppliedError("namespace.register", [FIELD], { labels: NAMESPACE_FIELD_LABELS });
    toast("Settings saved", "ok");
  } else if (stored) toastOn(id);
  else {
    const stop = new AbortController();
    setTurnOn(id, { stop, done: turnOn(id, stop.signal) });
  }
  return stored;
}

const toastOn = (id: Place) => toast(`${LABEL} is on in ${id.namespace}.`, "ok");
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

// A try already sent answers first, so that the save which follows is the last to land.
async function stopTurningOn(id: Place): Promise<void> {
  const held = useStore.getState().protectionTurnOns?.[placeKey(id)];
  if (!held) return;
  setTurnOn(id);
  held.stop.abort();
  await held.done;
}

async function turnOn(id: Place, stop: AbortSignal): Promise<void> {
  let failed: unknown = null;
  try {
    let stored = false;
    while (!stored) {
      await wait(RETRY_MS, stop);
      // Read again: the register sends the owner back, who can have changed since.
      const row = await getNamespace(id, { signal: stop });
      if (!row) throw new Error("This namespace no longer exists.");
      stored = await taken(setMemoryProtection(id, row.owner_email, "people"));
    }
  } catch (e) {
    failed = e;
  }
  if (stop.aborted) return;
  setTurnOn(id);
  const ended = watching.get(placeKey(id));
  if (failed === null) toastOn(id);
  else if (!ended) toastError(`${LABEL} is off in ${id.namespace}`, failed);
  ended?.(failed === null ? null : refusalLine(failed));
}
